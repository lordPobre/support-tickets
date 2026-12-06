from django.core.management.base import BaseCommand

from tickets.services import run_automations


class Command(BaseCommand):
    help = (
        "Cierra los tickets resueltos sin respuesta, avisa los que salieron de SLA y "
        "recuerda a los clientes que esperamos su respuesta. Para una tarea programada diaria."
    )

    def handle(self, *args, **options):
        summary = run_automations(force=True)
        self.stdout.write(self.style.SUCCESS(
            f"Cerrados: {summary['closed']} · Avisos de SLA: {summary['alerted']} · "
            f"Recordatorios: {summary['reminded']}"
        ))
