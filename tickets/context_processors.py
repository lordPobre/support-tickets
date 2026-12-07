from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from .backup import sqlite_path
from .models import AppSettings, Cobro, Ticket


def _panel_counts():
    now = timezone.now()
    end_of_day = timezone.localtime(now).replace(hour=23, minute=59, second=59, microsecond=0)
    open_q = ~Q(status__is_closed_state=True)
    unanswered = open_q & Q(first_response_at__isnull=True)
    unbilled = Q(status__is_closed_state=True, is_billed=False)
    counts = Ticket.objects.aggregate(
        open=Count("pk", filter=open_q),
        pending=Count("pk", filter=unanswered),
        today=Count("pk", filter=unanswered & Q(sla_due_at__lte=end_of_day)),
        late=Count("pk", filter=unanswered & Q(sla_due_at__lt=now)),
        waiting=Count("pk", filter=Q(status__slug="waiting-client")),
        unbilled=Count("pk", filter=unbilled),
        unbilled_total=Sum("assigned_value", filter=unbilled),
    )
    counts["cobros_pending"] = Cobro.objects.filter(status=Cobro.STATUS_PENDING).count()
    return counts


def panel_counts(request):
    """
    Contadores de la barra lateral del panel (dos consultas).
    Perezoso: solo consulta la base si la plantilla los usa.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or request.path.startswith(("/portal/", "/admin/")):
        return {}
    context = {"nav": SimpleLazyObject(_panel_counts), "palette_links": _palette_links()}
    if user.is_superuser and sqlite_path() is not None:
        context["backup_reminder"] = SimpleLazyObject(_backup_reminder)
    return context


def _backup_reminder():
    """Aviso para descargar un respaldo: nunca se hizo o pasaron 7 días o más."""
    config = AppSettings.load()
    if not config.backup_due:
        return ""
    if config.backup_downloaded_at is None:
        return "Todavía no tienes un respaldo de la base fuera del servidor."
    return f"Hace {config.backup_overdue_days} días que no descargas un respaldo de la base."


def _palette_links():
    """Atajos fijos de la paleta Ctrl+K (sin consultas a la base)."""
    links = [
        ("Inicio", reverse("dashboard")),
        ("Bandeja · sin responder", reverse("ticket_list") + "?sla=pending"),
        ("Bandeja · fuera de SLA", reverse("ticket_list") + "?sla=late"),
        ("Bandeja · abiertos", reverse("ticket_list")),
        ("Tablero", reverse("ticket_board")),
        ("Emitir cobro", reverse("cobro_new")),
        ("Cobros emitidos", reverse("cobros_list")),
        ("Inventario", reverse("inventory_list")),
        ("Agregar equipo", reverse("inventory_add")),
        ("Empresas", reverse("company_list")),
        ("Configuración", reverse("app_settings")),
        ("Nuevo ticket (admin)", reverse("admin:tickets_ticket_add")),
    ]
    return [{"type": "Ir a", "title": title, "subtitle": "", "url": url} for title, url in links]
