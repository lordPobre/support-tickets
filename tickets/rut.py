"""
RUT chileno: valida el dígito verificador y lo deja con formato 76.123.456-7.

Un RUT mal escrito en un cobro es un error que el cliente nota y que
contabilidad devuelve, así que se revisa al guardarlo.
"""
from django.core.exceptions import ValidationError


def _check_digit(body):
    total, factor = 0, 2
    for digit in reversed(body):
        total += int(digit) * factor
        factor = 2 if factor == 7 else factor + 1
    rest = 11 - total % 11
    return {11: "0", 10: "K"}.get(rest, str(rest))


def clean_rut(value):
    """'761234567', '76.123.456-7' o '76123456-7' → '76.123.456-7'. Vacío → ''."""
    raw = (value or "").strip().upper().replace(".", "").replace(" ", "").replace("-", "")
    if not raw:
        return ""
    body, dv = raw[:-1], raw[-1]
    if not body.isdigit() or not (1 <= len(body) <= 9) or dv not in "0123456789K":
        raise ValidationError("Escribe el RUT con dígito verificador, por ejemplo 76.123.456-7.")
    body = body.lstrip("0") or "0"
    if _check_digit(body) != dv:
        raise ValidationError("El dígito verificador no corresponde a ese RUT. Revísalo.")
    groups = f"{int(body):,}".replace(",", ".")
    return f"{groups}-{dv}"


def validate_rut(value):
    clean_rut(value)
