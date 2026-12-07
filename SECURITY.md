# Seguridad

## Reportar una vulnerabilidad

No abras un issue público. Usa **Security → Report a vulnerability** en este
repositorio (queda privado) o escribe a soporte@perseustechnology.dev.

Incluye qué encontraste, cómo reproducirlo y qué datos podrían quedar expuestos.
Respondemos dentro de 5 días hábiles.

## Versión con soporte

Solo la rama `main`, que es la que está en producción.

## Qué revisa el CI en cada cambio

- Tests, incluidas pruebas de seguridad: toda pantalla del panel exige sesión,
  el portal no deja pasar de una empresa a otra, CSRF, cabeceras y escape de HTML.
- `ruff` con reglas de seguridad (las de bandit) y de Django.
- `pip-audit`: dependencias con vulnerabilidades conocidas.
- `manage.py check --deploy` con la configuración de producción.
- `gitleaks`: claves o contraseñas subidas por error.
- CodeQL: análisis estático de seguridad.

## Qué revisa el servidor al desplegar (deploy.sh)

- Que el CI del commit haya pasado.
- `revisar_seguridad`: DEBUG apagado, SECRET_KEY que no sea una de las publicadas
  en el historial, ninguna contraseña filtrada en uso, Python con soporte y
  respaldo descargado en los últimos 7 días. Si hay un problema grave, la app no
  se recarga y sigue con la versión anterior.

## Credenciales que quedaron en el historial

El primer commit incluyó `db.sqlite3` con el hash de la contraseña del usuario
`clopez`. La migración `0014` inutiliza esa contraseña si sigue en uso, y
`tickets/security.py` guarda solo huellas (PBKDF2) de lo filtrado para detectarlo
sin volver a publicarlo.
