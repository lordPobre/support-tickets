#!/usr/bin/env bash
# Crea un virtualenv nuevo (Python 3.13 por defecto) con todo lo que la app necesita
# y comprueba que arranca. No toca el virtualenv actual ni la app en línea: el
# cambio se hace después en la pestaña Web, y volver atrás es elegir el anterior.
#
# Uso, en una consola Bash de PythonAnywhere:
#   cd ~/support-tickets && ./scripts/nuevo_virtualenv.sh            # python3.13, nombre solvo-py313
#   ./scripts/nuevo_virtualenv.sh python3.12 solvo-py312              # otra versión
set -euo pipefail

PYTHON="${1:-python3.13}"
NAME="${2:-solvo-py313}"
VENV="${WORKON_HOME:-$HOME/.virtualenvs}/$NAME"
cd "$(dirname "$0")/.."

if ! command -v "$PYTHON" >/dev/null; then
  cat <<MSG
No existe $PYTHON en este servidor.
En PythonAnywhere viene con la imagen de sistema "innit":
  Account > System image > lápiz > innit (la última de la lista)
Después vuelve a correr este script. Tus archivos y la base no cambian; puede que
haya que rehacer virtualenvs viejos, por eso este script crea uno nuevo.
MSG
  exit 1
fi
[[ -e "$VENV" ]] && { echo "Ya existe $VENV. Bórralo (rm -rf $VENV) o usa otro nombre como segundo argumento."; exit 1; }

VERSION="$("$PYTHON" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
echo "▸ Creando $VENV con Python $VERSION"
"$PYTHON" -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
echo "▸ Instalando dependencias"
"$VENV/bin/python" -m pip install --quiet -r requirements.txt
echo "▸ Comprobando que la app arranca con este Python"
"$VENV/bin/python" manage.py check --deploy
"$VENV/bin/python" manage.py migrate --check >/dev/null \
  || echo "  (hay migraciones pendientes: deploy.sh las aplica)"

cat <<MSG

✓ Listo. Para usarlo:
  1. Pestaña Web > Code > Python version: elige $VERSION
  2. Pestaña Web > Virtualenv: $VENV
  3. Botón Reload, y abre el sitio para comprobarlo.
  4. En la consola, para deploy.sh:  workon $NAME
Si algo falla, vuelve a poner el virtualenv y la versión anteriores en la pestaña Web y recarga.
MSG
