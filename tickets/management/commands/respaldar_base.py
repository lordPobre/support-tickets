"""
Copia de la base SQLite antes de un despliegue (la usa deploy.sh).

    python manage.py respaldar_base            # guarda y deja las últimas 10
    python manage.py respaldar_base --dejar 20

Usa la API de respaldo de SQLite, así la copia queda consistente aunque la app
esté recibiendo visitas mientras tanto (copiar el archivo con cp no lo garantiza).
Estos respaldos quedan en el mismo disco: para una copia fuera del servidor usa
Configuración > Respaldo.
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from tickets.backup import backup_sqlite, sqlite_path


class Command(BaseCommand):
    help = "Respalda la base SQLite en una carpeta 'respaldos' junto a ella"

    def add_arguments(self, parser):
        parser.add_argument("--dejar", type=int, default=10, help="Cuántos respaldos conservar (default 10)")

    def handle(self, *args, dejar, **options):
        source = sqlite_path()
        if source is None:
            self.stdout.write("La base no es SQLite: respáldala con las herramientas de tu proveedor.")
            return
        if not source.exists():
            raise CommandError(f"No existe la base {source}")

        folder = source.parent / "respaldos"
        folder.mkdir(exist_ok=True)
        target = folder / f"{source.stem}-{timezone.localtime():%Y%m%d-%H%M%S}.sqlite3"
        backup_sqlite(source, target)

        old = sorted(folder.glob(f"{source.stem}-*.sqlite3"))[:-max(dejar, 1)]
        for path in old:
            path.unlink()
        self.stdout.write(self.style.SUCCESS(f"Respaldo: {target}"))
