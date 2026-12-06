from django.conf import settings
from django.core.management.base import BaseCommand

from tickets.models import send_notification_email


class Command(BaseCommand):
    help = "Envía un email de prueba con la misma función que usan los tickets."

    def add_arguments(self, parser):
        parser.add_argument("destinatario", help="Email que recibirá la prueba")

    def handle(self, *args, **options):
        to = options["destinatario"]
        via = "Resend" if getattr(settings, "RESEND_API_KEY", "") else f"backend Django ({settings.EMAIL_BACKEND})"
        self.stdout.write(f"Enviando a {to} via {via} desde {settings.DEFAULT_FROM_EMAIL}…")

        ok = send_notification_email(
            "Prueba de email — SoporteApp",
            "Si lees esto, los emails de SoporteApp están funcionando.",
            [to],
        )
        if ok:
            self.stdout.write(self.style.SUCCESS("Enviado. Revisa la bandeja de entrada (y spam)."))
        else:
            self.stdout.write(self.style.ERROR(
                "No se pudo enviar. El motivo exacto está en la línea [EMAIL] de arriba. "
                "Si dice ProxyError o Connection refused, PythonAnywhere está bloqueando la salida a Resend."
            ))
