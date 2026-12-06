from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib.auth.views import LoginView
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, IntegerField, Max, Q, Sum, Value, When
from django.http import HttpResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify

from .models import CannedResponse, Company, CompanyUser, Ticket, TicketStatus, TicketPriority
from .forms import TicketPublicForm, TicketCommentForm, TicketSearchForm
from .exports import generate_ticket_pdf, generate_ticket_image


# ─────────────────────────────────────────────────────────────
#  BLOQUEO POR INTENTOS FALLIDOS (panel TI y portal)
# ─────────────────────────────────────────────────────────────

LOCKOUT_MESSAGE = "Demasiados intentos fallidos. Espera 15 minutos antes de volver a intentar."


def _lockout_key(scope, identifier):
    return f"login-fail:{scope}:{identifier.strip().lower()}"


def _is_locked(key):
    return cache.get(key, 0) >= settings.LOGIN_MAX_ATTEMPTS


def _register_failure(key):
    attempts = cache.get(key, 0) + 1
    cache.set(key, attempts, settings.LOGIN_LOCKOUT_SECONDS)
    return attempts


def _clear_failures(key):
    cache.delete(key)


def _safe_next(request, url):
    """Devuelve url solo si apunta a este mismo sitio (evita open redirect)."""
    if url and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return url
    return ""


class RateLimitedLoginView(LoginView):
    """Login del panel TI con bloqueo tras varios intentos fallidos por usuario."""

    def _key(self):
        return _lockout_key("staff", self.request.POST.get("username", ""))

    def post(self, request, *args, **kwargs):
        if _is_locked(self._key()):
            return self.render_to_response(
                self.get_context_data(form=self.get_form(), lockout_error=LOCKOUT_MESSAGE)
            )
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        _clear_failures(self._key())
        return super().form_valid(form)

    def form_invalid(self, form):
        _register_failure(self._key())
        return super().form_invalid(form)


# ─────────────────────────────────────────────────────────────
#  FILTROS DE TICKETS (lista, Excel y PDF de cobro)
# ─────────────────────────────────────────────────────────────

def _filter_tickets(request, default_view="all"):
    """
    Aplica los filtros de la lista de tickets.

    default_view: la bandeja abre en "open" (abiertos); los exportes reciben la
    vista explícita en la URL, así nunca difieren de lo que se ve.

    La usan la lista, el Excel y el PDF de cobro, así lo que se exporta o se
    cobra es exactamente lo que se ve en pantalla. Valores inválidos en la URL
    se ignoran en vez de provocar un error 500.
    """
    tickets = Ticket.objects.select_related("company", "status", "priority").order_by("-created_at")
    filters = {
        "company":   request.GET.get("company", "").strip(),
        "status":    request.GET.get("status", "").strip(),
        "priority":  request.GET.get("priority", "").strip(),
        "category":  request.GET.get("category", "").strip(),
        "billed":    request.GET.get("billed", "").strip(),
        "date_from": request.GET.get("date_from", "").strip(),
        "date_to":   request.GET.get("date_to", "").strip(),
        "q":         request.GET.get("q", "").strip(),
        "sla":       request.GET.get("sla", "").strip(),
    }

    if filters["company"].isdigit():
        tickets = tickets.filter(company_id=filters["company"])
    if filters["status"].isdigit():
        tickets = tickets.filter(status_id=filters["status"])
    if filters["priority"].isdigit():
        tickets = tickets.filter(priority_id=filters["priority"])
    if filters["category"]:
        tickets = tickets.filter(category=filters["category"])
    if filters["billed"] == "1":
        tickets = tickets.filter(is_billed=True)
    elif filters["billed"] == "0":
        tickets = tickets.filter(is_billed=False)

    date_from = parse_date(filters["date_from"]) if filters["date_from"] else None
    date_to = parse_date(filters["date_to"]) if filters["date_to"] else None
    if date_from:
        tickets = tickets.filter(created_at__date__gte=date_from)
    else:
        filters["date_from"] = ""
    if date_to:
        tickets = tickets.filter(created_at__date__lte=date_to)
    else:
        filters["date_to"] = ""

    if filters["q"]:
        q = filters["q"]
        tickets = tickets.filter(
            Q(token__icontains=q) | Q(subject__icontains=q) |
            Q(requester_name__icontains=q) | Q(requester_email__icontains=q)
        )

    # Vista guardada (barra lateral). Un filtro de estado explícito manda sobre
    # "abiertos"/"esperando", si no elegir "Resuelto" dejaría la lista vacía.
    view = request.GET.get("view", "").strip() or default_view
    if view not in TICKET_VIEWS or (filters["status"].isdigit() and view in ("open", "waiting")):
        view = "all" if filters["status"].isdigit() else default_view
    filters["view"] = view
    if view == "open":
        tickets = tickets.exclude(status__is_closed_state=True)
    elif view == "waiting":
        tickets = tickets.filter(status__slug="waiting-client")
    elif view == "unbilled":
        tickets = tickets.filter(status__is_closed_state=True, is_billed=False)
    if view in ("open", "waiting"):
        # Primero lo que espera respuesta, por vencimiento; después lo ya respondido
        tickets = tickets.annotate(
            needs_reply=Case(When(first_response_at__isnull=True, then=Value(0)),
                             default=Value(1), output_field=IntegerField())
        ).order_by("needs_reply", F("sla_due_at").asc(nulls_last=True), "-created_at")

    # SLA de primera respuesta: solo tickets abiertos que aún no tienen respuesta
    if filters["sla"] in SLA_FILTERS:
        pending = tickets.filter(first_response_at__isnull=True).exclude(status__is_closed_state=True)
        now = timezone.now()
        if filters["sla"] == "pending":
            tickets = pending.order_by(F("sla_due_at").asc(nulls_last=True))
        elif filters["sla"] == "late":
            tickets = pending.filter(sla_due_at__lt=now).order_by("sla_due_at")
        elif filters["sla"] == "today":
            end_of_day = timezone.localtime(now).replace(hour=23, minute=59, second=59, microsecond=0)
            tickets = pending.filter(sla_due_at__lte=end_of_day).order_by("sla_due_at")
    else:
        filters["sla"] = ""
    return tickets, filters


SLA_FILTERS = {
    "pending": "Sin responder",
    "today":   "Vencen hoy (incluye vencidos)",
    "late":    "Fuera de SLA",
}

TICKET_VIEWS = {
    "open":     "Abiertos",
    "waiting":  "Esperando cliente",
    "unbilled": "Resueltos por cobrar",
    "all":      "Todos",
}

ADVANCED_FILTERS = ("company", "status", "priority", "category", "billed", "date_from", "date_to")
LIST_PAGE_SIZE = 50


def filters_querystring(filters, **overrides):
    """Querystring con los filtros efectivos (incluida la vista), para links y exportes."""
    data = {**filters, **overrides}
    return urlencode({k: v for k, v in data.items() if v})


def _list_title(filters):
    if filters["q"]:
        return f"Resultados para «{filters['q']}»"
    if filters["sla"]:
        return SLA_FILTERS[filters["sla"]]
    return TICKET_VIEWS[filters["view"]]


def _list_context(request, filters, tickets):
    page_obj = Paginator(tickets, LIST_PAGE_SIZE).get_page(request.GET.get("page"))
    return {
        "page_obj": page_obj,
        "tickets": page_obj.object_list,
        "filters": filters,
        "filters_qs": filters_querystring(filters),
        "list_title": _list_title(filters),
        "advanced_active": any(filters[k] for k in ADVANCED_FILTERS),
        "companies": Company.objects.filter(is_active=True),
        "statuses": TicketStatus.objects.all(),
        "priorities": TicketPriority.objects.all(),
        "category_choices": Ticket.CATEGORY_CHOICES,
        "sla_choices": SLA_FILTERS.items(),
        "view_tabs": [
            {"key": key, "label": label, "active": filters["view"] == key and not filters["sla"],
             "qs": filters_querystring(filters, view=key, sla="")}
            for key, label in TICKET_VIEWS.items()
        ],
    }


# ─────────────────────────────────────────────────────────────
#  INTERNAL DASHBOARD (requires login)
# ─────────────────────────────────────────────────────────────

@login_required
def dashboard(request):
    now = timezone.now()
    tickets = Ticket.objects.select_related("company", "status", "priority")
    open_q = ~Q(status__is_closed_state=True)
    unanswered = tickets.filter(open_q, first_response_at__isnull=True)

    # Cumplimiento del SLA de primera respuesta en los últimos 30 días
    # (cuenta los respondidos y los que ya vencieron sin respuesta)
    sla_base = tickets.filter(
        created_at__gte=now - timedelta(days=30), sla_due_at__isnull=False
    ).filter(Q(first_response_at__isnull=False) | Q(sla_due_at__lt=now))
    sla_total = sla_base.count()
    sla_met = sla_base.filter(first_response_at__lte=F("sla_due_at")).count()

    # Lo que necesita atención ahora, en orden de urgencia
    attention = []
    for t in unanswered.filter(sla_due_at__lt=now).order_by("sla_due_at")[:5]:
        attention.append({"tag": "Fuera de SLA", "classes": "bg-red-50 text-red-700", "ticket": t,
                          "meta": f"{t.company.name} · {t.token} · {t.sla['label'].lower()}"})
    for t in unanswered.filter(sla_due_at__gte=now, sla_due_at__lte=now + timedelta(hours=2)).order_by("sla_due_at")[:3]:
        attention.append({"tag": "Vence pronto", "classes": "bg-amber-50 text-amber-800", "ticket": t,
                          "meta": f"{t.company.name} · {t.token} · {t.sla['label'].lower()}"})
    for t in tickets.filter(status__slug="waiting-client", updated_at__lt=now - timedelta(days=3)).order_by("updated_at")[:3]:
        days = (now - t.updated_at).days
        attention.append({"tag": f"Esperando {days} días", "classes": "bg-violet-50 text-violet-700", "ticket": t,
                          "meta": f"{t.company.name} · {t.token} · el cliente no ha respondido"})
    unvalued = tickets.filter(status__is_closed_state=True, is_billed=False, assigned_value__isnull=True).count()

    # Tickets creados por semana (8 semanas, lunes a domingo, hora de Chile)
    today = timezone.localdate()
    first_monday = today - timedelta(days=today.weekday()) - timedelta(weeks=7)
    weeks = [{"start": first_monday + timedelta(weeks=i), "count": 0} for i in range(8)]
    start_dt = timezone.make_aware(datetime.combine(first_monday, datetime.min.time()))
    for created in Ticket.objects.filter(created_at__gte=start_dt).values_list("created_at", flat=True):
        idx = (timezone.localtime(created).date() - first_monday).days // 7
        if 0 <= idx < 8:
            weeks[idx]["count"] += 1
    peak = max(w["count"] for w in weeks)
    # Tope del eje: 4, 10 o el múltiplo de 10 siguiente, para que la línea del
    # medio caiga siempre en un número entero.
    axis_max = 4 if peak <= 4 else -(-peak // 10) * 10
    for w in weeks:
        # Texto con punto decimal: con LANGUAGE_CODE es-cl un float se mostraría
        # "40,0" y el CSS height:40,0% sería inválido (barra invisible).
        w["pct"] = f"{100 * w['count'] / axis_max:.1f}"

    month_start = timezone.make_aware(datetime.combine(today.replace(day=1), datetime.min.time()))
    companies = (
        Company.objects.filter(is_active=True)
        .annotate(
            open_count=Count("tickets", filter=~Q(tickets__status__is_closed_state=True)),
            late_count=Count("tickets", filter=Q(tickets__first_response_at__isnull=True, tickets__sla_due_at__lt=now)
                             & ~Q(tickets__status__is_closed_state=True)),
            resolved_month=Count("tickets", filter=Q(tickets__closed_at__gte=month_start)),
            unbilled_value=Sum("tickets__assigned_value",
                               filter=Q(tickets__status__is_closed_state=True, tickets__is_billed=False)),
            last_ticket=Max("tickets__created_at"),
        )
        .order_by("-open_count", "name")
    )

    context = {
        "attention": attention,
        "attention_count": len(attention) + (1 if unvalued else 0),
        "unvalued": unvalued,
        "sla_pct": round(100 * sla_met / sla_total) if sla_total else None,
        "sla_met": sla_met,
        "sla_total": sla_total,
        "weeks": weeks,
        "axis_max": axis_max,
        "axis_mid": axis_max // 2,
        "companies": companies,
        "today": today,
    }
    return render(request, "tickets/dashboard.html", context)


@login_required
def ticket_list(request):
    tickets, filters = _filter_tickets(request, default_view="open")
    return render(request, "tickets/ticket_list.html", _list_context(request, filters, tickets))


@login_required
@require_POST
def ticket_bulk(request):
    """Acciones sobre varios tickets marcados en la bandeja."""
    next_url = _safe_next(request, request.POST.get("next", "")) or reverse("ticket_list")
    tokens = request.POST.getlist("tokens")
    tickets = list(Ticket.objects.select_related("company", "status", "priority").filter(token__in=tokens))
    if not tickets:
        messages.error(request, "No marcaste ningún ticket.")
        return redirect(next_url)

    actor = _actor(request)
    action = request.POST.get("bulk_action", "")
    if action == "status":
        status = _get_status(request.POST.get("status_id"))
        if not status:
            messages.error(request, "Elige un estado.")
            return redirect(next_url)
        notify = request.POST.get("notify") == "1" and status.notify_client
        changed = emailed = 0
        for ticket in tickets:
            if apply_status(ticket, status, actor):
                changed += 1
                if notify:
                    ticket.send_status_update_email(status.name)
                    emailed += 1
        msg = f"{changed} ticket(s) pasaron a {status.name}."
        if emailed:
            msg += f" Se avisó a {emailed} cliente(s)."
        messages.success(request, msg)
    elif action in ("billed", "unbilled"):
        flag = action == "billed"
        changed = 0
        for ticket in tickets:
            if ticket.is_billed != flag:
                ticket.is_billed = flag
                ticket.save(update_fields=["is_billed"])
                ticket.log_event("billed", "Marcado como facturado" if flag else "Desmarcado como facturado",
                                 actor=actor)
                changed += 1
        messages.success(request, f"{changed} ticket(s) {'marcados' if flag else 'desmarcados'} como facturados.")
    else:
        messages.error(request, "Acción no reconocida.")
    return redirect(next_url)


def _actor(request):
    return request.user.get_full_name() or request.user.username


def _clp(value):
    return "sin valor" if value is None else "$ " + f"{int(value):,}".replace(",", ".")


def _get_status(status_id):
    if not str(status_id or "").isdigit():
        return None
    return TicketStatus.objects.filter(pk=status_id).first()


def apply_status(ticket, status, actor):
    """
    Cambia el estado, ajusta closed_at y deja registro. Devuelve True si cambió.
    No envía emails: quien llama decide (para no mandar dos correos por una acción).
    """
    if ticket.status_id == status.pk:
        return False
    old_name = ticket.status.name if ticket.status else "sin estado"
    ticket.status = status
    if status.is_closed_state:
        if not ticket.closed_at:
            ticket.closed_at = timezone.now()
    else:
        ticket.closed_at = None  # reabierto: deja de contar como cerrado
    ticket.save(update_fields=["status", "closed_at"])
    ticket.log_event("status", f"Estado: {old_name} → {status.name}", actor=actor, is_public=True)
    return True


@login_required
def ticket_detail(request, token):
    ticket = get_object_or_404(Ticket.objects.select_related("company", "status", "priority"), token=token)
    comment_form = TicketCommentForm()
    actor = _actor(request)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "comment":
            comment_form = TicketCommentForm(request.POST)
            if comment_form.is_valid():
                comment = comment_form.save(commit=False)
                comment.ticket = ticket
                comment.author_name = actor
                comment.author_email = request.user.email
                comment.is_staff = True
                # "mode" viene de las pestañas Responder / Nota interna
                comment.is_internal = request.POST.get("mode") == "note"
                comment.save()

                canned_id = request.POST.get("canned_id", "")
                if canned_id.isdigit():
                    CannedResponse.objects.filter(pk=canned_id).update(times_used=F("times_used") + 1)

                # "Enviar y marcar Resuelto": responder y cambiar estado en una sola acción
                new_status = _get_status(request.POST.get("then_status"))
                changed = bool(new_status) and apply_status(ticket, new_status, actor)

                if not comment.is_internal:
                    # Un solo email con el texto de la respuesta (y el estado nuevo, si cambió)
                    ticket.send_staff_reply_email(comment, new_status=ticket.status if changed else None)
                    msg = "Respuesta enviada al cliente."
                elif changed and new_status.notify_client:
                    ticket.send_status_update_email(new_status.name)
                    msg = "Nota interna guardada. Se avisó al cliente del cambio de estado."
                else:
                    msg = "Nota interna guardada."
                if changed:
                    msg += f" Estado: {new_status.name}."
                messages.success(request, msg)
                return redirect(request.get_full_path())

        elif action == "update_value":
            value = request.POST.get("assigned_value", "").strip()
            try:
                parsed = Decimal(value) if value else None
                if parsed is not None and (
                    not parsed.is_finite() or parsed < 0 or parsed >= Decimal("100000000")
                ):
                    raise InvalidOperation
                if parsed != ticket.assigned_value:
                    old = ticket.assigned_value
                    ticket.assigned_value = parsed
                    ticket.save(update_fields=["assigned_value"])
                    ticket.log_event("value", f"Valor: {_clp(old)} → {_clp(parsed)}", actor=actor)
                messages.success(request, "Valor actualizado.")
            except InvalidOperation:
                messages.error(request, "Valor inválido.")
            return redirect(request.get_full_path())

        elif action == "update_status":
            status = _get_status(request.POST.get("status_id"))
            if not status:
                messages.error(request, "Estado no encontrado.")
            elif apply_status(ticket, status, actor):
                if status.notify_client:
                    ticket.send_status_update_email(status.name)
                    messages.success(request, f"Estado cambiado a {status.name}. Se avisó al cliente.")
                else:
                    messages.success(request, f"Estado cambiado a {status.name}.")
            return redirect(request.get_full_path())

        elif action == "update_priority":
            priority_id = request.POST.get("priority_id", "")
            priority = TicketPriority.objects.filter(pk=priority_id).first() if priority_id.isdigit() else None
            if not priority:
                messages.error(request, "Prioridad no encontrada.")
            elif priority.pk != ticket.priority_id:
                old_name = ticket.priority.name if ticket.priority else "sin prioridad"
                ticket.priority = priority
                ticket.save(update_fields=["priority"])  # save() recalcula el vencimiento del SLA
                ticket.log_event("priority", f"Prioridad: {old_name} → {priority.name}", actor=actor)
                messages.success(request, f"Prioridad cambiada a {priority.name}. El SLA se recalculó.")
            return redirect(request.get_full_path())

        elif action == "toggle_billed":
            ticket.is_billed = not ticket.is_billed
            ticket.save(update_fields=["is_billed"])
            ticket.log_event(
                "billed", "Marcado como facturado" if ticket.is_billed else "Desmarcado como facturado",
                actor=actor,
            )
            messages.success(request, "Estado de facturación actualizado.")
            return redirect(request.get_full_path())

    # El textarea vive dentro de la caja del composer (que ya tiene borde y color por modo)
    comment_form.fields["message"].widget.attrs.update({
        "class": "w-full px-4 py-3 bg-transparent border-0 rounded-xl text-sm text-slate-800 "
                 "placeholder-slate-500 resize-y focus:ring-2 focus:ring-brand-500 outline-none",
        "rows": 4,
    })

    # Línea de tiempo: comentarios y cambios en orden cronológico
    timeline = sorted(
        [{"kind": "comment", "obj": c, "at": c.created_at} for c in ticket.comments.all()]
        + [{"kind": "event", "obj": e, "at": e.created_at} for e in ticket.events.all()],
        key=lambda item: item["at"],
    )
    canned = [
        {"id": c.pk, "title": c.title, "body": c.render_for(ticket)}
        for c in CannedResponse.objects.filter(is_active=True)
    ]
    resolved_status = (
        TicketStatus.objects.filter(slug="resolved").first()
        or TicketStatus.objects.filter(is_closed_state=True).order_by("order").first()
    )

    # Vista dividida: a la izquierda la misma lista (y página) desde la que se abrió el ticket
    list_tickets, list_filters = _filter_tickets(request, default_view="open")
    context = _list_context(request, list_filters, list_tickets)
    context.update({
        "ticket": ticket,
        "sla": ticket.sla_info(),
        "timeline": timeline,
        "comment_form": comment_form,
        "statuses": TicketStatus.objects.all(),
        "priorities": TicketPriority.objects.all(),
        "canned_responses": canned,
        "resolved_status": resolved_status,
    })
    return render(request, "tickets/ticket_detail.html", context)


# ─────────────────────────────────────────────────────────────
#  PUBLIC PORTAL (no login required)
# ─────────────────────────────────────────────────────────────

CATEGORY_META = {
    "software": {
        "icon": "💻", "color": "#6366F1", "bg": "#EEF2FF",
        "border": "#A5B4FC", "label": "Software",
        "desc": "Problemas con aplicaciones, sistemas operativos o software",
    },
    "hardware": {
        "icon": "🖥️", "color": "#D97706", "bg": "#FFFBEB",
        "border": "#FCD34D", "label": "Hardware",
        "desc": "Fallas en equipos, periféricos o componentes físicos",
    },
    "email": {
        "icon": "✉️", "color": "#059669", "bg": "#ECFDF5",
        "border": "#6EE7B7", "label": "Email / Correo",
        "desc": "Configuración, acceso o problemas con correo electrónico",
    },
}


def _portal_session_key(company_slug):
    return f"portal_user_{company_slug}"


def _get_portal_user(request, company):
    """Usuario del portal con sesión en esta empresa, o None."""
    data = request.session.get(_portal_session_key(company.slug))
    if not data:
        return None
    try:
        return CompanyUser.objects.get(pk=data.get("user_id"), company=company, is_active=True)
    except (CompanyUser.DoesNotExist, ValueError, TypeError):
        request.session.pop(_portal_session_key(company.slug), None)
        return None


def _visible_tickets_for(portal_user):
    """Jefatura ve todos los tickets de su empresa; el resto, solo los propios."""
    qs = portal_user.company.tickets.select_related("status", "priority", "company_user")
    if portal_user.is_manager:
        return qs
    return qs.filter(Q(company_user=portal_user) | Q(requester_email__iexact=portal_user.email))


def _portal_login_url(company, next_path):
    url = reverse("portal_login", kwargs={"company_slug": company.slug})
    return f"{url}?{urlencode({'next': next_path})}"


def portal_home(request, company_slug):
    company = get_object_or_404(Company, slug=company_slug, is_active=True)
    portal_user = _get_portal_user(request, company)
    search_form = TicketSearchForm()
    create_form = TicketPublicForm(company=company, portal_user=portal_user)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "search":
            search_form = TicketSearchForm(request.POST)
            if search_form.is_valid():
                token_val = search_form.cleaned_data["token"].strip().upper()
                try:
                    ticket = Ticket.objects.get(token=token_val, company=company)
                    return redirect("portal_ticket", company_slug=company_slug, token=ticket.token)
                except Ticket.DoesNotExist:
                    messages.error(request, "No se encontró un ticket con ese código.")

        elif action == "create":
            create_form = TicketPublicForm(
                company=company, portal_user=portal_user, data=request.POST, files=request.FILES
            )
            if create_form.is_valid():
                default_status = TicketStatus.objects.filter(is_closed_state=False).order_by("order").first()
                ticket = create_form.save(commit=False)
                ticket.company = company
                ticket.company_user = portal_user  # solo con sesión; sin sesión queda vacío
                ticket.status = default_status
                ticket.priority = create_form.suggested_priority()
                ticket.save()
                ticket.log_event(
                    "created",
                    f"Creado desde el portal · prioridad sugerida: "
                    f"{ticket.priority.name if ticket.priority else 'sin prioridad'}",
                    actor=ticket.requester_name, is_public=True,
                )

                for f in request.FILES.getlist("attachments"):
                    from .models import TicketAttachment
                    TicketAttachment.objects.create(ticket=ticket, file=f, original_name=f.name)

                ticket.send_confirmation_email()
                messages.success(request, format_html(
                    "¡Ticket creado! Tu código es <strong>{}</strong>. Recibirás un email de confirmación.",
                    ticket.token,
                ))
                return redirect("portal_ticket", company_slug=company_slug, token=ticket.token)

    # Historial: solo con sesión. Antes cualquiera que supiera la URL veía
    # todos los tickets de la empresa.
    filter_category = request.GET.get("cat", "")
    filter_status   = request.GET.get("st", "")
    if portal_user:
        history_qs = _visible_tickets_for(portal_user).order_by("-created_at")
        company_statuses = TicketStatus.objects.filter(tickets__in=history_qs).distinct()
        if filter_category:
            history_qs = history_qs.filter(category=filter_category)
        if filter_status:
            history_qs = history_qs.filter(status__slug=filter_status)
    else:
        history_qs = Ticket.objects.none()
        company_statuses = TicketStatus.objects.none()

    context = {
        "company": company,
        "portal_user": portal_user,
        "search_form": search_form,
        "create_form": create_form,
        "priorities_by_slug": {
            p.slug: {"name": p.name, "hours": p.sla_hours} for p in TicketPriority.objects.all()
        },
        "category_meta": CATEGORY_META,
        "history_tickets": history_qs,
        "company_statuses": company_statuses,
        "filter_category": filter_category,
        "filter_status": filter_status,
    }
    return render(request, "tickets/portal_home.html", context)


def portal_ticket(request, company_slug, token):
    company = get_object_or_404(Company, slug=company_slug, is_active=True)
    ticket = get_object_or_404(Ticket, token=token, company=company)
    comment_form = TicketCommentForm()

    if request.method == "POST":
        comment_form = TicketCommentForm(request.POST)
        if comment_form.is_valid():
            portal_user = _get_portal_user(request, company)
            comment = comment_form.save(commit=False)
            comment.ticket = ticket
            # Con sesión firma quien entró (ej: la jefatura respondiendo por alguien);
            # sin sesión, el enlace del ticket representa al solicitante.
            comment.author_name = portal_user.name if portal_user else ticket.requester_name
            comment.author_email = portal_user.email if portal_user else ticket.requester_email
            comment.is_staff = False
            comment.is_internal = False
            comment.save()
            ticket.send_client_reply_notification(comment)
            messages.success(request, "Tu mensaje fue enviado.")
            return redirect("portal_ticket", company_slug=company_slug, token=token)

    public_comments = ticket.comments.filter(is_internal=False).order_by("created_at")
    context = {
        "company": company,
        "ticket": ticket,
        "comment_form": comment_form,
        "public_comments": public_comments,
        "category_meta": CATEGORY_META,
    }
    return render(request, "tickets/portal_ticket.html", context)


# ─────────────────────────────────────────────────────────────
#  EXPORT: PDF & IMAGE
# ─────────────────────────────────────────────────────────────

@login_required
def ticket_pdf(request, token):
    ticket = get_object_or_404(Ticket, token=token)
    buf = generate_ticket_pdf(ticket)
    response = HttpResponse(buf, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.pdf"'
    return response


@login_required
def ticket_image(request, token):
    ticket = get_object_or_404(Ticket, token=token)
    buf = generate_ticket_image(ticket)
    response = HttpResponse(buf, content_type="image/png")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.png"'
    return response


def portal_ticket_pdf(request, company_slug, token):
    company = get_object_or_404(Company, slug=company_slug, is_active=True)
    ticket = get_object_or_404(Ticket, token=token, company=company)
    buf = generate_ticket_pdf(ticket)
    response = HttpResponse(buf, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.pdf"'
    return response


def portal_ticket_image(request, company_slug, token):
    company = get_object_or_404(Company, slug=company_slug, is_active=True)
    ticket = get_object_or_404(Ticket, token=token, company=company)
    buf = generate_ticket_image(ticket)
    response = HttpResponse(buf, content_type="image/png")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.png"'
    return response


# ─────────────────────────────────────────────────────────────
#  EXPORT EXCEL
# ─────────────────────────────────────────────────────────────

@login_required
def ticket_export_excel(request):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import (
        Font, PatternFill, Alignment, Border, Side, numbers
    )
    from openpyxl.utils import get_column_letter

    # ── Mismos filtros que la lista de tickets ──
    tickets, filters = _filter_tickets(request)
    company_id = filters["company"]
    date_from = filters["date_from"]
    date_to = filters["date_to"]

    # ── Construir Excel ──
    wb = Workbook()
    ws = wb.active
    ws.title = "Tickets"

    # Colores
    INDIGO      = "4F46E5"
    INDIGO_LIGHT= "EEF2FF"
    SLATE_100   = "F1F5F9"
    SLATE_200   = "E2E8F0"
    WHITE       = "FFFFFF"
    EMERALD     = "059669"
    SLATE_700   = "334155"

    header_font  = Font(name="Arial", bold=True, color=WHITE, size=10)
    header_fill  = PatternFill("solid", fgColor=INDIGO)
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin_border  = Border(
        left=Side(style="thin", color=SLATE_200),
        right=Side(style="thin", color=SLATE_200),
        top=Side(style="thin", color=SLATE_200),
        bottom=Side(style="thin", color=SLATE_200),
    )
    cell_align   = Alignment(vertical="center", wrap_text=True)
    alt_fill     = PatternFill("solid", fgColor=SLATE_100)

    # ── Título ──
    title_label = "Reporte de Tickets de Soporte"
    if date_from and date_to:
        title_label += f" — {date_from} al {date_to}"
    elif date_from:
        title_label += f" — desde {date_from}"
    elif date_to:
        title_label += f" — hasta {date_to}"

    ws.merge_cells("A1:L1")
    title_cell = ws["A1"]
    title_cell.value = title_label
    title_cell.font  = Font(name="Arial", bold=True, color=WHITE, size=13)
    title_cell.fill  = PatternFill("solid", fgColor=INDIGO)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:L2")
    ws["A2"].value = f"Generado el {timezone.now().strftime('%d/%m/%Y %H:%M')}  |  {tickets.count()} tickets"
    ws["A2"].font  = Font(name="Arial", color=SLATE_700, size=9, italic=True)
    ws["A2"].fill  = PatternFill("solid", fgColor=INDIGO_LIGHT)
    ws["A2"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[2].height = 18

    # ── Encabezados ──
    headers = [
        "Token", "Empresa", "Solicitante", "Email",
        "Categoría", "Estado", "Prioridad",
        "Asunto", "Valor (CLP)", "Facturado",
        "Fecha Creación", "Fecha Cierre"
    ]
    col_widths = [15, 20, 22, 28, 12, 16, 12, 35, 14, 11, 18, 18]

    for col_idx, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=3, column=col_idx, value=header)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = header_align
        cell.border    = thin_border
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[3].height = 22

    # ── Datos ──
    CATEGORY_LABELS = {"software": "💻 Software", "hardware": "🖥️ Hardware", "email": "✉️ Email"}

    for row_idx, ticket in enumerate(tickets, 4):
        is_alt = (row_idx % 2 == 0)
        row_fill = PatternFill("solid", fgColor=SLATE_100) if is_alt else None

        values = [
            ticket.token,
            ticket.company.name,
            ticket.requester_name,
            ticket.requester_email,
            CATEGORY_LABELS.get(ticket.category, ticket.category),
            ticket.status.name if ticket.status else "—",
            ticket.priority.name if ticket.priority else "—",
            ticket.subject,
            int(ticket.assigned_value) if ticket.assigned_value is not None else "",
            "Sí" if ticket.is_billed else "No",
            ticket.created_at.strftime("%d/%m/%Y %H:%M"),
            ticket.closed_at.strftime("%d/%m/%Y %H:%M") if ticket.closed_at else "—",
        ]

        for col_idx, value in enumerate(values, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font      = Font(name="Arial", size=9)
            cell.alignment = cell_align
            cell.border    = thin_border
            if row_fill:
                cell.fill = row_fill

            # Formato moneda para valor
            if col_idx == 9 and isinstance(value, int):
                cell.number_format = '#,##0'
                cell.font = Font(name="Arial", size=9, color=EMERALD, bold=True)

            # Color facturado
            if col_idx == 10:
                cell.font = Font(
                    name="Arial", size=9,
                    color=EMERALD if value == "Sí" else "D97706",
                    bold=True
                )

        ws.row_dimensions[row_idx].height = 18

    # ── Fila de totales ──
    last_data_row = 3 + tickets.count()
    total_row = last_data_row + 1

    ws.merge_cells(f"A{total_row}:H{total_row}")
    total_label = ws[f"A{total_row}"]
    total_label.value = f"TOTAL — {tickets.count()} tickets"
    total_label.font  = Font(name="Arial", bold=True, size=10, color=WHITE)
    total_label.fill  = PatternFill("solid", fgColor=INDIGO)
    total_label.alignment = Alignment(horizontal="right", vertical="center")

    total_value = ws.cell(row=total_row, column=9)
    total_value.value  = f"=SUM(I4:I{last_data_row})"
    total_value.font   = Font(name="Arial", bold=True, size=10, color=WHITE)
    total_value.fill   = PatternFill("solid", fgColor=INDIGO)
    total_value.number_format = '#,##0'
    total_value.alignment = Alignment(horizontal="right", vertical="center")

    for col_idx in range(10, 13):
        cell = ws.cell(row=total_row, column=col_idx)
        cell.fill = PatternFill("solid", fgColor=INDIGO)

    ws.row_dimensions[total_row].height = 22

    # ── Freeze panes y filtros ──
    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:L{last_data_row}"

    # ── Respuesta HTTP ──
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    if date_from or date_to:
        rango = f"{date_from or 'inicio'}_{date_to or 'hoy'}"
        filename = f"tickets_{rango}.xlsx"
    else:
        filename = "tickets_todos.xlsx"
    response = HttpResponse(
        buf,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ─────────────────────────────────────────────────────────────
#  EXPORT: BILLING PDF
# ─────────────────────────────────────────────────────────────

@login_required
def ticket_export_billing_pdf(request):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    import io

    # ── Mismos filtros que la lista de tickets ──
    tickets, filters = _filter_tickets(request)
    company_id = filters["company"]
    date_from = filters["date_from"]
    date_to = filters["date_to"]

    # Nombre de empresa para el encabezado del PDF
    # order_by() vacío: si no, el orden por fecha entra al DISTINCT y cuenta un nombre por ticket
    companies = list(tickets.order_by().values_list("company__name", flat=True).distinct())
    if len(companies) == 1:
        company_name = companies[0]
        filename_slug = slugify(company_name).replace("-", "_") or "cobro"
    elif company_id.isdigit():
        try:
            company_name = Company.objects.get(pk=company_id).name
            filename_slug = slugify(company_name).replace("-", "_") or "cobro"
        except Company.DoesNotExist:
            company_name = "Varias empresas"
            filename_slug = "cobro"
    else:
        company_name = "Todas las empresas"
        filename_slug = "cobro"

    # ── Construir PDF ──
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=2*cm, leftMargin=2*cm,
        topMargin=2*cm, bottomMargin=2*cm,
    )

    styles = getSampleStyleSheet()
    brand   = colors.HexColor("#4F46E5")
    dark    = colors.HexColor("#111827")
    muted   = colors.HexColor("#6B7280")
    light   = colors.HexColor("#F9FAFB")
    border  = colors.HexColor("#E5E7EB")

    s_title  = ParagraphStyle("t",  fontSize=22, textColor=brand,  fontName="Helvetica-Bold", spaceAfter=10)
    s_sub    = ParagraphStyle("s",  fontSize=11, textColor=dark,   fontName="Helvetica-Bold", spaceAfter=4)
    s_meta   = ParagraphStyle("m",  fontSize=9,  textColor=muted,  fontName="Helvetica")
    s_center = ParagraphStyle("c",  fontSize=9,  fontName="Helvetica", alignment=TA_CENTER)
    s_right  = ParagraphStyle("r",  fontSize=9,  fontName="Helvetica", alignment=TA_RIGHT)

    now = timezone.localtime(timezone.now())
    meses = ["enero","febrero","marzo","abril","mayo","junio",
             "julio","agosto","septiembre","octubre","noviembre","diciembre"]
    fecha_str = f"{now.day} de {meses[now.month-1]} de {now.year}"

    story = []
    story.append(Paragraph("Perseus Technology", s_title))
    story.append(Spacer(1, 0.15*cm))
    story.append(Paragraph("Detalle de Cobro — Soporte TI", s_sub))
    story.append(Spacer(1, 0.2*cm))
    story.append(Paragraph(f"Empresa: <b>{company_name}</b>", s_meta))
    story.append(Paragraph(f"Fecha de emisión: {fecha_str}", s_meta))
    if date_from or date_to:
        rango = f"{date_from or '—'} al {date_to or '—'}"
        story.append(Paragraph(f"Período: {rango}", s_meta))
    story.append(Spacer(1, 0.4*cm))
    story.append(HRFlowable(width="100%", thickness=1.5, color=brand))
    story.append(Spacer(1, 0.4*cm))

    col_widths = [3.0*cm, 6.0*cm, 2.8*cm, 2.4*cm, 2.8*cm]
    header = [
        Paragraph("<b>Token</b>",     s_center),
        Paragraph("<b>Asunto</b>",    s_center),
        Paragraph("<b>Categoría</b>", s_center),
        Paragraph("<b>Estado</b>",    s_center),
        Paragraph("<b>Valor (CLP)</b>", s_center),
    ]
    data = [header]
    total = 0
    cat_labels = {"software": "Software", "hardware": "Hardware", "email": "Email"}

    for t in tickets:
        valor = t.assigned_value
        if valor is not None:
            total += valor
            valor_str = f"$ {int(valor):,}".replace(",", ".")
        else:
            valor_str = "—"
        data.append([
            Paragraph(f'<font color="#4F46E5"><b>{t.token}</b></font>', s_center),
            Paragraph(t.subject, styles["Normal"]),
            Paragraph(cat_labels.get(t.category, t.category), s_center),
            Paragraph(t.status.name if t.status else "—", s_center),
            Paragraph(f"<b>{valor_str}</b>", s_right),
        ])

    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, 0), brand),
        ("TEXTCOLOR",     (0, 0), (-1, 0), colors.white),
        ("FONTNAME",      (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE",      (0, 0), (-1, 0), 9),
        ("ROWBACKGROUNDS",(0, 1), (-1, -1), [colors.white, light]),
        ("GRID",          (0, 0), (-1, -1), 0.5, border),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING",    (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING",   (0, 0), (-1, -1), 8),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
        ("FONTSIZE",      (0, 1), (-1, -1), 8),
    ]))
    story.append(table)
    story.append(Spacer(1, 0.6*cm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=border))
    story.append(Spacer(1, 0.3*cm))

    total_fmt = f"$ {int(total):,}".replace(",", ".")
    story.append(Paragraph(f"Total de tickets: {tickets.count()}", s_meta))
    story.append(Spacer(1, 0.2*cm))
    story.append(Paragraph("TOTAL A COBRAR", ParagraphStyle("tl", fontSize=12, textColor=dark,
                                                             fontName="Helvetica-Bold", alignment=TA_RIGHT)))
    story.append(Paragraph(total_fmt, ParagraphStyle("tv", fontSize=14, textColor=brand,
                                                      fontName="Helvetica-Bold", alignment=TA_RIGHT)))
    story.append(Spacer(1, 0.6*cm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=border))
    story.append(Spacer(1, 0.3*cm))
    story.append(Paragraph(
        "Este documento es un detalle interno de servicios prestados. "
        "Perseus Technology — soporte@perseustechnology.dev", s_meta
    ))

    doc.build(story)
    buffer.seek(0)

    fecha_file = now.strftime("%Y%m%d")
    filename = f"cobro_{filename_slug}_{fecha_file}.pdf"
    response = HttpResponse(buffer.read(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ─────────────────────────────────────────────────────────────
#  INVENTARIO
# ─────────────────────────────────────────────────────────────

@login_required
def inventory_list(request):
    from .models import Equipment
    equipments = Equipment.objects.select_related("company", "assigned_to").order_by("company", "device_type", "brand")

    company_id  = request.GET.get("company", "")
    status      = request.GET.get("status", "")
    device_type = request.GET.get("device_type", "")
    q           = request.GET.get("q", "").strip()

    if company_id:
        equipments = equipments.filter(company_id=company_id)
    if status:
        equipments = equipments.filter(status=status)
    if device_type:
        equipments = equipments.filter(device_type=device_type)
    if q:
        equipments = equipments.filter(
            Q(brand__icontains=q) | Q(model__icontains=q) |
            Q(serial_number__icontains=q) | Q(assigned_to__name__icontains=q)
        )

    from .models import Equipment as Eq
    context = {
        "equipments": equipments,
        "companies": Company.objects.filter(is_active=True),
        "status_choices": Eq.STATUS_CHOICES,
        "device_type_choices": Eq.DEVICE_TYPES,
        "filters": {"company": company_id, "status": status, "device_type": device_type, "q": q},
        "total": equipments.count(),
        "active_count": equipments.filter(status="active").count(),
        "maintenance_count": equipments.filter(status="maintenance").count(),
    }
    return render(request, "tickets/inventory_list.html", context)


@login_required
def inventory_detail(request, pk):
    from .models import Equipment
    equipment = get_object_or_404(Equipment, pk=pk)
    # Tickets relacionados al usuario asignado en la misma empresa
    related_tickets = []
    if equipment.assigned_to:
        related_tickets = Ticket.objects.filter(
            company=equipment.company,
            company_user=equipment.assigned_to
        ).order_by("-created_at")[:5]

    context = {"equipment": equipment, "related_tickets": related_tickets}
    return render(request, "tickets/inventory_detail.html", context)


@login_required
def inventory_add(request):
    """Create a new equipment."""
    from .forms import EquipmentForm
    from .models import Equipment, CompanyUser

    form = EquipmentForm(request.POST or None, request.FILES or None)

    # AJAX: filter assigned_to by company
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        company_id = request.GET.get("company_id")
        users = CompanyUser.objects.filter(company_id=company_id, is_active=True).values("id", "name")
        from django.http import JsonResponse
        return JsonResponse({"users": list(users)})

    if request.method == "POST" and form.is_valid():
        equipment = form.save()
        messages.success(request, f"Equipo {equipment.brand} {equipment.model} registrado correctamente.")
        return redirect("inventory_detail", pk=equipment.pk)

    context = {"form": form, "title": "Agregar equipo", "is_edit": False}
    return render(request, "tickets/inventory_form.html", context)


@login_required
def inventory_edit(request, pk):
    """Edit existing equipment."""
    from .forms import EquipmentForm
    from .models import Equipment, CompanyUser

    equipment = get_object_or_404(Equipment, pk=pk)

    # AJAX: filter assigned_to by company
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        company_id = request.GET.get("company_id")
        users = CompanyUser.objects.filter(company_id=company_id, is_active=True).values("id", "name")
        from django.http import JsonResponse
        return JsonResponse({"users": list(users)})

    form = EquipmentForm(request.POST or None, request.FILES or None, instance=equipment)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Equipo actualizado correctamente.")
        return redirect("inventory_detail", pk=equipment.pk)

    context = {"form": form, "equipment": equipment, "title": "Editar equipo", "is_edit": True}
    return render(request, "tickets/inventory_form.html", context)


@login_required
def inventory_delete(request, pk):
    """Delete equipment via POST."""
    from .models import Equipment
    equipment = get_object_or_404(Equipment, pk=pk)
    if request.method == "POST":
        name = f"{equipment.brand} {equipment.model}"
        equipment.delete()
        messages.success(request, f"Equipo {name} eliminado.")
        return redirect("inventory_list")
    return redirect("inventory_detail", pk=pk)


# ─────────────────────────────────────────────────────────────
#  PORTAL LOGIN / INVENTARIO
# ─────────────────────────────────────────────────────────────

def portal_login(request, company_slug):
    """
    Login del portal para cualquier usuario activo de la empresa con contraseña.
    Usuario: ve sus tickets. Jefatura: ve todos los de la empresa y el inventario.
    """
    company = get_object_or_404(Company, slug=company_slug, is_active=True)
    next_url = _safe_next(request, request.POST.get("next") or request.GET.get("next", ""))
    default_url = reverse("portal_home", kwargs={"company_slug": company.slug}) + "?tab=history"

    if _get_portal_user(request, company):
        return redirect(next_url or default_url)

    error = None
    if request.method == "POST":
        email    = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")
        lock_key = _lockout_key("portal", f"{company.pk}:{email}")

        if _is_locked(lock_key):
            error = LOCKOUT_MESSAGE
        else:
            user = CompanyUser.objects.filter(
                company=company, email__iexact=email, is_active=True
            ).first()
            if user and user.password and user.check_portal_password(password):
                _clear_failures(lock_key)
                request.session.cycle_key()  # nueva sesión al entrar (evita fijación de sesión)
                request.session[_portal_session_key(company.slug)] = {
                    "user_id": user.pk,
                    "user_name": user.name,
                    "user_email": user.email,
                }
                return redirect(next_url or default_url)

            if not user:
                # Mismo costo que verificar una contraseña real, para no delatar
                # por tiempo de respuesta qué emails existen.
                make_password(password)
            _register_failure(lock_key)
            # Mismo mensaje exista o no el email: no revela quién tiene cuenta.
            error = "Email o contraseña incorrectos."

    context = {"company": company, "error": error, "next": next_url}
    return render(request, "tickets/portal_login.html", context)


def portal_logout(request, company_slug):
    request.session.pop(_portal_session_key(company_slug), None)
    return redirect("portal_home", company_slug=company_slug)


def portal_inventory(request, company_slug):
    company = get_object_or_404(Company, slug=company_slug, is_active=True)

    portal_user = _get_portal_user(request, company)
    if not portal_user:
        return redirect(_portal_login_url(company, reverse("portal_inventory", kwargs={"company_slug": company.slug})))
    if not portal_user.is_manager:
        messages.error(request, "El inventario está disponible solo para jefatura.")
        return redirect("portal_home", company_slug=company.slug)

    from .models import Equipment

    # All company equipment
    equipments = Equipment.objects.filter(company=company).select_related("assigned_to").order_by("device_type", "brand")

    context = {
        "company": company,
        "portal_user": portal_user,
        "equipments": equipments,
        "my_equipment": equipments.filter(assigned_to=portal_user),
    }
    return render(request, "tickets/portal_inventory.html", context)
