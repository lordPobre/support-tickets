"""
Acceso al portal sin depender de que soporte reparta contraseñas:
enlace para entrar por email, invitación y recuperación de contraseña.

Los enlaces son firmados (django.core.signing) y llevan una huella del estado
del usuario (contraseña y última entrada). Por eso cada enlace sirve una sola
vez: al entrar o al cambiar la contraseña la huella cambia y el enlace viejo
deja de valer. No hace falta guardar tokens en la base.
"""
import hashlib

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from .models import EMAIL_SIGNATURE, CompanyUser, send_notification_email

LOGIN_SALT = "portal-login-link"
PASSWORD_SALT = "portal-set-password"  # noqa: S105 (nombre de la firma, no una contraseña)
LOGIN_LINK_MAX_AGE = 15 * 60            # 15 minutos
PASSWORD_LINK_MAX_AGE = 3 * 24 * 3600   # 3 días (invitaciones y recuperación)

# Pedidos de enlaces por email: como mucho 3 cada 15 minutos por dirección
EMAIL_REQUEST_LIMIT = 3
EMAIL_REQUEST_WINDOW = 15 * 60


def _fingerprint(user):
    raw = f"{user.pk}|{user.email}|{user.password}|{user.last_login.isoformat() if user.last_login else ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def make_token(user, salt):
    return signing.dumps({"u": user.pk, "f": _fingerprint(user)}, salt=salt)


def read_token(token, salt, max_age, company):
    """Usuario del enlace, o None si es inválido, venció o ya se usó."""
    try:
        data = signing.loads(token, salt=salt, max_age=max_age)
    except signing.BadSignature:  # incluye SignatureExpired
        return None
    user = CompanyUser.objects.filter(pk=data.get("u"), company=company, is_active=True).first()
    if not user or data.get("f") != _fingerprint(user):
        return None
    return user


def can_request_email(company, email):
    """Limita cuántos enlaces se pueden pedir para un email (evita usar el portal para spamear)."""
    key = f"portal-email-req:{company.pk}:{email.strip().lower()}"
    count = cache.get(key, 0)
    if count >= EMAIL_REQUEST_LIMIT:
        return False
    cache.set(key, count + 1, EMAIL_REQUEST_WINDOW)
    return True


def _absolute(path):
    return settings.SITE_URL.rstrip("/") + path


def send_login_link(user):
    url = _absolute(reverse("portal_magic_login", args=[user.company.slug, make_token(user, LOGIN_SALT)]))
    return send_notification_email(
        f"Tu enlace para entrar al portal de soporte de {user.company.name}",
        f"Hola {user.name.split(' ')[0]},\n\n"
        f"Entra al portal con este enlace. Sirve por 15 minutos y una sola vez:\n{url}\n\n"
        "Si no lo pediste, ignora este email: nadie puede entrar sin abrirlo.\n\n"
        + EMAIL_SIGNATURE,
        [user.email],
    )


def send_password_link(user, invitation=False):
    """Invitación (primera vez) o recuperación de contraseña: el mismo enlace para crearla."""
    url = _absolute(reverse("portal_set_password", args=[user.company.slug, make_token(user, PASSWORD_SALT)]))
    portal = _absolute(reverse("portal_home", args=[user.company.slug]))
    first_name = user.name.split(" ")[0]
    if invitation:
        subject = f"Tu acceso al portal de soporte de {user.company.name}"
        body = (
            f"Hola {first_name},\n\n"
            f"Te dimos acceso al portal de soporte TI de {user.company.name}. Ahí puedes crear tickets "
            "y seguir su estado"
            + (", ver los tickets de toda la empresa y el inventario de equipos" if user.is_manager else "")
            + ".\n\n"
            f"Crea tu contraseña aquí (el enlace vence en 3 días):\n{url}\n\n"
            f"Después entras siempre desde:\n{portal}\n\n"
            + EMAIL_SIGNATURE
        )
    else:
        subject = f"Restablece tu contraseña del portal de {user.company.name}"
        body = (
            f"Hola {first_name},\n\n"
            f"Para crear una contraseña nueva entra aquí (el enlace vence en 3 días y sirve una sola vez):\n{url}\n\n"
            "Si no lo pediste, ignora este email: tu contraseña actual sigue funcionando.\n\n"
            + EMAIL_SIGNATURE
        )
    sent = send_notification_email(subject, body, [user.email])
    if sent and invitation:
        CompanyUser.objects.filter(pk=user.pk).update(invited_at=timezone.now())
    return sent


def session_key(company_slug):
    return f"portal_user_{company_slug}"


def log_in(request, user):
    """Abre la sesión del portal para esa empresa y registra la entrada."""
    request.session.cycle_key()  # nueva sesión al entrar (evita fijación de sesión)
    request.session[session_key(user.company.slug)] = {
        "user_id": user.pk, "user_name": user.name, "user_email": user.email,
    }
    user.last_login = timezone.now()
    CompanyUser.objects.filter(pk=user.pk).update(last_login=user.last_login)
