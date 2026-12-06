import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


# ── Variables de entorno desde .env ───────────────────────────────────────────
# En PythonAnywhere las variables del archivo WSGI no llegan a la consola
# (migrate, createsuperuser, send_test_email...). Un archivo .env en la raíz del
# proyecto sirve para ambos. Las variables ya definidas en el entorno ganan.
def _load_env_file(path):
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_env_file(BASE_DIR / ".env")

DEBUG = os.environ.get("DEBUG", "False") == "True"

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "django-insecure-solo-para-desarrollo-local"  # noqa: S105 (solo con DEBUG=True)
    else:
        raise ImproperlyConfigured(
            "Falta SECRET_KEY. Defínela en el archivo .env del proyecto o en el WSGI. "
            "Para desarrollo local usa DEBUG=True."
        )

# ── Hosts permitidos ──────────────────────────────────────────────────────────
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
ALLOWED_HOSTS += [
    ".railway.app",
    ".pythonanywhere.com",
]
# Railway (si aplica)
RAILWAY_HOST = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
if RAILWAY_HOST and RAILWAY_HOST not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(RAILWAY_HOST)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "tickets",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "support_system.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "tickets.context_processors.panel_counts",
            ],
        },
    },
]

WSGI_APPLICATION = "support_system.wsgi.application"

# ── Database ──────────────────────────────────────────────────────────────────
# Railway inyecta DATABASE_URL; en PythonAnywhere configúralo manualmente
# si no hay DATABASE_URL, cae a SQLite (funciona en PA gratuito)
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL:
    import dj_database_url
    DATABASES = {"default": dj_database_url.parse(DATABASE_URL, conn_max_age=600)}
else:
    # SQLITE_PATH permite dejar la base fuera de la carpeta del repo
    # (ej: /home/finanzas/data/db.sqlite3) para que un git pull nunca la toque.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.environ.get("SQLITE_PATH", str(BASE_DIR / "db.sqlite3")),
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "es-cl"
TIME_ZONE = "America/Santiago"
USE_I18N = True
USE_TZ = True

# ── Static & Media ────────────────────────────────────────────────────────────
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Solo agregar STATICFILES_DIRS si el directorio existe (evita W004)
_static_dir = BASE_DIR / "static"
if _static_dir.exists():
    STATICFILES_DIRS = [_static_dir]

MEDIA_URL = "/media/"
# MEDIA_ROOT configurable por la misma razón que SQLITE_PATH.
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", str(BASE_DIR / "media")))

# Django 5.1 eliminó STATICFILES_STORAGE: la configuración va en STORAGES.
# CompressedStaticFilesStorage comprime sin exigir manifest, así una vista no
# falla si alguien olvida correr collectstatic después de un deploy.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

# ── Cloudinary ────────────────────────────────────────────────────────────────
_cloudinary_url = os.environ.get("CLOUDINARY_URL", "").strip()
if _cloudinary_url:
    import cloudinary
    cloudinary.config(cloudinary_url=_cloudinary_url)
    # Van después de staticfiles: si cloudinary_storage queda antes, su
    # collectstatic reemplaza al de Django y falla en Django 5.1+ (lee
    # STATICFILES_STORAGE, que ya no existe).
    INSTALLED_APPS += ["cloudinary_storage", "cloudinary"]
    STORAGES = {
        "default": {
            "BACKEND": "cloudinary_storage.storage.MediaCloudinaryStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    CLOUDINARY_STORAGE = {
        "MEDIA_TAG": "support_tickets",
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ── Email ─────────────────────────────────────────────────────────────────────
# Emails via Resend API (HTTPS, no SMTP — funciona en Railway y PythonAnywhere)
RESEND_API_KEY             = os.environ.get("RESEND_API_KEY", "")
DEFAULT_FROM_EMAIL         = os.environ.get("DEFAULT_FROM_EMAIL", "soporte@perseustechnology.dev")
ADMIN_NOTIFICATION_EMAIL   = os.environ.get("ADMIN_NOTIFICATION_EMAIL", DEFAULT_FROM_EMAIL)
# El backend de Django no se usa realmente (el modelo llama Resend directo),
# pero console evita errores si RESEND_API_KEY no está configurada
EMAIL_BACKEND              = "django.core.mail.backends.console.EmailBackend"

SITE_URL = os.environ.get("SITE_URL", "http://localhost:8000")

# ── Bloqueo por intentos fallidos de login ────────────────────────────────────
LOGIN_MAX_ATTEMPTS   = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5"))
LOGIN_LOCKOUT_SECONDS = int(os.environ.get("LOGIN_LOCKOUT_SECONDS", str(15 * 60)))

# ── Auth ──────────────────────────────────────────────────────────────────────
LOGIN_URL           = "/accounts/login/"
LOGIN_REDIRECT_URL  = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

# ── CSRF y Security ───────────────────────────────────────────────────────────
# Siempre activo — cubre Railway, PythonAnywhere y dominios custom
CSRF_TRUSTED_ORIGINS = [
    "https://*.railway.app",
    "https://support-tickets-production-61ff.up.railway.app",
    "https://*.pythonanywhere.com",
]
# Dominios adicionales via variable de entorno (ej: dominio propio)
extra_csrf = os.environ.get("CSRF_TRUSTED_ORIGINS", "")
if extra_csrf:
    CSRF_TRUSTED_ORIGINS += [o.strip() for o in extra_csrf.split(",") if o.strip()]

# PythonAnywhere y Railway usan proxy HTTPS
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Actívalo con HTTPS_ONLY=True cuando el sitio funcione siempre por https
# (en PythonAnywhere: pestaña Web → "Force HTTPS"). Cookies solo por https y
# redirección automática de http a https.
if os.environ.get("HTTPS_ONLY", "False") == "True":
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    # HSTS: el navegador no vuelve a intentar http con este sitio durante HSTS_SECONDS.
    # includeSubDomains solo cubre subdominios del host de la app (ej: *.finanzas.pythonanywhere.com).
    SECURE_HSTS_SECONDS = int(os.environ.get("HSTS_SECONDS", str(365 * 24 * 3600)))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.environ.get("HSTS_INCLUDE_SUBDOMAINS", "True") == "True"

# W021 pide registrar el dominio en la lista "preload" de los navegadores: no
# aplica a un subdominio de pythonanywhere.com.
SILENCED_SYSTEM_CHECKS = ["security.W021"]

# ── Logging ───────────────────────────────────────────────────────────────────
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "tickets": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
