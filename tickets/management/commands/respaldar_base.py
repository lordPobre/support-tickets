"""
Copia de la base SQLite antes de un despliegue (la usa deploy.sh).

    python manage.py respaldar_base            # guarda y deja las últimas 10
    python manage.py respaldar_base --dejar 20

Usa la API de respaldo de SQLite, así la copia queda consistente aunque la app
esté recibiendo visitas mientras tanto (copiar el archivo con cp no lo garantiza).
"""
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = "Respalda la base SQLite en una carpeta 'respaldos' junto a ella"

    def add_arguments(self, parser):
        parser.add_argument("--dejar", type=int, default=10, help="Cuántos respaldos conservar (default 10)")

    def handle(self, *args, dejar, **options):
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3":
            self.stdout.write("La base no es SQLite: respáldala con las herramientas de tu proveedor.")
            return
        source = Path(db["NAME"])
        if not source.exists():
            raise CommandError(f"No existe la base {source}")

        folder = source.parent / "respaldos"
        folder.mkdir(exist_ok=True)
        target = folder / f"{source.stem}-{timezone.localtime():%Y%m%d-%H%M%S}.sqlite3"
        with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
            src.backup(dst)

        old = sorted(folder.glob(f"{source.stem}-*.sqlite3"))[:-max(dejar, 1)]
        for path in old:
            path.unlink()
        self.stdout.write(self.style.SUCCESS(f"Respaldo: {target}"))
