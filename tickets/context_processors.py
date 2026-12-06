from django.db.models import Count, Q, Sum
from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from .models import Ticket


def _panel_counts():
    now = timezone.now()
    end_of_day = timezone.localtime(now).replace(hour=23, minute=59, second=59, microsecond=0)
    open_q = ~Q(status__is_closed_state=True)
    unanswered = open_q & Q(first_response_at__isnull=True)
    unbilled = Q(status__is_closed_state=True, is_billed=False)
    return Ticket.objects.aggregate(
        open=Count("pk", filter=open_q),
        pending=Count("pk", filter=unanswered),
        today=Count("pk", filter=unanswered & Q(sla_due_at__lte=end_of_day)),
        late=Count("pk", filter=unanswered & Q(sla_due_at__lt=now)),
        waiting=Count("pk", filter=Q(status__slug="waiting-client")),
        unbilled=Count("pk", filter=unbilled),
        unbilled_total=Sum("assigned_value", filter=unbilled),
    )


def panel_counts(request):
    """
    Contadores de la barra lateral del panel (una sola consulta).
    Perezoso: solo consulta la base si la plantilla los usa.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or request.path.startswith(("/portal/", "/admin/")):
        return {}
    return {"nav": SimpleLazyObject(_panel_counts)}
