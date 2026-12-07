"""
Inutiliza la contraseña que quedó publicada en el historial de GitHub (db.sqlite3
del primer commit) si algún usuario todavía la tiene. Solo afecta a ese hash
exacto; después se crea una nueva con:  python manage.py changepassword <usuario>
"""
from django.contrib.auth.hashers import make_password
from django.db import migrations

from tickets.security import password_is_leaked


def invalidate(apps, schema_editor):
    User = apps.get_model("auth", "User")
    for user in User.objects.all().only("pk", "username", "password"):
        if password_is_leaked(user.password):
            User.objects.filter(pk=user.pk).update(password=make_password(None))
            print(f"\n  ! Contraseña de '{user.username}' inutilizada: era la publicada en GitHub. "
                  f"Crea una nueva con: python manage.py changepassword {user.username}")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("tickets", "0013_cobro_pdf_iva_emisor"),
    ]

    operations = [migrations.RunPython(invalidate, migrations.RunPython.noop)]
