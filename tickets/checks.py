"""System checks propios (python manage.py check --deploy)."""
from django.conf import settings
from django.core.checks import Error, Tags, register

from .security import secret_key_is_public


@register(Tags.security, deploy=True)
def secret_key_not_public(app_configs, **kwargs):
    if settings.DEBUG or not secret_key_is_public(settings.SECRET_KEY):
        return []
    return [Error(
        "SECRET_KEY es una clave que está publicada en el historial de GitHub.",
        hint="Genera una nueva con: python -c \"import secrets; print(secrets.token_urlsafe(50))\" "
             "y ponla en .env y en el archivo WSGI. Las sesiones abiertas se cerrarán.",
        id="solvo.E001",
    )]
