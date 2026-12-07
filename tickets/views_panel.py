"""
Pantallas del panel agregadas en la fase 4: cobros, tablero, búsqueda rápida
(Ctrl+K), empresas y configuración.
"""
import logging
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import portal_auth
from .backup import build_backup_zip, media_is_local, sqlite_path
from .exports import render_cobro_draft_pdf, render_cobro_pdf
from .forms import BillingSettingsForm, CompanyUserPanelForm
from .models import (
    IVA_RATE, RESOLVED_SLUG, AppSettings, CannedResponse, Cobro, Company, CompanyUser, Equipment, Ticket,
    TicketPriority, TicketStatus,
)
from .services import (
    BillingError, billable_tickets, change_status_and_notify, clp, cobro_amounts, due_date_for, emit_cobro,
    month_label, period_label_for, run_automations, set_cobro_iva, set_cobro_paid, void_cobro,
)
from .views import _actor, _safe_next

logger = logging.getLogger(__name__)


def _is_ajax(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


# ─────────────────────────────────────────────────────────────
#  COBROS
# ─────────────────────────────────────────────────────────────

COBRO_TABS = [("all", "Todos"), ("pending", "Pendientes"), ("paid", "Pagados"), ("void", "Anulados")]


@login_required
def cobros_list(request):
    tab = request.GET.get("estado", "all")
    if tab not in dict(COBRO_TABS):
        tab = "all"
    cobros = Cobro.objects.select_related("company").annotate(items_count=Count("items"))
    totals = Cobro.objects.aggregate(
        pending_total=Sum("total", filter=Q(status=Cobro.STATUS_PENDING)),
        pending_count=Count("pk", filter=Q(status=Cobro.STATUS_PENDING)),
        paid_total=Sum("total", filter=Q(status=Cobro.STATUS_PAID)),
        paid_count=Count("pk", filter=Q(status=Cobro.STATUS_PAID)),
    )
    billable = billable_tickets().aggregate(
        total=Sum("assigned_value"), count=Count("pk", filter=Q(assigned_value__isnull=False)),
    )
    context = {
        "cobros": cobros if tab == "all" else cobros.filter(status=tab),
        "tab": tab,
        "tabs": COBRO_TABS,
        "totals": totals,
        "billable": billable,
    }
    return render(request, "tickets/cobros_list.html", context)


def _billing_scope(request):
    """Empresa y período elegidos en "Emitir cobro" (GET o POST)."""
    data = request.POST if request.method == "POST" else request.GET
    companies = list(
        Company.objects.filter(is_active=True).annotate(
            billable_count=Count("tickets", filter=Q(
                tickets__status__is_closed_state=True, tickets__is_billed=False,
                tickets__cobro__isnull=True)),
        ).order_by("-billable_count", "name")
    )
    company_id = data.get("company", "")
    company = next((c for c in companies if str(c.pk) == company_id), None)
    if company is None:
        company = next((c for c in companies if c.billable_count), companies[0] if companies else None)

    tickets = billable_tickets(company) if company else Ticket.objects.none()
    months = sorted(
        {(timezone.localtime(t.closed_at).year, timezone.localtime(t.closed_at).month)
         for t in tickets if t.closed_at},
        reverse=True,
    )
    periods = [("all", "Todos los pendientes")] + [
        (f"{y}-{m:02d}", month_label(y, m)) for y, m in months
    ]
    period = data.get("period", "all")
    if period not in dict(periods):
        period = "all"
    if period != "all":
        y, m = (int(x) for x in period.split("-"))
        start = timezone.make_aware(datetime(y, m, 1))
        end = timezone.make_aware(datetime(y + (m == 12), m % 12 + 1, 1))
        tickets = tickets.filter(closed_at__gte=start, closed_at__lt=end)
    return companies, company, periods, period, tickets


@login_required
def cobro_new(request):
    companies, company, periods, period, tickets = _billing_scope(request)

    if request.method == "POST" and company:
        try:
            cobro = emit_cobro(company, request.POST.getlist("tickets"), _actor(request),
                               add_iva=request.POST.get("add_iva") == "1")
        except BillingError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"Cobro {cobro.number} emitido por {clp(cobro.total)}.")
            return redirect("cobro_detail", pk=cobro.pk)

    tickets = list(tickets)
    with_value = [t for t in tickets if t.assigned_value is not None]
    config = AppSettings.load()
    add_iva = request.POST.get("add_iva") == "1" if request.method == "POST" else False
    selected_total = sum(t.assigned_value for t in with_value)
    _, iva_amount, total_with_iva = cobro_amounts(selected_total, add_iva)
    context = {
        "companies": companies,
        "company": company,
        "periods": periods,
        "period": period,
        "tickets": tickets,
        "selected_total": selected_total,
        "selected_count": len(with_value),
        "add_iva": add_iva,
        "iva_rate": IVA_RATE,
        "iva_amount": iva_amount,
        "total_with_iva": total_with_iva,
        "due_date": due_date_for(timezone.localdate(), config),
        "payment_ready": bool(config.payment_rows),
        "missing_count": len(tickets) - len(with_value),
        "next_number": Cobro.next_number(timezone.localdate().year),
        "period_label": period_label_for(
            [timezone.localtime(t.closed_at).date() for t in with_value if t.closed_at]
        ) if with_value else dict(periods).get(period, ""),
    }
    return render(request, "tickets/cobro_new.html", context)


@login_required
@require_POST
def cobro_preview_pdf(request):
    """Vista previa del PDF con los tickets marcados, sin emitir nada."""
    _, company, _, _, tickets = _billing_scope(request)
    ids = {i for i in request.POST.getlist("tickets") if i.isdigit()}
    chosen = [t for t in tickets if str(t.pk) in ids and t.assigned_value is not None]
    buffer = render_cobro_draft_pdf(
        company, chosen, add_iva=request.POST.get("add_iva") == "1",
        period_label=period_label_for([timezone.localtime(t.closed_at).date() for t in chosen if t.closed_at]),
    )
    response = HttpResponse(buffer.read(), content_type="application/pdf")
    response["Content-Disposition"] = 'inline; filename="cobro_borrador.pdf"'
    return response


@login_required
def cobro_detail(request, pk):
    cobro = get_object_or_404(Cobro.objects.select_related("company"), pk=pk)
    return render(request, "tickets/cobro_detail.html", {
        "cobro": cobro,
        "items": cobro.items.select_related("ticket"),
        "iva_rate": IVA_RATE,
    })


@login_required
def cobro_pdf(request, pk):
    cobro = get_object_or_404(Cobro.objects.select_related("company"), pk=pk)
    buffer = render_cobro_pdf(cobro)
    response = HttpResponse(buffer.read(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{cobro.number}.pdf"'
    return response


@login_required
@require_POST
def cobro_action(request, pk):
    cobro = get_object_or_404(Cobro, pk=pk)
    action = request.POST.get("action", "")
    actor = _actor(request)
    try:
        if action == "pay":
            set_cobro_paid(cobro, True, actor)
            messages.success(request, f"{cobro.number} marcado como pagado.")
        elif action == "unpay":
            set_cobro_paid(cobro, False, actor)
            messages.success(request, f"{cobro.number} vuelve a pendiente de pago.")
        elif action in ("iva_on", "iva_off"):
            set_cobro_iva(cobro, action == "iva_on", actor)
            cobro.refresh_from_db()
            messages.success(
                request,
                f"{cobro.number}: IVA {'agregado' if action == 'iva_on' else 'quitado'}. "
                f"Total {clp(cobro.total)}. Descarga el PDF de nuevo si ya lo habías enviado.",
            )
        elif action == "void":
            void_cobro(cobro, actor)
            messages.success(request, f"{cobro.number} anulado. Sus tickets volvieron a «por cobrar».")
        else:
            messages.error(request, "Acción no reconocida.")
    except BillingError as e:
        messages.error(request, str(e))
    return redirect(_safe_next(request, request.POST.get("next", "")) or reverse("cobro_detail", args=[cobro.pk]))


# ─────────────────────────────────────────────────────────────
#  TABLERO (KANBAN)
# ─────────────────────────────────────────────────────────────

BOARD_RESOLVED_LIMIT = 30


@login_required
def ticket_board(request):
    company_id = request.GET.get("company", "")
    base = Ticket.objects.select_related("company", "status", "priority")
    if company_id.isdigit():
        base = base.filter(company_id=company_id)

    columns = []
    for status in TicketStatus.objects.filter(is_closed_state=False).order_by("order"):
        cards = list(base.filter(status=status).order_by("sla_due_at", "-created_at"))
        columns.append({"status": status, "cards": cards, "is_resolved": False})

    resolved = TicketStatus.objects.filter(slug=RESOLVED_SLUG).first() or \
        TicketStatus.objects.filter(is_closed_state=True).order_by("order").first()
    if resolved:
        to_bill = base.filter(status__is_closed_state=True, is_billed=False)
        cards = list(to_bill.order_by("-closed_at")[:BOARD_RESOLVED_LIMIT])
        columns.append({
            "status": resolved, "cards": cards, "is_resolved": True,
            "hidden": max(to_bill.count() - len(cards), 0),
        })

    for col in columns:
        col["total"] = sum(c.assigned_value for c in col["cards"] if c.assigned_value is not None)
    return render(request, "tickets/ticket_board.html", {
        "columns": columns,
        "companies": Company.objects.filter(is_active=True),
        "company_id": company_id,
        "move_targets": [c["status"] for c in columns],
    })


@login_required
@require_POST
def ticket_move(request, token):
    """Cambia el estado desde el tablero (arrastrar o menú "Mover a")."""
    ticket = get_object_or_404(Ticket.objects.select_related("company", "status"), token=token)
    status_id = request.POST.get("status_id", "")
    status = TicketStatus.objects.filter(pk=status_id).first() if status_id.isdigit() else None
    if not status:
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": "Estado no encontrado."}, status=400)
        messages.error(request, "Estado no encontrado.")
    else:
        changed = change_status_and_notify(ticket, status, _actor(request))
        text = f"{ticket.token} pasó a {status.name}." if changed else f"{ticket.token} ya estaba en {status.name}."
        if changed and status.notify_client:
            text += " Se avisó al cliente."
        if _is_ajax(request):
            return JsonResponse({"ok": True, "changed": changed, "message": text})
        messages.success(request, text)
    return redirect(_safe_next(request, request.POST.get("next", "")) or reverse("ticket_board"))


# ─────────────────────────────────────────────────────────────
#  BÚSQUEDA RÁPIDA (Ctrl+K)
# ─────────────────────────────────────────────────────────────

@login_required
def quick_search(request):
    q = request.GET.get("q", "").strip()
    results = []
    if len(q) >= 2:
        tickets = (
            Ticket.objects.select_related("company", "status")
            .filter(Q(token__iexact=q) | Q(token__istartswith=q) | Q(subject__icontains=q)
                    | Q(requester_name__icontains=q) | Q(requester_email__icontains=q))
            .order_by("-created_at")[:6]
        )
        for t in tickets:
            results.append({
                "type": "Ticket", "title": t.subject,
                "subtitle": f"{t.token} · {t.company.name} · {t.status.name if t.status else 'sin estado'}",
                "url": reverse("ticket_detail", args=[t.token]) + "?view=all",
            })
        for c in Company.objects.filter(name__icontains=q)[:4]:
            results.append({
                "type": "Empresa", "title": c.name, "subtitle": c.contact_email,
                "url": reverse("company_list") + f"?c={c.pk}",
            })
        equipment = Equipment.objects.select_related("company", "assigned_to").filter(
            Q(serial_number__icontains=q) | Q(brand__icontains=q) | Q(model__icontains=q)
            | Q(assigned_to__name__icontains=q)
        )[:4]
        for e in equipment:
            results.append({
                "type": "Equipo", "title": f"{e.brand} {e.model}",
                "subtitle": f"{e.serial_number} · {e.company.name}" + (f" · {e.assigned_to.name}" if e.assigned_to else ""),
                "url": reverse("inventory_detail", args=[e.pk]),
            })
        results.append({
            "type": "Buscar", "title": f"Buscar «{q}» en todos los tickets", "subtitle": "Abre la bandeja con este texto",
            "url": reverse("ticket_list") + "?" + urlencode({"view": "all", "q": q}),
        })
    return JsonResponse({"results": results})


# ─────────────────────────────────────────────────────────────
#  EMPRESAS
# ─────────────────────────────────────────────────────────────

@login_required
def company_list(request):
    open_form = request.GET.get("nuevo") == "1"
    editing = request.GET.get("editar", "")
    return _render_companies(request, request.GET.get("c", ""), open_new=open_form,
                             editing_id=int(editing) if editing.isdigit() else None)


def _render_companies(request, selected_id, new_form=None, edit_form=None, open_new=False, editing_id=None):
    now = timezone.now()
    companies = list(
        Company.objects.annotate(
            users_count=Count("users", distinct=True),
            open_count=Count("tickets", filter=~Q(tickets__status__is_closed_state=True), distinct=True),
        ).order_by("-is_active", "name")
    )
    company = next((c for c in companies if str(c.pk) == str(selected_id)), companies[0] if companies else None)

    detail = None
    if company:
        tickets = company.tickets.all()
        answered = tickets.filter(csat_at__gte=now - timedelta(days=90)).exclude(csat_rating="")
        answered_count = answered.count()
        users = list(company.users.order_by("-is_active", "-is_manager", "name"))
        # Cada fila lleva su formulario de edición (oculto hasta apretar "Editar")
        for u in users:
            u.form = edit_form if edit_form is not None and edit_form.instance.pk == u.pk \
                else CompanyUserPanelForm(instance=u, company=company, prefix=f"u{u.pk}")
            u.editing = u.pk == editing_id or (edit_form is not None and edit_form.instance.pk == u.pk)
        detail = {
            "open": tickets.exclude(status__is_closed_state=True).count(),
            "late": tickets.filter(first_response_at__isnull=True, sla_due_at__lt=now)
                           .exclude(status__is_closed_state=True).count(),
            "billable": billable_tickets(company).aggregate(s=Sum("assigned_value"))["s"],
            "equipment": company.equipment.count(),
            "csat_count": answered_count,
            "csat_pct": round(100 * answered.filter(csat_rating="yes").count() / answered_count)
            if answered_count else None,
            "users": users,
            "portal_url": request.build_absolute_uri(reverse("portal_home", args=[company.slug])),
            "cobros_pending": company.cobros.filter(status=Cobro.STATUS_PENDING).count(),
            "new_form": new_form or CompanyUserPanelForm(company=company, prefix="nuevo"),
            "new_open": open_new or new_form is not None,
        }
    return render(request, "tickets/companies.html", {
        "companies": companies, "company": company, "detail": detail,
    })


@login_required
@require_POST
def company_user_save(request, company_pk, user_pk=None):
    """Agrega o edita un usuario del portal sin salir de Empresas."""
    company = get_object_or_404(Company, pk=company_pk)
    instance = get_object_or_404(CompanyUser, pk=user_pk, company=company) if user_pk else None
    prefix = f"u{instance.pk}" if instance else "nuevo"
    form = CompanyUserPanelForm(request.POST, instance=instance, company=company, prefix=prefix)
    if not form.is_valid():
        # Vuelve a la misma pantalla con el formulario abierto y los errores al lado de cada campo
        if instance:
            return _render_companies(request, company.pk, edit_form=form)
        return _render_companies(request, company.pk, new_form=form)

    user = form.save(commit=False)
    user.company = company
    user.save()
    back = reverse("company_list") + f"?c={company.pk}#usuarios"
    if instance:
        messages.success(request, f"{user.name} quedó guardado.")
    elif form.cleaned_data.get("invite"):
        if portal_auth.send_password_link(user, invitation=True):
            messages.success(request, f"{user.name} agregado. Le enviamos la invitación a {user.email}.")
        else:
            messages.error(request, f"{user.name} agregado, pero no se pudo enviar la invitación a {user.email}. "
                                    "Revisa la configuración de Resend y usa «Invitar» de nuevo.")
    else:
        messages.success(request, f"{user.name} agregado. Cuando quieras, usa «Invitar» para que cree su contraseña.")
    return redirect(back)


# ─────────────────────────────────────────────────────────────
#  CONFIGURACIÓN
# ─────────────────────────────────────────────────────────────

PRIORITY_HINTS = {
    "critical": "Nadie puede trabajar o afecta a toda la empresa",
    "high": "Una persona no puede trabajar",
    "medium": "Se puede trabajar con dificultad",
    "low": "Consultas y solicitudes sin urgencia",
}


def _int_in_range(value, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


@login_required
def app_settings(request):
    config = AppSettings.load()

    if request.method == "POST":
        section = request.POST.get("section", "")

        if section == "sla":
            changed = []
            for priority in TicketPriority.objects.all():
                hours = _int_in_range(request.POST.get(f"sla_{priority.pk}"), 1, 720)
                if hours and hours != priority.sla_hours:
                    priority.sla_hours = hours
                    priority.save(update_fields=["sla_hours"])
                    changed.append(priority)
            # Recalcula el vencimiento de los tickets abiertos que aún esperan respuesta
            for ticket in Ticket.objects.filter(priority__in=changed, first_response_at__isnull=True) \
                    .exclude(status__is_closed_state=True).select_related("priority"):
                ticket.save(update_fields=["sla_due_at"])
            messages.success(request, "Plazos de SLA guardados." if changed else "No había cambios en el SLA.")

        elif section == "states":
            for status in TicketStatus.objects.all():
                notify = request.POST.get(f"notify_{status.pk}") == "1"
                if notify != status.notify_client:
                    status.notify_client = notify
                    status.save(update_fields=["notify_client"])
            messages.success(request, "Estados guardados.")

        elif section == "automations":
            config.csat_enabled = request.POST.get("csat_enabled") == "1"
            config.autoclose_enabled = request.POST.get("autoclose_enabled") == "1"
            config.sla_alert_enabled = request.POST.get("sla_alert_enabled") == "1"
            config.reminder_enabled = request.POST.get("reminder_enabled") == "1"
            config.autoclose_days = _int_in_range(request.POST.get("autoclose_days"), 1, 60) or config.autoclose_days
            config.reminder_days = _int_in_range(request.POST.get("reminder_days"), 1, 30) or config.reminder_days
            config.save()
            messages.success(request, "Automatizaciones guardadas.")

        elif section == "billing":
            form = BillingSettingsForm(request.POST, instance=config)
            if form.is_valid():
                form.save()
                messages.success(request, "Datos para cobros guardados.")
            else:
                return _render_settings(request, config, billing_form=form)

        elif section == "run":
            summary = run_automations(force=True)
            messages.success(
                request,
                f"Automatizaciones ejecutadas: {summary['closed']} cerrado(s), "
                f"{summary['alerted']} aviso(s) de SLA, {summary['reminded']} recordatorio(s).",
            )

        elif section == "canned":
            ops = request.POST.getlist("op")  # el botón Eliminar agrega op=delete al formulario de edición
            op = "delete" if "delete" in ops else (ops[-1] if ops else "")
            title = request.POST.get("title", "").strip()[:100]
            body = request.POST.get("body", "").strip()
            canned_id = request.POST.get("id", "")
            canned = CannedResponse.objects.filter(pk=canned_id).first() if canned_id.isdigit() else None
            if op == "delete" and canned:
                canned.delete()
                messages.success(request, f"Respuesta «{canned.title}» eliminada.")
            elif op in ("create", "update") and (not title or not body):
                messages.error(request, "La respuesta necesita título y texto.")
            elif op == "create":
                CannedResponse.objects.create(title=title, body=body)
                messages.success(request, f"Respuesta «{title}» creada.")
            elif op == "update" and canned:
                canned.title, canned.body = title, body
                canned.is_active = request.POST.get("is_active") == "1"
                canned.save(update_fields=["title", "body", "is_active"])
                messages.success(request, f"Respuesta «{title}» guardada.")
            else:
                messages.error(request, "No se encontró la respuesta.")
        return redirect(reverse("app_settings") + f"#{section or 'top'}")

    return _render_settings(request, config)


def _render_settings(request, config, billing_form=None):
    priorities = [
        {"obj": p, "hint": PRIORITY_HINTS.get(p.slug, "")}
        for p in TicketPriority.objects.order_by("-order")
    ]
    return render(request, "tickets/settings.html", {
        "config": config,
        "priorities": priorities,
        "statuses": TicketStatus.objects.all(),
        "canned": CannedResponse.objects.order_by("-is_active", "-times_used", "title"),
        "billing_form": billing_form or BillingSettingsForm(instance=config),
        "last_cobro": Cobro.objects.exclude(status=Cobro.STATUS_VOID).first(),
        "backup_available": sqlite_path() is not None,
        "backup_includes_media": media_is_local(),
    }, status=400 if billing_form is not None else 200)


@login_required
@require_POST
def backup_download(request):
    """Respaldo completo para guardar fuera del servidor. Solo superusuarios:
    trae todos los datos, incluidos los hashes de contraseñas."""
    if not request.user.is_superuser:
        raise PermissionDenied
    if sqlite_path() is None:
        messages.info(request, "La base no es SQLite: respáldala desde tu proveedor (por ejemplo, Railway).")
        return redirect(reverse("app_settings") + "#backup")
    archive = build_backup_zip()
    AppSettings.load()
    AppSettings.objects.filter(pk=1).update(backup_downloaded_at=timezone.now())
    logger.info("[RESPALDO] Descargado por %s", request.user.get_username())
    return FileResponse(archive, as_attachment=True, content_type="application/zip",
                        filename=f"solvo-respaldo-{timezone.localtime():%Y%m%d-%H%M}.zip")
