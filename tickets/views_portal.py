"""
Portal del cliente: crear y seguir tickets, ver los de la empresa (jefatura),
inventario, cobros y el acceso (contraseña, enlace por email, invitación).
"""
from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from . import portal_auth
from .exports import build_billing_pdf, generate_ticket_image, generate_ticket_pdf
from .forms import TicketCommentForm, TicketPublicForm, TicketSearchForm
from .models import (
    CLOSED_SLUG, OPEN_SLUG, RESOLVED_SLUG, WAITING_SLUG,
    AppSettings, Cobro, Company, CompanyUser, Equipment, Ticket, TicketAttachment, TicketEvent,
    TicketPriority, TicketStatus, format_duration,
)
from .services import apply_status, on_client_reply, record_csat, status_by_slug
from .views import (
    LOCKOUT_MESSAGE, _clear_failures, _is_locked, _lockout_key, _register_failure, _safe_next,
)


# ─────────────────────────────────────────────────────────────
#  SESIÓN Y PERMISOS
# ─────────────────────────────────────────────────────────────

def _get_portal_user(request, company):
    """Usuario del portal con sesión en esta empresa, o None."""
    data = request.session.get(portal_auth.session_key(company.slug))
    if not data:
        return None
    try:
        return CompanyUser.objects.get(pk=data.get("user_id"), company=company, is_active=True)
    except (CompanyUser.DoesNotExist, ValueError, TypeError):
        request.session.pop(portal_auth.session_key(company.slug), None)
        return None


def _own_tickets(portal_user):
    """Los tickets de la persona (los que creó con sesión o con su email)."""
    return portal_user.company.tickets.filter(
        Q(company_user=portal_user) | Q(requester_email__iexact=portal_user.email)
    )


def _login_url(company, next_path):
    return reverse("portal_login", args=[company.slug]) + "?" + urlencode({"next": next_path})


def _company(company_slug):
    return get_object_or_404(Company, slug=company_slug, is_active=True)


def _require_manager(request, company, next_name):
    """Devuelve (usuario, None) o (None, redirect) si no tiene sesión o no es jefatura."""
    portal_user = _get_portal_user(request, company)
    if not portal_user:
        return None, redirect(_login_url(company, reverse(next_name, args=[company.slug])))
    if not portal_user.is_manager:
        messages.error(request, "Esta sección está disponible solo para jefatura.")
        return None, redirect("portal_home", company_slug=company.slug)
    return portal_user, None


# ─────────────────────────────────────────────────────────────
#  PROGRESO DEL TICKET EN PALABRAS DEL CLIENTE
# ─────────────────────────────────────────────────────────────

CLIENT_STEPS = ["Recibido", "En revisión", "Esperando tu respuesta", "Resuelto"]
STEP_CHIPS = {
    "received": ("Recibido", "bg-blue-50 text-blue-700", "bg-blue-500"),
    "review": ("En revisión", "bg-amber-50 text-amber-800", "bg-amber-500"),
    "waiting": ("Esperando tu respuesta", "bg-violet-50 text-violet-700", "bg-violet-500"),
    "resolved": ("Resuelto", "bg-emerald-50 text-emerald-800", "bg-emerald-500"),
    "closed": ("Cerrado", "bg-slate-100 text-slate-700", "bg-slate-400"),
}


def client_progress(ticket, csat_enabled=True):
    """Paso actual, etiqueta y nota para mostrar al cliente (sin la jerga interna)."""
    status = ticket.status
    slug = status.slug if status else ""
    if status and status.is_closed_state:
        key, step = ("closed" if slug == CLOSED_SLUG else "resolved"), 3
    elif slug == WAITING_SLUG:
        key, step = "waiting", 2
    elif slug == OPEN_SLUG and not ticket.first_response_at:
        key, step = "received", 0
    else:
        key, step = "review", 1
    label, chip, dot = STEP_CHIPS[key]

    asks_csat = csat_enabled and slug == RESOLVED_SLUG and not ticket.csat_rating
    if key == "waiting":
        note = "Soporte espera tu respuesta para continuar."
    elif key == "received":
        note = (f"Te respondemos antes del {timezone.localtime(ticket.sla_due_at):%d/%m a las %H:%M}."
                if ticket.sla_due_at else "Soporte lo revisará pronto.")
    elif key == "review":
        note = "Soporte está trabajando en esto."
    elif ticket.closed_at:
        note = f"{label} el {timezone.localtime(ticket.closed_at):%d/%m/%Y}."
    else:
        note = f"{label}."
    return {
        "key": key, "label": label, "chip": chip, "dot": dot, "note": note,
        "waiting": key == "waiting", "asks_csat": asks_csat,
        "steps": [
            {"label": text, "done": i <= step, "current": i == step}
            for i, text in enumerate(CLIENT_STEPS)
        ],
    }


def _with_progress(tickets):
    csat = AppSettings.load().csat_enabled
    tickets = list(tickets)
    for t in tickets:
        t.progress = client_progress(t, csat)
    return tickets


# ─────────────────────────────────────────────────────────────
#  ADJUNTOS
# ─────────────────────────────────────────────────────────────

MAX_ATTACHMENT_MB = 10
MAX_ATTACHMENTS = 5
ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".txt", ".doc", ".docx",
                      ".xls", ".xlsx", ".zip", ".heic", ".webp"}


def _attachment_error(files):
    if len(files) > MAX_ATTACHMENTS:
        return f"Puedes adjuntar hasta {MAX_ATTACHMENTS} archivos."
    for f in files:
        ext = "." + f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
        if ext not in ALLOWED_EXTENSIONS:
            return f"«{f.name}» no es un tipo de archivo permitido."
        if f.size > MAX_ATTACHMENT_MB * 1024 * 1024:
            return f"«{f.name}» pesa más de {MAX_ATTACHMENT_MB} MB."
    return None


def _save_attachments(ticket, files):
    for f in files:
        TicketAttachment.objects.create(ticket=ticket, file=f, original_name=f.name[:255])


# ─────────────────────────────────────────────────────────────
#  INICIO: NUEVO TICKET Y MIS TICKETS
# ─────────────────────────────────────────────────────────────

CATEGORY_CARDS = [
    {"value": "software", "label": "Software", "desc": "Programas, sistema, accesos", "icon": "code"},
    {"value": "hardware", "label": "Hardware", "desc": "Equipos, impresoras, red", "icon": "monitor"},
    {"value": "email", "label": "Correo", "desc": "Cuentas, envío, firma", "icon": "mail"},
]
HOME_TICKETS = 8


def portal_home(request, company_slug):
    company = _company(company_slug)
    portal_user = _get_portal_user(request, company)
    search_form = TicketSearchForm()
    equipo = request.GET.get("equipo", "")
    create_form = TicketPublicForm(
        company=company, portal_user=portal_user,
        initial={"equipment": equipo} if equipo.isdigit() else None,
    )

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "search":
            search_form = TicketSearchForm(request.POST)
            if search_form.is_valid():
                token = search_form.cleaned_data["token"].strip().upper()
                if Ticket.objects.filter(token=token, company=company).exists():
                    return redirect("portal_ticket", company_slug=company.slug, token=token)
                messages.error(request, "No se encontró un ticket con ese código.")

        elif action == "create":
            create_form = TicketPublicForm(
                company=company, portal_user=portal_user, data=request.POST, files=request.FILES,
            )
            files = request.FILES.getlist("attachments")
            file_error = _attachment_error(files)
            if file_error:
                create_form.add_error(None, file_error)
            if create_form.is_valid():
                ticket = create_form.save(commit=False)
                ticket.company = company
                ticket.company_user = portal_user  # solo con sesión; sin sesión queda vacío
                ticket.status = TicketStatus.objects.filter(is_closed_state=False).order_by("order").first()
                ticket.priority = create_form.suggested_priority()
                ticket.save()
                ticket.log_event(
                    "created",
                    "Creado desde el portal · prioridad sugerida: "
                    f"{ticket.priority.name if ticket.priority else 'sin prioridad'}",
                    actor=ticket.requester_name, is_public=True,
                )
                _save_attachments(ticket, files)
                ticket.send_confirmation_email()
                messages.success(request, format_html(
                    "¡Ticket creado! Tu código es <strong>{}</strong>. Te enviamos un email de confirmación.",
                    ticket.token,
                ))
                return redirect("portal_ticket", company_slug=company.slug, token=ticket.token)

    my_tickets, total = [], 0
    if portal_user:
        qs = _own_tickets(portal_user).select_related("status", "priority").annotate(
            is_done=Case(When(status__is_closed_state=True, then=Value(1)), default=Value(0),
                         output_field=IntegerField()),
        ).order_by("is_done", "-created_at")
        total = qs.count()
        show_all = request.GET.get("todos") == "1"
        my_tickets = _with_progress(qs if show_all else qs[:HOME_TICKETS])

    return render(request, "tickets/portal_home.html", {
        "company": company,
        "portal_user": portal_user,
        "portal_section": "home",
        "search_form": search_form,
        "create_form": create_form,
        "category_cards": CATEGORY_CARDS,
        "priorities_by_slug": {
            p.slug: {"name": p.name, "hours": p.sla_hours} for p in TicketPriority.objects.all()
        },
        "my_tickets": my_tickets,
        "my_total": total,
        "more_tickets": total > len(my_tickets),
    })


# ─────────────────────────────────────────────────────────────
#  TICKET
# ─────────────────────────────────────────────────────────────

def portal_ticket(request, company_slug, token):
    company = _company(company_slug)
    ticket = get_object_or_404(
        Ticket.objects.select_related("company", "status", "priority", "equipment"), token=token, company=company,
    )
    portal_user = _get_portal_user(request, company)
    # Con sesión firma quien entró (ej: la jefatura respondiendo por alguien);
    # sin sesión, el enlace del ticket representa al solicitante.
    actor = portal_user.name if portal_user else ticket.requester_name
    comment_form = TicketCommentForm()

    if request.method == "POST":
        action = request.POST.get("action", "comment")
        back = _safe_next(request, request.POST.get("next", "")) or reverse(
            "portal_ticket", args=[company.slug, ticket.token])

        if action == "csat":
            answer = request.POST.get("answer", "")
            if record_csat(ticket, answer, actor, request.POST.get("comment", "")):
                if answer == "yes":
                    messages.success(request, "¡Gracias por confirmar! Cerramos el ticket.")
                else:
                    messages.success(request, "Gracias por avisar. Reabrimos el ticket y soporte ya recibió tu mensaje.")
            else:
                messages.error(request, "Este ticket ya no está esperando esa respuesta.")
            return redirect(back)

        if action == "close":
            closed = status_by_slug(CLOSED_SLUG) or TicketStatus.objects.filter(is_closed_state=True).order_by("-order").first()
            if ticket.status and ticket.status.is_closed_state:
                messages.error(request, "Este ticket ya estaba cerrado.")
            elif closed and apply_status(ticket, closed, actor, message="Cerrado por el cliente: ya no lo necesita"):
                messages.success(request, "Cerramos el ticket. Si vuelve a pasar, crea uno nuevo.")
            return redirect(back)

        comment_form = TicketCommentForm(request.POST)
        files = request.FILES.getlist("attachments")
        file_error = _attachment_error(files)
        if file_error:
            comment_form.add_error(None, file_error)
        if comment_form.is_valid():
            comment = comment_form.save(commit=False)
            comment.ticket = ticket
            comment.author_name = actor
            comment.author_email = portal_user.email if portal_user else ticket.requester_email
            comment.is_staff = False
            comment.is_internal = False
            comment.save()
            _save_attachments(ticket, files)
            on_client_reply(ticket, actor)
            ticket.send_client_reply_notification(comment)
            messages.success(request, "Tu mensaje fue enviado. Soporte recibió un aviso.")
            return redirect("portal_ticket", company_slug=company.slug, token=ticket.token)

    csat_enabled = AppSettings.load().csat_enabled
    timeline = sorted(
        [{"kind": "comment", "obj": c, "at": c.created_at}
         for c in ticket.comments.filter(is_internal=False)]
        + [{"kind": "event", "obj": e, "at": e.created_at}
           for e in TicketEvent.objects.filter(ticket=ticket, is_public=True)],
        key=lambda item: item["at"],
    )
    return render(request, "tickets/portal_ticket.html", {
        "company": company,
        "portal_user": portal_user,
        "portal_section": "home",
        "ticket": ticket,
        "progress": client_progress(ticket, csat_enabled),
        "timeline": timeline,
        "comment_form": comment_form,
        "attachments": ticket.attachments.all(),
        "asks_csat": csat_enabled and ticket.asks_csat(),
        "csat_hint": request.GET.get("solucionado", ""),
        "can_close": not (ticket.status and ticket.status.is_closed_state),
    })


def portal_ticket_pdf(request, company_slug, token):
    company = _company(company_slug)
    ticket = get_object_or_404(Ticket, token=token, company=company)
    response = HttpResponse(generate_ticket_pdf(ticket), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.pdf"'
    return response


def portal_ticket_image(request, company_slug, token):
    company = _company(company_slug)
    ticket = get_object_or_404(Ticket, token=token, company=company)
    response = HttpResponse(generate_ticket_image(ticket), content_type="image/png")
    response["Content-Disposition"] = f'attachment; filename="ticket-{ticket.token}.png"'
    return response


# ─────────────────────────────────────────────────────────────
#  JEFATURA: TODA LA EMPRESA, COBROS E INVENTARIO
# ─────────────────────────────────────────────────────────────

COMPANY_TABS = [("abiertos", "Abiertos"), ("resueltos", "Resueltos"), ("todos", "Todos")]
MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def portal_company(request, company_slug):
    company = _company(company_slug)
    portal_user, response = _require_manager(request, company, "portal_company")
    if response:
        return response

    tab = request.GET.get("ver", "abiertos")
    if tab not in dict(COMPANY_TABS):
        tab = "abiertos"
    tickets = company.tickets.select_related("status", "company_user")
    rows = tickets
    if tab == "abiertos":
        rows = tickets.exclude(status__is_closed_state=True)
    elif tab == "resueltos":
        rows = tickets.filter(status__is_closed_state=True)

    now = timezone.now()
    today = timezone.localdate()
    month_start = timezone.make_aware(datetime(today.year, today.month, 1))
    answered = tickets.filter(first_response_at__isnull=False, created_at__gte=now - timedelta(days=90)) \
                      .values_list("created_at", "first_response_at")
    waits = [first - created for created, first in answered]
    avg_first = format_duration(sum(waits, timedelta()) / len(waits)) if waits else None

    return render(request, "tickets/portal_company.html", {
        "company": company,
        "portal_user": portal_user,
        "portal_section": "company",
        "tab": tab,
        "tabs": COMPANY_TABS,
        "rows": _with_progress(rows.order_by("-updated_at")[:100]),
        "open_count": tickets.exclude(status__is_closed_state=True).count(),
        "resolved_month": tickets.filter(closed_at__gte=month_start).count(),
        "month_name": MONTHS[today.month - 1],
        "avg_first": avg_first,
        "cobros": company.cobros.exclude(status=Cobro.STATUS_VOID)[:6],
    })


def portal_cobro_pdf(request, company_slug, pk):
    company = _company(company_slug)
    portal_user, response = _require_manager(request, company, "portal_company")
    if response:
        return response
    cobro = get_object_or_404(Cobro, pk=pk, company=company)
    if cobro.status == Cobro.STATUS_VOID:
        raise Http404
    rows = [
        {"token": i.token, "subject": i.subject, "category": i.category,
         "status": timezone.localtime(i.closed_at).strftime("%d/%m/%Y") if i.closed_at else "—",
         "value": i.value}
        for i in cobro.items.all()
    ]
    buffer = build_billing_pdf(company.name, rows, timezone.localtime(cobro.issued_at),
                               number=cobro.number, period=cobro.period_label, fourth_header="Cerrado")
    response = HttpResponse(buffer.read(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{cobro.number}.pdf"'
    return response


INVENTORY_FILTERS = [
    ("laptop", "Notebooks"), ("desktop", "Desktops"), ("monitor", "Monitores"),
    ("printer", "Impresoras"), ("switch", "Red"), ("server", "Servidores"), ("other", "Otros"),
]


def portal_inventory(request, company_slug):
    company = _company(company_slug)
    portal_user, response = _require_manager(request, company, "portal_inventory")
    if response:
        return response

    equipment = Equipment.objects.filter(company=company).select_related("assigned_to") \
        .order_by("status", "device_type", "brand")
    present = set(equipment.values_list("device_type", flat=True))
    kind = request.GET.get("tipo", "")
    if kind not in present:
        kind = ""
    shown = equipment.filter(device_type=kind) if kind else equipment
    return render(request, "tickets/portal_inventory.html", {
        "company": company,
        "portal_user": portal_user,
        "portal_section": "inventory",
        "equipments": shown,
        "filters": [(k, label) for k, label in INVENTORY_FILTERS if k in present],
        "kind": kind,
        "total": equipment.count(),
    })


# ─────────────────────────────────────────────────────────────
#  ACCESO: CONTRASEÑA, ENLACE POR EMAIL, INVITACIÓN
# ─────────────────────────────────────────────────────────────

LINK_SENT_MESSAGE = (
    "Si ese email tiene acceso al portal, te llegará un enlace en unos minutos. "
    "Revisa también la carpeta de spam."
)


def portal_login(request, company_slug):
    """
    Entrada al portal para cualquier usuario activo de la empresa.
    Usuario: ve sus tickets. Jefatura: además ve los de la empresa y el inventario.
    """
    company = _company(company_slug)
    next_url = _safe_next(request, request.POST.get("next") or request.GET.get("next", ""))
    default_url = reverse("portal_home", args=[company.slug])
    if _get_portal_user(request, company):
        return redirect(next_url or default_url)

    mode = request.POST.get("mode") or request.GET.get("modo", "password")
    mode = "link" if mode in ("link", "enlace") else "password"
    error, link_sent = None, False
    email = request.POST.get("email", "").strip().lower()

    if request.method == "POST" and mode == "link":
        user = CompanyUser.objects.filter(company=company, email__iexact=email, is_active=True).first()
        if email and portal_auth.can_request_email(company, email) and user:
            portal_auth.send_login_link(user)
        link_sent = True  # mismo resultado exista o no: no revela quién tiene cuenta

    elif request.method == "POST":
        password = request.POST.get("password", "")
        lock_key = _lockout_key("portal", f"{company.pk}:{email}")
        if _is_locked(lock_key):
            error = LOCKOUT_MESSAGE
        else:
            user = CompanyUser.objects.filter(company=company, email__iexact=email, is_active=True).first()
            if user and user.password and user.check_portal_password(password):
                _clear_failures(lock_key)
                portal_auth.log_in(request, user)
                return redirect(next_url or default_url)
            if not user:
                # Mismo costo que verificar una contraseña real, para no delatar
                # por tiempo de respuesta qué emails existen.
                make_password(password)
            _register_failure(lock_key)
            # Mismo mensaje exista o no el email: no revela quién tiene cuenta.
            error = "Email o contraseña incorrectos."

    return render(request, "tickets/portal_login.html", {
        "company": company, "error": error, "next": next_url, "mode": mode,
        "email": email, "link_sent": link_sent, "link_sent_message": LINK_SENT_MESSAGE,
    })


def portal_logout(request, company_slug):
    request.session.pop(portal_auth.session_key(company_slug), None)
    return redirect("portal_home", company_slug=company_slug)


def portal_magic_login(request, company_slug, token):
    """
    Enlace para entrar sin contraseña. Al abrirlo se pide un clic: los antivirus
    de correo abren los enlaces solos y, si entrara con solo abrirlo, gastarían
    el enlace antes que la persona.
    """
    company = _company(company_slug)
    user = portal_auth.read_token(token, portal_auth.LOGIN_SALT, portal_auth.LOGIN_LINK_MAX_AGE, company)
    if user and request.method == "POST":
        portal_auth.log_in(request, user)
        messages.success(request, f"Hola, {user.name.split(' ')[0]}. Entraste al portal.")
        return redirect("portal_home", company_slug=company.slug)
    return render(request, "tickets/portal_access.html", {
        "company": company, "mode": "magic", "link_user": user,
    })


def portal_password_reset(request, company_slug):
    """¿Olvidaste tu contraseña? Envía un enlace para crear una nueva."""
    company = _company(company_slug)
    sent = False
    email = request.POST.get("email", "").strip().lower()
    if request.method == "POST":
        user = CompanyUser.objects.filter(company=company, email__iexact=email, is_active=True).first()
        if email and portal_auth.can_request_email(company, email) and user:
            portal_auth.send_password_link(user, invitation=not user.password)
        sent = True
    return render(request, "tickets/portal_access.html", {
        "company": company, "mode": "reset", "sent": sent, "email": email,
        "link_sent_message": LINK_SENT_MESSAGE,
    })


def portal_set_password(request, company_slug, token):
    """Crear o cambiar la contraseña desde la invitación o la recuperación."""
    company = _company(company_slug)
    user = portal_auth.read_token(token, portal_auth.PASSWORD_SALT, portal_auth.PASSWORD_LINK_MAX_AGE, company)
    errors = []
    if user and request.method == "POST":
        password = request.POST.get("password1", "")
        if password != request.POST.get("password2", ""):
            errors.append("Las contraseñas no coinciden.")
        else:
            try:
                validate_password(password, user=user)
            except ValidationError as e:
                errors.extend(e.messages)
        if not errors:
            user.set_portal_password(password)
            user.save(update_fields=["password"])
            portal_auth.log_in(request, user)
            messages.success(request, "Listo, tu contraseña quedó guardada. Ya estás dentro del portal.")
            return redirect("portal_home", company_slug=company.slug)
    return render(request, "tickets/portal_access.html", {
        "company": company, "mode": "set_password", "link_user": user, "errors": errors,
    })


# ─────────────────────────────────────────────────────────────
#  PANEL: INVITAR O REENVIAR ACCESO
# ─────────────────────────────────────────────────────────────

@login_required
@require_POST
def company_user_access(request, pk):
    """Desde Empresas: invita (sin contraseña) o envía enlace para restablecerla."""
    user = get_object_or_404(CompanyUser.objects.select_related("company"), pk=pk)
    back = reverse("company_list") + f"?c={user.company_id}"
    if not user.is_active:
        messages.error(request, f"{user.name} está desactivado. Actívalo en el admin para darle acceso.")
        return redirect(back)
    invitation = not user.password
    if portal_auth.send_password_link(user, invitation=invitation):
        messages.success(request, (
            f"Invitación enviada a {user.email}." if invitation
            else f"Enviamos a {user.email} un enlace para crear una contraseña nueva."
        ))
    else:
        messages.error(request, f"No se pudo enviar el email a {user.email}. Revisa la configuración de Resend.")
    return redirect(back)
