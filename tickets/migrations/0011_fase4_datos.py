from django.db import migrations
from django.db.models import Max, Q


def forwards(apps, schema_editor):
    """Fecha del último cambio de estado para los tickets existentes.

    La usan el cierre automático y el recordatorio al cliente. Se toma del
    historial; si no hay, de la fecha de cierre o de creación.
    """
    Ticket = apps.get_model("tickets", "Ticket")
    last_change = dict(
        Ticket.objects
        .annotate(last=Max("events__created_at", filter=Q(events__kind="status")))
        .values_list("pk", "last")
    )
    for ticket in Ticket.objects.only("pk", "created_at", "closed_at").iterator():
        changed = last_change.get(ticket.pk) or ticket.closed_at or ticket.created_at
        Ticket.objects.filter(pk=ticket.pk).update(status_changed_at=changed)


class Migration(migrations.Migration):

    dependencies = [
        ("tickets", "0010_fase4_cobros_equipos_encuesta"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
