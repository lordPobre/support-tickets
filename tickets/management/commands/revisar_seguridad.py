"""
Revisión de seguridad del servidor. deploy.sh la corre antes de recargar la app.

    python manage.py revisar_seguridad

Sale con error (y el despliegue se detiene sin recargar) si encuentra algo
grave; los avisos solo se muestran.
"""
import sys

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from tickets.backup import sqlite_path
from tickets.models import AppSettings
from tickets.security import password_is_leaked, secret_key_is_public


class Command(BaseCommand):
    help = "Revisa claves publicadas, contraseñas filtradas, Python y respaldos"

    def handle(self, *args, **options):
        errors, warnings = [], []
        User = get_user_model()

        if settings.DEBUG:
            errors.append("DEBUG=True: en producción muestra el código y la configuración a cualquiera. "
                          "Pon DEBUG=False en .env.")
        if secret_key_is_public(settings.SECRET_KEY):
            errors.append("SECRET_KEY está publicada en el historial de GitHub. Genera una nueva: "
                          "python -c \"import secrets; print(secrets.token_urlsafe(50))\"")
        for user in User.objects.all():
            if password_is_leaked(user.password):
                errors.append(f"'{user.username}' usa la contraseña publicada en GitHub: "
                              f"python manage.py changepassword {user.username}")

        admins = list(User.objects.filter(is_superuser=True, is_active=True))
        if not any(u.has_usable_password() for u in admins):
            if admins:
                who = admins[0].username if len(admins) == 1 else "<usuario>"
                warnings.append(f"Ningún administrador puede entrar al panel ({', '.join(u.username for u in admins)}). "
                                f"Crea una contraseña nueva: python manage.py changepassword {who}")
            else:
                warnings.append("No hay administradores: python manage.py createsuperuser")
        if not getattr(settings, "SECURE_SSL_REDIRECT", False):
            warnings.append("HTTPS_ONLY no está activo: pon HTTPS_ONLY=True en .env.")
        if sys.version_info < (3, 11):
            warnings.append(f"Python {sys.version_info.major}.{sys.version_info.minor} ya no recibe parches "
                            "de seguridad. Pasa a 3.13 con scripts/nuevo_virtualenv.sh.")
        if sqlite_path() is not None:
            config = AppSettings.load()
            if config.backup_downloaded_at is None:
                warnings.append("Nunca has descargado un respaldo fuera del servidor (Configuración > Respaldo).")
            elif config.backup_overdue_days:
                warnings.append(f"Hace {config.backup_overdue_days} días que no descargas un respaldo "
                                "(Configuración > Respaldo).")

        for message in warnings:
            self.stdout.write(self.style.WARNING(f"  ! {message}"))
        for message in errors:
            self.stdout.write(self.style.ERROR(f"  ✗ {message}"))
        if errors:
            raise CommandError(f"{len(errors)} problema(s) de seguridad: corrígelos y vuelve a correr deploy.sh.")
        self.stdout.write(self.style.SUCCESS("  ✓ Sin problemas graves."))
