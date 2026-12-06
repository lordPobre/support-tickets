from datetime import timedelta

from django.db import migrations
from django.db.models import Min, Q


# Estados que no avisan al cliente por email: "Abierto" (lo acaba de crear él)
# y "Cerrado" (cierre administrativo; "Resuelto" es el que sí avisa).
NO_NOTIFY_SLUGS = ["open", "closed"]

DEFAULT_RESPONSES = [
    (
        "Recibido, lo reviso hoy",
        "Hola {nombre}, recibí tu ticket {token}. Lo reviso hoy y te escribo apenas tenga novedades.",
    ),
    (
        "Pedir acceso remoto",
        "Hola {nombre}, para revisarlo necesito conectarme a tu equipo. "
        "¿Puedes abrir AnyDesk y enviarme el código que aparece?",
    ),
    (
        "Solucionado, confirmar",
        "Listo {nombre}, quedó resuelto. Si algo sigue fallando, responde este mensaje y lo reviso de nuevo.",
    ),
]


def forwards(apps, schema_editor):
    Ticket = apps.get_model("tickets", "Ticket")
    TicketStatus = apps.get_model("tickets", "TicketStatus")
    CannedResponse = apps.get_model("tickets", "CannedResponse")

    # 1. Vencimiento del SLA y primera respuesta para los tickets existentes.
    #    update() directo: el modelo histórico no tiene el save() que lo calcula.
    first_staff_reply = (
        Ticket.objects
        .annotate(first_reply=Min("comments__created_at", filter=Q(
            comments__is_staff=True, comments__is_internal=False)))
        .values_list("pk", "first_reply")
    )
    replies = dict(first_staff_reply)
    for ticket in Ticket.objects.select_related("priority").iterator():
        due = None
        if ticket.priority_id:
            due = ticket.created_at + timedelta(hours=ticket.priority.sla_hours)
        Ticket.objects.filter(pk=ticket.pk).update(
            sla_due_at=due, first_response_at=replies.get(ticket.pk)
        )

    # 2. Qué estados avisan al cliente.
    TicketStatus.objects.filter(slug__in=NO_NOTIFY_SLUGS).update(notify_client=False)

    # 3. Respuestas guardadas de ejemplo (solo si no hay ninguna).
    if not CannedResponse.objects.exists():
        for title, body in DEFAULT_RESPONSES:
            CannedResponse.objects.create(title=title, body=body)


class Migration(migrations.Migration):

    dependencies = [
        ("tickets", "0008_fase2_sla_eventos_respuestas"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
