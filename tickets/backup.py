"""
Respaldos de la base SQLite y de los archivos subidos.

- backup_sqlite(): copia consistente con la API de respaldo de SQLite (copiar el
  archivo con cp mientras la app escribe puede dejarlo corrupto).
- build_backup_zip(): lo que se descarga en Configuración > Respaldo para tener
  una copia fuera del servidor.
"""
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.utils import timezone

LOCAL_STORAGE = "django.core.files.storage.FileSystemStorage"

README = """Respaldo de Solvo — {fecha}

db.sqlite3   base de datos completa (incluye hashes de contraseñas: guárdalo en un lugar seguro)
media/       archivos subidos (adjuntos y logos), si se guardan en el servidor

Para restaurar en PythonAnywhere:
  1. Detén la app (pestaña Web > Disable) o espera un momento sin visitas.
  2. Reemplaza el archivo de SQLITE_PATH por db.sqlite3 y la carpeta MEDIA_ROOT por media/.
  3. python manage.py migrate   (por si el respaldo es de una versión anterior)
  4. Recarga la app.
"""


def sqlite_path():
    """Ruta de la base si es SQLite; None si es otra (Postgres en Railway)."""
    db = settings.DATABASES["default"]
    if db["ENGINE"] != "django.db.backends.sqlite3":
        return None
    return Path(db["NAME"])


def backup_sqlite(source, target):
    with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)


def media_is_local():
    return settings.STORAGES["default"]["BACKEND"] == LOCAL_STORAGE


def build_backup_zip():
    """Archivo temporal (ya en la posición 0) con base, archivos subidos y un LEEME.
    Se borra solo al cerrarlo."""
    source = sqlite_path()
    out = tempfile.TemporaryFile()
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "db.sqlite3"
        backup_sqlite(source, db_copy)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_copy, "db.sqlite3")
            media = Path(settings.MEDIA_ROOT)
            if media_is_local() and media.is_dir():
                for path in sorted(media.rglob("*")):
                    if path.is_file() and not path.is_symlink():
                        zf.write(path, Path("media") / path.relative_to(media))
            zf.writestr("LEEME.txt", README.format(fecha=f"{timezone.localtime():%d/%m/%Y %H:%M}"))
    out.seek(0)
    return out
