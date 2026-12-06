"""
Reglas de negocio que comparten el panel, el portal y las automatizaciones.

Las vistas solo leen la petición y llaman a estas funciones; así el mismo
cambio de estado, cobro o encuesta se comporta igual venga de donde venga.
"""
import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    CLOSED_SLUG, IN_PROGRESS_SLUG, OPEN_SLUG, RESOLVED_SLUG, WAITING_SLUG, IVA_RATE,
    AppSettings, Cobro, CobroItem, Ticket, TicketComment, TicketStatus,
    send_notification_email,
)

logger = logging.getLogger(__name__)

SYSTEM_ACTOR = "Sistema"


def clp(value):
    return "sin valor" if value is None else "$ " + f"{int(value):,}".replace(",", ".")


def status_by_slug(slug):
    return TicketStatus.objects.filter(slug=slug).first()


# ─────────────────────────────────────────────────────────────
#  ESTADOS
# ─────────────────────────────────────────────────────────────

def apply_status(ticket, status, actor, message=None, is_public=True):
    """
    Cambia el estado, ajusta las fechas y deja registro. Devuelve True si cambió.
    No envía emails: quien llama decide (para no mandar dos correos por una acción).
    """
    if ticket.status_id == status.pk:
        return False
    old_name = ticket.status.name if ticket.status else "sin estado"
    now = timezone.now()
    ticket.status = status
    ticket.status_changed_at = now
    ticket.reminder_sent_at = None
    fields = ["status", "closed_at", "status_changed_at", "reminder_sent_at"]
    if status.is_closed_state:
        if not ticket.closed_at:
            ticket.closed_at = now
    else:
        ticket.closed_at = None  # reabierto: deja de contar como cerrado
    if status.slug == RESOLVED_SLUG and ticket.csat_rating:
        # Se resolvió de nuevo (el cliente había dicho que no): se vuelve a preguntar
        ticket.csat_rating = ""
        ticket.csat_at = None
        fields += ["csat_rating", "csat_at"]
    ticket.save(update_fields=fields)
    ticket.log_event(
        "status", message or f"Estado: {old_name} → {status.name}", actor=actor, is_public=is_public,
    )
    return True


def change_status_and_notify(ticket, status, actor):
    """Cambio manual desde el panel (detalle, tablero): avisa si el estado lo pide."""
    changed = apply_status(ticket, status, actor)
    if changed and status.notify_client:
        ticket.send_status_update_email(status.name)
    return changed


def on_client_reply(ticket, actor):
    """
    El cliente respondió desde el portal.
    - Esperando cliente → En progreso (ya respondió lo que se le pidió).
    - Resuelto → Abierto (dice algo después de la solución: hay que mirarlo).
    Un ticket Cerrado no se reabre solo (suele ser un "gracias"); soporte
    recibe el aviso del mensaje igual y lo reabre si corresponde.
    """
    slug = ticket.status.slug if ticket.status else ""
    if slug == WAITING_SLUG:
        target = status_by_slug(IN_PROGRESS_SLUG)
        message = "El cliente respondió: vuelve a En progreso"
    elif slug == RESOLVED_SLUG:
        target = status_by_slug(OPEN_SLUG)
        message = "Reabierto: el cliente respondió después de resolverse"
    else:
        return False
    return bool(target) and apply_status(ticket, target, actor, message=message)


# ─────────────────────────────────────────────────────────────
#  ENCUESTA "¿QUEDÓ SOLUCIONADO?"
# ─────────────────────────────────────────────────────────────

def record_csat(ticket, answer, actor, comment_text=""):
    """
    Guarda la respuesta del cliente. "yes" cierra el ticket; "no" lo reabre y
    avisa a soporte. Devuelve False si el ticket ya no está esperando respuesta.
    """
    if answer not in ("yes", "no") or not ticket.asks_csat():
        return False
    ticket.csat_rating = answer
    ticket.csat_at = timezone.now()
    ticket.save(update_fields=["csat_rating", "csat_at"])

    if answer == "yes":
        ticket.log_event("csat", "El cliente confirmó que quedó solucionado", actor=actor, is_public=True)
        closed = status_by_slug(CLOSED_SLUG)
        if closed:
            apply_status(ticket, closed, actor, message="Cerrado: el cliente confirmó la solución")
        return True

    ticket.log_event("csat", "El cliente indicó que sigue el problema", actor=actor, is_public=True)
    comment_text = (comment_text or "").strip()
    if comment_text:
        TicketComment.objects.create(
            ticket=ticket, author_name=actor, author_email=ticket.requester_email,
            is_staff=False, is_internal=False, message=comment_text[:5000],
        )
    reopened = status_by_slug(OPEN_SLUG)
    if reopened:
        apply_status(ticket, reopened, actor, message="Reabierto: el cliente indicó que sigue el problema")
    admin_email = getattr(settings, "ADMIN_NOTIFICATION_EMAIL", settings.DEFAULT_FROM_EMAIL)
    send_notification_email(
        f"[No quedó solucionado] #{ticket.token} — {ticket.subject}",
        f"{actor} indicó que el ticket #{ticket.token} ({ticket.company.name}) no quedó solucionado.\n\n"
        + (f"Comentario:\n{comment_text}\n\n" if comment_text else "")
        + f"El ticket se reabrió. Ver en el panel:\n{settings.SITE_URL}/tickets/{ticket.token}/\n",
        [admin_email],
    )
    return True


# ─────────────────────────────────────────────────────────────
#  COBROS
# ─────────────────────────────────────────────────────────────

MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


class BillingError(Exception):
    """Un cobro no se puede emitir o cambiar; el mensaje va tal cual al usuario."""


def month_label(year, month):
    return f"{MONTHS[month - 1].capitalize()} {year}"


def period_label_for(dates):
    """Fechas de cierre → "Noviembre 2026" o "Octubre – Noviembre 2026"."""
    months = sorted({(d.year, d.month) for d in dates if d})
    if not months:
        return month_label(*divmod_month(timezone.localdate()))
    first, last = months[0], months[-1]
    if first == last:
        return month_label(*first)
    if first[0] == last[0]:
        return f"{MONTHS[first[1] - 1].capitalize()} – {month_label(*last)}"
    return f"{month_label(*first)} – {month_label(*last)}"


def divmod_month(day):
    return day.year, day.month


def billable_tickets(company=None):
    """Resueltos o cerrados que todavía no entran en ningún cobro."""
    qs = (
        Ticket.objects.select_related("company", "status")
        .filter(status__is_closed_state=True, is_billed=False, cobro__isnull=True)
        .order_by("closed_at", "created_at")
    )
    if company is not None:
        qs = qs.filter(company=company)
    return qs


def iva_for(subtotal, rate=IVA_RATE):
    """IVA en pesos, redondeado al peso (los pesos no tienen decimales)."""
    return (Decimal(subtotal) * rate / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def cobro_amounts(subtotal, add_iva):
    """(tasa, iva, total) de un cobro con o sin IVA."""
    rate = IVA_RATE if add_iva else 0
    iva = iva_for(subtotal, rate) if rate else Decimal(0)
    return rate, iva, Decimal(subtotal) + iva


def due_date_for(issued_on, config=None):
    days = (config or AppSettings.load()).payment_days
    return issued_on + timedelta(days=days) if days else None


def emit_cobro(company, ticket_ids, actor, add_iva=False):
    """Crea el cobro con número correlativo del año y marca sus tickets como facturados.

    add_iva suma el IVA al total; se decide en cada cobro."""
    ticket_ids = [int(i) for i in ticket_ids if str(i).isdigit()]
    if not ticket_ids:
        raise BillingError("Marca al menos un ticket para el cobro.")

    with transaction.atomic():
        tickets = list(billable_tickets(company).filter(pk__in=ticket_ids))
        if len(tickets) != len(set(ticket_ids)):
            raise BillingError(
                "Algunos tickets ya no se pueden cobrar (entraron en otro cobro o cambiaron de estado). "
                "Revisa la lista y vuelve a intentar."
            )
        missing = [t.token for t in tickets if t.assigned_value is None]
        if missing:
            raise BillingError(f"Estos tickets no tienen valor: {', '.join(missing)}.")

        local_closed = [timezone.localtime(t.closed_at).date() if t.closed_at else None for t in tickets]
        subtotal = sum(t.assigned_value for t in tickets)
        iva_rate, iva_amount, total = cobro_amounts(subtotal, add_iva)
        today = timezone.localdate()
        year = today.year
        cobro = None
        for _ in range(5):  # dos emisiones al mismo tiempo pueden pedir el mismo número
            try:
                with transaction.atomic():
                    cobro = Cobro.objects.create(
                        number=Cobro.next_number(year), company=company,
                        period_label=period_label_for(local_closed), total=total, issued_by=actor,
                        iva_rate=iva_rate, iva_amount=iva_amount, due_date=due_date_for(today),
                    )
                break
            except IntegrityError:
                continue
        if cobro is None:
            raise BillingError("No se pudo asignar un número al cobro. Intenta de nuevo.")

        CobroItem.objects.bulk_create([
            CobroItem(
                cobro=cobro, ticket=t, token=t.token, subject=t.subject, category=t.category,
                requester=t.requester_name, closed_at=t.closed_at, value=t.assigned_value,
            )
            for t in tickets
        ])
        Ticket.objects.filter(pk__in=[t.pk for t in tickets]).update(cobro=cobro, is_billed=True)
        for t in tickets:
            t.log_event("billed", f"Incluido en el cobro {cobro.number}", actor=actor)
    return cobro


def set_cobro_iva(cobro, add_iva, actor):
    """Agrega o quita el IVA de un cobro pendiente (sin anularlo ni gastar otro número)."""
    if cobro.status != Cobro.STATUS_PENDING:
        raise BillingError("Solo se puede cambiar el IVA de un cobro pendiente de pago.")
    subtotal = sum(i.value for i in cobro.items.all())
    cobro.iva_rate, cobro.iva_amount, cobro.total = cobro_amounts(subtotal, add_iva)
    cobro.save(update_fields=["iva_rate", "iva_amount", "total"])
    logger.info("[COBRO] %s IVA %s por %s", cobro.number, "agregado" if add_iva else "quitado", actor)


def set_cobro_paid(cobro, paid, actor):
    if cobro.status == Cobro.STATUS_VOID:
        raise BillingError("Un cobro anulado no se puede marcar como pagado.")
    cobro.status = Cobro.STATUS_PAID if paid else Cobro.STATUS_PENDING
    cobro.paid_at = timezone.now() if paid else None
    cobro.save(update_fields=["status", "paid_at"])
    logger.info("[COBRO] %s %s por %s", cobro.number, cobro.status, actor)


def void_cobro(cobro, actor):
    """Anula el cobro y libera sus tickets para que entren en otro."""
    if cobro.status == Cobro.STATUS_VOID:
        return
    with transaction.atomic():
        cobro.status = Cobro.STATUS_VOID
        cobro.voided_at = timezone.now()
        cobro.save(update_fields=["status", "voided_at"])
        tickets = list(Ticket.objects.filter(cobro=cobro))
        Ticket.objects.filter(cobro=cobro).update(cobro=None, is_billed=False)
        for t in tickets:
            t.log_event("billed", f"Cobro {cobro.number} anulado: vuelve a por cobrar", actor=actor)


# ─────────────────────────────────────────────────────────────
#  AUTOMATIZACIONES
# ─────────────────────────────────────────────────────────────

AUTOMATION_INTERVAL = timedelta(hours=1)
MAX_EMAILS_PER_RUN = 20  # corren dentro de una petición en PythonAnywhere: que no tarde


def run_automations(now=None, force=False):
    """
    Cierre automático, aviso de SLA vencido y recordatorio al cliente.

    Sin tareas programadas (cuenta gratis de PythonAnywhere) se llama al abrir
    el panel, como mucho una vez por hora. También: `python manage.py automatizaciones`.
    Devuelve un resumen, o None si todavía no tocaba correr.
    """
    now = now or timezone.now()
    config = AppSettings.load()
    if not force and config.automations_ran_at and now - config.automations_ran_at < AUTOMATION_INTERVAL:
        return None
    # Se marca antes de trabajar: si llegan dos peticiones juntas, corre una sola
    claimed = AppSettings.objects.filter(pk=config.pk, automations_ran_at=config.automations_ran_at).update(
        automations_ran_at=now
    )
    if not claimed and not force:
        return None

    summary = {"closed": 0, "alerted": 0, "reminded": 0}

    if config.autoclose_enabled:
        closed_status = status_by_slug(CLOSED_SLUG)
        if closed_status:
            limit = now - timedelta(days=config.autoclose_days)
            stale = Ticket.objects.select_related("status", "company").filter(
                status__slug=RESOLVED_SLUG, status_changed_at__lte=limit,
            )
            for ticket in stale:
                if apply_status(
                    ticket, closed_status, SYSTEM_ACTOR,
                    message=f"Cerrado automáticamente: {config.autoclose_days} días resuelto sin respuesta",
                ):
                    summary["closed"] += 1

    if config.sla_alert_enabled:
        # Solo los que vencieron en la última semana: al activar la función no
        # llega un aviso por cada ticket viejo.
        overdue = list(
            Ticket.objects.select_related("company")
            .filter(first_response_at__isnull=True, sla_alert_sent_at__isnull=True,
                    sla_due_at__lt=now, sla_due_at__gte=now - timedelta(days=7))
            .exclude(status__is_closed_state=True)
            .order_by("sla_due_at")[:MAX_EMAILS_PER_RUN]
        )
        if overdue:
            lines = "\n".join(
                f"- #{t.token} · {t.company.name} · {t.subject} (venció {timezone.localtime(t.sla_due_at):%d/%m %H:%M})"
                for t in overdue
            )
            admin_email = getattr(settings, "ADMIN_NOTIFICATION_EMAIL", settings.DEFAULT_FROM_EMAIL)
            send_notification_email(
                f"[Fuera de SLA] {len(overdue)} ticket(s) sin primera respuesta",
                f"Estos tickets vencieron sin primera respuesta:\n\n{lines}\n\n"
                f"Bandeja: {settings.SITE_URL}/tickets/?sla=late\n",
                [admin_email],
            )
            Ticket.objects.filter(pk__in=[t.pk for t in overdue]).update(sla_alert_sent_at=now)
            summary["alerted"] = len(overdue)

    if config.reminder_enabled:
        waiting = list(
            Ticket.objects.select_related("company").filter(
                status__slug=WAITING_SLUG, reminder_sent_at__isnull=True,
                status_changed_at__lte=now - timedelta(days=config.reminder_days),
            )[:MAX_EMAILS_PER_RUN]
        )
        for ticket in waiting:
            ticket.send_waiting_reminder_email()
            ticket.log_event("auto", "Se recordó al cliente que esperamos su respuesta", actor=SYSTEM_ACTOR)
        Ticket.objects.filter(pk__in=[t.pk for t in waiting]).update(reminder_sent_at=now)
        summary["reminded"] = len(waiting)

    if any(summary.values()):
        logger.info("[AUTOMATIZACIONES] %s", summary)
    return summary


def run_automations_safely():
    """Para llamar desde una vista: un error aquí nunca debe romper el panel."""
    try:
        return run_automations()
    except Exception:  # noqa: BLE001 — se registra y el panel sigue
        logger.exception("[AUTOMATIZACIONES] Falló la ejecución")
        return None
