#!/usr/bin/env bash
# Despliega en PythonAnywhere la última versión de main, solo si pasó el CI.
#
# Uso, en una consola Bash de PythonAnywhere con el virtualenv activo:
#   cd ~/support-tickets && ./deploy.sh
#
# Opciones:
#   --sin-ci   despliega aunque no se pueda confirmar el CI (por ejemplo, GitHub caído)
#
# Variables opcionales (en el entorno o en el archivo .env del proyecto):
#   WSGI_FILE     archivo WSGI de la app (por defecto el de finanzas.pythonanywhere.com)
#   GITHUB_TOKEN  token de solo lectura: evita el límite de 60 consultas/hora de la API
#                 de GitHub, que en PythonAnywhere se comparte con otros usuarios
set -euo pipefail

REPO="lordPobre/support-tickets"
BRANCH="main"
cd "$(dirname "$0")"

env_value() {  # lee una variable del entorno o, si no está, del archivo .env
  local name="$1" value="${!1:-}"
  if [[ -z "$value" && -f .env ]]; then
    value="$(grep -E "^(export )?${name}=" .env | tail -n1 | cut -d= -f2- | sed -e "s/^[\"']//" -e "s/[\"']$//")"
  fi
  printf '%s' "$value"
}

paso() { printf '\n\033[1m▸ %s\033[0m\n' "$1"; }
falla() { printf '\n\033[31m✗ %s\033[0m\n' "$1" >&2; exit 1; }

# Todo va dentro de main: bash lo lee completo antes de empezar, así el git merge
# que actualiza este mismo archivo no altera la ejecución en curso.
main() {
  WSGI_FILE="$(env_value WSGI_FILE)"
  WSGI_FILE="${WSGI_FILE:-/var/www/finanzas_pythonanywhere_com_wsgi.py}"
  SKIP_CI=false
  [[ "${1:-}" == "--sin-ci" ]] && SKIP_CI=true

  [[ -n "${VIRTUAL_ENV:-}" ]] || falla "Activa el virtualenv de la app primero (workon <nombre>)."
  [[ -f "$WSGI_FILE" ]] || falla "No encuentro $WSGI_FILE. Indica el tuyo con WSGI_FILE=... en .env"
  python -c 'import sys; v = sys.version_info; print(f"Python {v.major}.{v.minor}" + ("  (aviso: ya no recibe parches de seguridad; crea el virtualenv con 3.12 o más nuevo)" if v < (3, 11) else ""))'

  # ── 1. ¿Hay algo nuevo? ─────────────────────────────────────
  paso "Buscando cambios en GitHub"
  [[ -z "$(git status --porcelain --untracked-files=no)" ]] \
    || falla "Hay archivos modificados a mano en el servidor (git status). Resuélvelo antes de desplegar."
  git fetch --quiet origin "$BRANCH"
  CURRENT="$(git rev-parse HEAD)"
  TARGET="$(git rev-parse "origin/$BRANCH")"
  if [[ "$CURRENT" == "$TARGET" ]]; then
    echo "Ya está desplegada la última versión: $(git log -1 --format='%h %s')"
    exit 0
  fi
  git log --oneline "$CURRENT..$TARGET"

  # ── 2. ¿Pasó el CI? ─────────────────────────────────────────
  if $SKIP_CI; then
    echo "Sin revisar el CI (--sin-ci)."
  else
    paso "Revisando el CI de ${TARGET:0:7}"
    CI_STATE="$(GITHUB_TOKEN="$(env_value GITHUB_TOKEN)" python - "$REPO" "$TARGET" <<'PY'
import json, os, sys, urllib.error, urllib.request
repo, sha = sys.argv[1], sys.argv[2]
headers = {"Accept": "application/vnd.github+json", "User-Agent": "solvo-deploy"}
if os.environ.get("GITHUB_TOKEN"):
    headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?per_page=100"
try:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as response:
        runs = json.load(response)["check_runs"]
except urllib.error.HTTPError as e:
    print(f"error GitHub respondió {e.code}" + (" (límite de consultas: agrega GITHUB_TOKEN)" if e.code in (403, 429) else ""))
    sys.exit()
except Exception as e:
    print(f"error {e}")
    sys.exit()
pending = [r["name"] for r in runs if r["status"] != "completed"]
failed = [r["name"] for r in runs if r["status"] == "completed"
          and r["conclusion"] not in ("success", "skipped", "neutral")]
if not runs:
    print("error el commit no tiene resultados de CI")
elif failed:
    print("falla " + ", ".join(failed))
elif pending:
    print("pendiente " + ", ".join(pending))
else:
    print(f"ok {len(runs)}")
PY
  )"
    case "$CI_STATE" in
      ok*) echo "CI en verde (${CI_STATE#ok } revisiones).";;
      pendiente*) falla "El CI todavía está corriendo (${CI_STATE#pendiente }). Espera unos minutos y vuelve a intentar.";;
      falla*) falla "El CI falló en: ${CI_STATE#falla }. No se despliega.";;
      *) falla "No pude confirmar el CI: ${CI_STATE#error }. Si es urgente: ./deploy.sh --sin-ci";;
    esac
  fi

  # ── 3. Desplegar ────────────────────────────────────────────
  paso "Respaldando la base de datos"
  python manage.py respaldar_base

  paso "Actualizando el código"
  git merge --ff-only --quiet "origin/$BRANCH"

  paso "Instalando dependencias (con parches de seguridad dentro de los rangos permitidos)"
  pip install --quiet --upgrade -r requirements.txt

  paso "Aplicando migraciones"
  python manage.py migrate --noinput

  paso "Archivos estáticos"
  python manage.py collectstatic --noinput --verbosity 0

  paso "Revisión de la configuración de producción"
  python manage.py check --deploy

  paso "Recargando la app"
  touch "$WSGI_FILE"

  # ── 4. ¿Responde? ───────────────────────────────────────────
  SITE_URL="$(env_value SITE_URL)"
  if [[ -n "$SITE_URL" ]]; then
    paso "Comprobando ${SITE_URL%/}/health/"
    for _ in 1 2 3 4 5 6; do
      sleep 5
      if curl -fsS --max-time 10 -o /dev/null "${SITE_URL%/}/health/"; then
        printf '\n\033[32m✓ Desplegado: %s\033[0m\n' "$(git log -1 --format='%h %s')"
        exit 0
      fi
    done
    printf '\n\033[31m✗ La app no responde después del despliegue.\033[0m\n'
    echo "Revisa el error log en la pestaña Web. Para volver a la versión anterior:"
    echo "  git reset --hard $CURRENT && touch $WSGI_FILE"
    echo "Si las migraciones nuevas causan el problema, restaura el último archivo de 'respaldos' junto a la base."
    exit 1
  fi
  printf '\n\033[32m✓ Desplegado: %s\033[0m (define SITE_URL en .env para comprobar que responde)\n' "$(git log -1 --format='%h %s')"
}

main "$@"
