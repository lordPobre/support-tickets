"""
Credenciales que quedaron públicas en el historial de este repositorio, que es público.

Se guardan solo sus huellas para no volver a publicarlas. Las usan la migración
0014 (inutiliza la contraseña si sigue igual), el system check de SECRET_KEY y
el comando revisar_seguridad que corre deploy.sh.

La huella usa PBKDF2 (lenta a propósito) y no un hash rápido: así una lista de
huellas nunca sirve para probar contraseñas a gran velocidad.
"""
import hashlib

_SALT = b"solvo:huella-de-filtracion"
_ITERATIONS = 200_000

# Hash de contraseña de db.sqlite3 subida en el primer commit (junio 2026): usuario "clopez"
LEAKED_PASSWORD_HASHES = {
    "5537461634a19eea0325a6158cfa7b158466b7b75626226b6a0f1460fdf1db41",
}

# SECRET_KEY que aparecen en el historial de settings.py: el antiguo valor por
# defecto y el de desarrollo local. Con cualquiera de ellas se pueden falsificar
# sesiones y enlaces firmados del portal.
PUBLIC_SECRET_KEYS = {
    "c8f15c457d8e6b12e11dffdab842172dc168dd3aaf210f083a4a9c0c88e0b8d9",
    "e37067a96d0a66c7a0cc7dc2b27d1b8daadbcdc71175ce16d8cfd710fa26dbb6",
}


def fingerprint(value):
    return hashlib.pbkdf2_hmac("sha256", (value or "").encode(), _SALT, _ITERATIONS).hex()


def password_is_leaked(password_hash):
    # Las contraseñas inutilizadas ("!...") nunca están filtradas: no vale la pena calcular
    if not password_hash or password_hash.startswith("!"):
        return False
    return fingerprint(password_hash) in LEAKED_PASSWORD_HASHES


def secret_key_is_public(key):
    return fingerprint(key) in PUBLIC_SECRET_KEYS
