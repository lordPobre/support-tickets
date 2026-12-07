import logging
import uuid
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.core.mail import send_mail
from django.conf import settings

from .rut import clean_rut, validate_rut

logger = logging.getLogger(__name__)

# Firma de los emails al cliente (soporte lo da Perseus; Solvo es la app)
EMAIL_SIGNATURE = "Gracias,\nEquipo de Soporte · Perseus Technology\n\n—\nEnviado con Solvo"

# Segundos máximos esperando a Resend. El envío ocurre dentro de la petición
# (PythonAnywhere no ejecuta threads en web apps), así que no puede colgarse.
EMAIL_TIMEOUT_SECONDS = 10


def send_notification_email(subject, message, recipients):
    """
    Envía un email de texto plano de forma síncrona.

    Usa Resend si hay RESEND_API_KEY; si no, el backend de email de Django.
    Devuelve True si se envió. Cualquier error queda en el log y devuelve False:
    un email fallido nunca debe impedir crear o actualizar un ticket.
    """
    recipients = [r for r in recipients if r]
    if not recipients:
        return False

    api_key = getattr(settings, "RESEND_API_KEY", "")
    try:
        if api_key:
            import resend
            resend.api_key = api_key
            if hasattr(resend, "RequestsClient"):
                resend.default_http_client = resend.RequestsClient(timeout=EMAIL_TIMEOUT_SECONDS)
            resend.Emails.send({
                "from": settings.DEFAULT_FROM_EMAIL,
                "to": recipients,
                "subject": subject,
                "text": message,
            })
            logger.info("[EMAIL] Enviado via Resend a %s — %s", recipients, subject)
        else:
            send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, recipients, fail_silently=False)
            logger.info("[EMAIL] Enviado via backend Django a %s — %s", recipients, subject)
        return True
    except Exception as e:
        logger.error("[EMAIL] Error enviando a %s — %s: %s: %s",
                     recipients, subject, type(e).__name__, e)
        return False


class Company(models.Model):
    name = models.CharField(max_length=200, verbose_name="Nombre")
    slug = models.SlugField(unique=True, help_text="Identificador único para la URL del portal público")
    contact_email = models.EmailField(verbose_name="Email de contacto")
    logo = models.FileField(upload_to="companies/logos/", blank=True, null=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    rut = models.CharField(max_length=12, blank=True, verbose_name="RUT", validators=[validate_rut],
                           help_text="Aparece en los cobros. Ej: 76.123.456-7")
    is_active = models.BooleanField(default=True, verbose_name="Activa")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        try:
            self.rut = clean_rut(self.rut)
        except ValidationError:
            pass  # el validador del campo ya informa el error

    def open_tickets_count(self):
        return self.tickets.exclude(status__is_closed_state=True).count()

    class Meta:
        verbose_name = "Empresa"
        verbose_name_plural = "Empresas"
        ordering = ["name"]


class CompanyUser(models.Model):
    """A contact/user belonging to a company. Created by admin."""
    company = models.ForeignKey(
        Company, on_delete=models.CASCADE,
        related_name="users", verbose_name="Empresa"
    )
    name = models.CharField(max_length=200, verbose_name="Nombre completo")
    email = models.EmailField(verbose_name="Email")
    position = models.CharField(max_length=100, blank=True, verbose_name="Cargo")
    is_active = models.BooleanField(default=True, verbose_name="Activo")
    is_manager = models.BooleanField(default=False, verbose_name="Es jefatura",
                                       help_text="Puede acceder al inventario de equipos en el portal")
    password = models.CharField(max_length=128, blank=True, verbose_name="Contraseña del portal",
                                help_text="Contraseña para entrar al portal")
    last_login = models.DateTimeField(null=True, blank=True, editable=False, verbose_name="Última entrada al portal")
    invited_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name="Invitación enviada")
    created_at = models.DateTimeField(auto_now_add=True)

    def set_portal_password(self, raw_password):
        from django.contrib.auth.hashers import make_password
        self.password = make_password(raw_password)

    def check_portal_password(self, raw_password):
        from django.contrib.auth.hashers import check_password
        return check_password(raw_password, self.password)

    def __str__(self):
        return f"{self.name} ({self.company.name})"

    @property
    def portal_access(self):
        """Estado del acceso al portal: "active", "invited" o "none"."""
        if self.password:
            return "active"
        return "invited" if self.invited_at else "none"

    class Meta:
        verbose_name = "Usuario de empresa"
        verbose_name_plural = "Usuarios de empresa"
        ordering = ["company", "name"]
        unique_together = [("company", "email")]


class TicketStatus(models.Model):
    name = models.CharField(max_length=100, verbose_name="Nombre")
    slug = models.SlugField(unique=True)
    color = models.CharField(max_length=7, default="#6B7280", help_text="Color hex, ej: #EF4444")
    order = models.PositiveIntegerField(default=0)
    is_closed_state = models.BooleanField(default=False, help_text="¿Este estado cierra el ticket?")
    notify_client = models.BooleanField(
        default=True, verbose_name="Avisar al cliente",
        help_text="Enviar un email al cliente cuando el ticket pasa a este estado",
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Estado"
        verbose_name_plural = "Estados"
        ordering = ["order"]


class TicketPriority(models.Model):
    name = models.CharField(max_length=100, verbose_name="Nombre")
    slug = models.SlugField(unique=True)
    color = models.CharField(max_length=7, default="#6B7280", help_text="Color hex")
    icon = models.CharField(max_length=50, default="circle", help_text="Nombre del ícono Heroicon")
    order = models.PositiveIntegerField(default=0)
    sla_hours = models.PositiveIntegerField(default=24, help_text="Horas de SLA para esta prioridad")

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Prioridad"
        verbose_name_plural = "Prioridades"
        ordering = ["order"]


# Slugs de los estados que usa la lógica (vienen de seed_initial_data)
OPEN_SLUG = "open"
IN_PROGRESS_SLUG = "in-progress"
WAITING_SLUG = "waiting-client"
RESOLVED_SLUG = "resolved"
CLOSED_SLUG = "closed"


def ticket_token():
    return uuid.uuid4().hex[:12].upper()


def format_duration(delta):
    """timedelta → '25 min', '1 h 40 min', '2 d 3 h'."""
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, rem = divmod(minutes, 60 * 24)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{mins} min"


# Clases Tailwind por tono del SLA (texto oscuro sobre fondo suave: contraste ≥ 4.5:1)
SLA_TONE_CLASSES = {
    "late":  "bg-red-50 text-red-700",
    "soon":  "bg-amber-50 text-amber-800",
    "ok":    "bg-slate-100 text-slate-700",
    "met":   "bg-emerald-50 text-emerald-700",
    "muted": "bg-slate-50 text-slate-500",
}
SLA_SOON_THRESHOLD = timedelta(hours=2)


class Ticket(models.Model):
    CATEGORY_SOFTWARE = "software"
    CATEGORY_HARDWARE = "hardware"
    CATEGORY_EMAIL = "email"
    CATEGORY_CHOICES = [
        (CATEGORY_SOFTWARE, "Software"),
        (CATEGORY_HARDWARE, "Hardware"),
        (CATEGORY_EMAIL, "Email / Correo"),
    ]
    CATEGORY_COLORS = {
        CATEGORY_SOFTWARE: "#6366F1",
        CATEGORY_HARDWARE: "#F59E0B",
        CATEGORY_EMAIL:    "#10B981",
    }
    CATEGORY_ICONS = {
        CATEGORY_SOFTWARE: "💻",
        CATEGORY_HARDWARE: "🖥️",
        CATEGORY_EMAIL:    "✉️",
    }

    # Impacto que reporta el cliente. Con esto el sistema sugiere la prioridad;
    # el cliente ya no la elige (todos marcaban "Alta").
    IMPACT_WORK_CHOICES = [
        ("yes",  "Sí, con normalidad"),
        ("hard", "Con dificultad"),
        ("no",   "No puedo trabajar"),
    ]
    IMPACT_SCOPE_CHOICES = [
        ("me",   "Solo a mí"),
        ("some", "A varias personas"),
        ("all",  "A toda la empresa"),
    ]

    token = models.CharField(max_length=12, unique=True, default=ticket_token, editable=False)
    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="tickets", verbose_name="Empresa"
    )
    company_user = models.ForeignKey(
        CompanyUser, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tickets", verbose_name="Usuario solicitante"
    )
    subject = models.CharField(max_length=300, verbose_name="Asunto")
    description = models.TextField(verbose_name="Descripción")

    # Category
    category = models.CharField(
        max_length=20, choices=CATEGORY_CHOICES,
        default=CATEGORY_SOFTWARE, verbose_name="Categoría de soporte"
    )

    # Contact info (kept for fallback / non-registered users)
    requester_name = models.CharField(max_length=200, verbose_name="Nombre del solicitante")
    requester_email = models.EmailField(verbose_name="Email del solicitante")

    # Classification
    status = models.ForeignKey(
        TicketStatus, on_delete=models.SET_NULL, null=True,
        related_name="tickets", verbose_name="Estado"
    )
    priority = models.ForeignKey(
        TicketPriority, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tickets", verbose_name="Prioridad"
    )

    # Billing
    assigned_value = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name="Valor asignado (CLP)",
        help_text="Valor cobrable por este ticket de soporte"
    )
    is_billed = models.BooleanField(default=False, verbose_name="Facturado")

    # Dates
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    # Internal notes
    internal_notes = models.TextField(blank=True, verbose_name="Notas internas")

    # Impacto reportado por el cliente
    impact_work = models.CharField(
        max_length=10, choices=IMPACT_WORK_CHOICES, blank=True, verbose_name="¿Puede trabajar?"
    )
    impact_scope = models.CharField(
        max_length=10, choices=IMPACT_SCOPE_CHOICES, blank=True, verbose_name="¿A quién afecta?"
    )

    # SLA de primera respuesta: vence en created_at + prioridad.sla_hours
    sla_due_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name="Vence la primera respuesta"
    )
    first_response_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Primera respuesta",
        help_text="Se completa sola con la primera respuesta de soporte visible para el cliente",
    )

    # Equipo afectado (opcional): arma el historial de cada equipo del inventario
    equipment = models.ForeignKey(
        "Equipment", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tickets", verbose_name="Equipo",
    )
    # Cobro en el que se incluyó. Un ticket entra en un solo cobro vigente.
    cobro = models.ForeignKey(
        "Cobro", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tickets", verbose_name="Cobro",
    )
    status_changed_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name="Último cambio de estado",
    )

    # "¿Quedó solucionado?" que responde el cliente al resolverse el ticket
    CSAT_CHOICES = [("yes", "Sí, quedó solucionado"), ("no", "No, sigue el problema")]
    csat_rating = models.CharField(
        max_length=3, choices=CSAT_CHOICES, blank=True, verbose_name="¿Quedó solucionado?",
    )
    csat_at = models.DateTimeField(null=True, blank=True, verbose_name="Respondió la encuesta")

    # Automatizaciones: evitan repetir el mismo aviso
    sla_alert_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    reminder_sent_at = models.DateTimeField(null=True, blank=True, editable=False)

    def __str__(self):
        return f"[{self.token}] {self.subject}"

    # ── SLA ────────────────────────────────────────────────────
    def compute_sla_due(self):
        if not self.priority_id:
            return None
        base = self.created_at or timezone.now()
        return base + timedelta(hours=self.priority.sla_hours)

    def save(self, *args, **kwargs):
        # El vencimiento se deriva de la fecha de creación y la prioridad, así
        # queda correcto aunque la prioridad se cambie desde el panel o el admin.
        adding = self._state.adding
        if adding and not self.status_changed_at:
            self.status_changed_at = timezone.now()
        if not adding:
            due = self.compute_sla_due()
            if due != self.sla_due_at:
                self.sla_due_at = due
                update_fields = kwargs.get("update_fields")
                if update_fields is not None and "sla_due_at" not in update_fields:
                    kwargs["update_fields"] = list(update_fields) + ["sla_due_at"]
        super().save(*args, **kwargs)
        if adding:
            # created_at recién existe después del primer INSERT (auto_now_add)
            due = self.compute_sla_due()
            if due != self.sla_due_at:
                self.sla_due_at = due
                Ticket.objects.filter(pk=self.pk).update(sla_due_at=due)

    def sla_info(self, now=None):
        """Estado del SLA de primera respuesta, listo para mostrar."""
        now = now or timezone.now()
        if self.first_response_at:
            took = format_duration(self.first_response_at - self.created_at)
            if self.sla_due_at and self.first_response_at > self.sla_due_at:
                state, tone, label = "met_late", "late", f"Respondido tarde ({took})"
            else:
                state, tone, label = "met", "met", f"Respondido en {took}"
        elif self.status_id and self.status.is_closed_state:
            state, tone, label = "closed", "muted", "Cerrado sin respuesta"
        elif not self.sla_due_at:
            state, tone, label = "none", "muted", "Sin prioridad"
        else:
            remaining = self.sla_due_at - now
            if remaining.total_seconds() < 0:
                state, tone, label = "overdue", "late", f"Vencido hace {format_duration(-remaining)}"
            else:
                state = "pending"
                tone = "soon" if remaining <= SLA_SOON_THRESHOLD else "ok"
                label = f"Vence en {format_duration(remaining)}"
        return {"state": state, "tone": tone, "label": label, "classes": SLA_TONE_CLASSES[tone]}

    @property
    def sla(self):
        return self.sla_info()

    @staticmethod
    def priority_slug_for_impact(work, scope):
        """Prioridad sugerida según lo que reporta el cliente (slugs del seed)."""
        if work == "no":
            return "critical" if scope == "all" else "high"
        if work == "hard":
            return "medium" if scope == "me" else "high"
        if work == "yes":
            return "medium" if scope == "all" else "low"
        return None

    # ── Historial ──────────────────────────────────────────────
    def log_event(self, kind, message, actor="", is_public=False):
        return TicketEvent.objects.create(
            ticket=self, kind=kind, message=message[:300], actor=actor[:200], is_public=is_public
        )

    def get_category_color(self):
        return self.CATEGORY_COLORS.get(self.category, "#6B7280")

    def get_category_icon(self):
        return self.CATEGORY_ICONS.get(self.category, "")

    def close(self):
        self.closed_at = timezone.now()
        self.save()

    def _send_mail(self, subject, message, recipients):
        """Envía un email y nunca rompe la petición si falla (solo lo registra)."""
        return send_notification_email(subject, message, recipients)

    def send_confirmation_email(self):
        # Email al cliente
        subject_cliente = f"Ticket #{self.token} recibido — {self.subject}"
        message_cliente = (
            f"Hola {self.requester_name},\n\n"
            f"Hemos recibido tu solicitud de soporte.\n\n"
            f"Ticket: #{self.token}\n"
            f"Categoría: {self.get_category_display()}\n"
            f"Asunto: {self.subject}\n"
            f"Empresa: {self.company.name}\n\n"
            f"Puedes seguir el estado de tu ticket en:\n"
            f"{settings.SITE_URL}/portal/{self.company.slug}/ticket/{self.token}/\n\n"
            + EMAIL_SIGNATURE
        )
        self._send_mail(subject_cliente, message_cliente, [self.requester_email])

        # Notificación al administrador
        admin_email = getattr(settings, "ADMIN_NOTIFICATION_EMAIL", settings.DEFAULT_FROM_EMAIL)
        subject_admin = f"[Nuevo Ticket] #{self.token} — {self.company.name}"
        message_admin = (
            f"Se ha recibido un nuevo ticket de soporte.\n\n"
            f"Token:       #{self.token}\n"
            f"Empresa:     {self.company.name}\n"
            f"Solicitante: {self.requester_name} ({self.requester_email})\n"
            f"Categoría:   {self.get_category_display()}\n"
            f"Asunto:      {self.subject}\n\n"
            f"Descripción:\n{self.description}\n\n"
            f"Ver ticket en el panel:\n"
            f"{settings.SITE_URL}/tickets/{self.token}/\n"
        )
        self._send_mail(subject_admin, message_admin, [admin_email])

    def send_client_reply_notification(self, comment):
        """Avisa al administrador que el cliente respondió desde el portal."""
        admin_email = getattr(settings, "ADMIN_NOTIFICATION_EMAIL", settings.DEFAULT_FROM_EMAIL)
        subject_line = f"[Respuesta del cliente] #{self.token} — {self.subject}"
        message = (
            f"{comment.author_name} respondió en el ticket #{self.token} ({self.company.name}).\n\n"
            f"{comment.message}\n\n"
            f"Ver ticket en el panel:\n"
            f"{settings.SITE_URL}/tickets/{self.token}/\n"
        )
        return self._send_mail(subject_line, message, [admin_email])

    def portal_url(self):
        return f"{settings.SITE_URL}/portal/{self.company.slug}/ticket/{self.token}/"

    def asks_csat(self):
        """True si el ticket está resuelto, sin respuesta a la encuesta y la encuesta está activa."""
        return (
            bool(self.status_id) and self.status.slug == RESOLVED_SLUG
            and not self.csat_rating and AppSettings.load().csat_enabled
        )

    def _csat_block(self):
        if not self.asks_csat():
            return ""
        return (
            "¿Quedó solucionado? Respóndelo con un clic:\n"
            f"{self.portal_url()}?solucionado=si\n"
            "Si sigue el problema, en el mismo enlace puedes contarnos qué pasa y lo reabrimos.\n\n"
        )

    def send_staff_reply_email(self, comment, new_status=None):
        """Email al cliente con el texto de la respuesta (y el nuevo estado, si cambió)."""
        subject_line = f"Respuesta a tu ticket #{self.token} — {self.subject}"
        status_line = f"Estado del ticket: {new_status.name}\n\n" if new_status else ""
        message = (
            f"Hola {self.requester_name},\n\n"
            f"{comment.author_name} respondió tu ticket:\n\n"
            f"{comment.message}\n\n"
            f"{status_line}"
            f"{self._csat_block()}"
            f"Para responder o ver el detalle:\n"
            f"{self.portal_url()}\n\n"
            + EMAIL_SIGNATURE
        )
        return self._send_mail(subject_line, message, [self.requester_email])

    def send_status_update_email(self, new_status_name):
        subject_line = f"Actualización ticket #{self.token} — {new_status_name}"
        message = (
            f"Hola {self.requester_name},\n\n"
            f"El estado de tu ticket ha cambiado a: {new_status_name}\n\n"
            f"Ticket: #{self.token}\n"
            f"Asunto: {self.subject}\n\n"
            f"{self._csat_block()}"
            f"Puedes ver los detalles en:\n"
            f"{self.portal_url()}\n\n"
            + EMAIL_SIGNATURE
        )
        self._send_mail(subject_line, message, [self.requester_email])

    def send_waiting_reminder_email(self):
        subject_line = f"Seguimos esperando tu respuesta — ticket #{self.token}"
        message = (
            f"Hola {self.requester_name},\n\n"
            f"Tu ticket «{self.subject}» está esperando tu respuesta para poder continuar.\n\n"
            f"Responde aquí:\n{self.portal_url()}\n\n"
            + EMAIL_SIGNATURE
        )
        return self._send_mail(subject_line, message, [self.requester_email])

    class Meta:
        verbose_name = "Ticket"
        verbose_name_plural = "Tickets"
        ordering = ["-created_at"]


class TicketAttachment(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to="attachments/%Y/%m/")
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.original_name

    class Meta:
        verbose_name = "Adjunto"
        verbose_name_plural = "Adjuntos"


class TicketComment(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="comments")
    author_name = models.CharField(max_length=200)
    author_email = models.EmailField()
    is_staff = models.BooleanField(default=False)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    is_internal = models.BooleanField(default=False, help_text="Nota interna (no visible al cliente)")

    def __str__(self):
        return f"Comentario de {self.author_name} en {self.ticket.token}"

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        super().save(*args, **kwargs)
        # La primera respuesta de soporte visible para el cliente cumple el SLA.
        # Va aquí (y no en la vista) para que cuente también si respondes desde el admin.
        if is_new and self.is_staff and not self.is_internal:
            updated = Ticket.objects.filter(
                pk=self.ticket_id, first_response_at__isnull=True
            ).update(first_response_at=self.created_at)
            if updated:
                self.ticket.first_response_at = self.created_at

    class Meta:
        verbose_name = "Comentario"
        verbose_name_plural = "Comentarios"
        ordering = ["created_at"]


class TicketEvent(models.Model):
    """Cambios en un ticket: quién cambió qué y cuándo. Sirve si un cliente discute un cobro."""
    KIND_CHOICES = [
        ("created",  "Creado"),
        ("status",   "Estado"),
        ("priority", "Prioridad"),
        ("value",    "Valor"),
        ("billed",   "Facturación"),
        ("equipment", "Equipo"),
        ("csat",     "Encuesta"),
        ("auto",     "Automático"),
    ]
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    message = models.CharField(max_length=300)
    actor = models.CharField(max_length=200, blank=True)
    is_public = models.BooleanField(default=False, help_text="Visible para el cliente en el portal")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.ticket.token} · {self.message}"

    class Meta:
        verbose_name = "Evento del ticket"
        verbose_name_plural = "Historial de tickets"
        ordering = ["created_at"]


class CannedResponse(models.Model):
    """Respuestas guardadas para no escribir lo mismo cada vez."""
    VARIABLES_HELP = "Variables: {nombre}, {token}, {empresa}, {asunto}"

    title = models.CharField(max_length=100, verbose_name="Título")
    body = models.TextField(verbose_name="Texto", help_text=VARIABLES_HELP)
    is_active = models.BooleanField(default=True, verbose_name="Activa")
    times_used = models.PositiveIntegerField(default=0, editable=False, verbose_name="Veces usada")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title

    def render_for(self, ticket):
        first_name = (ticket.requester_name or "").split(" ")[0]
        return (
            self.body
            .replace("{nombre}", first_name)
            .replace("{token}", ticket.token)
            .replace("{empresa}", ticket.company.name)
            .replace("{asunto}", ticket.subject)
        )

    class Meta:
        verbose_name = "Respuesta guardada"
        verbose_name_plural = "Respuestas guardadas"
        ordering = ["-times_used", "title"]


# ─────────────────────────────────────────────────────────────
#  INVENTARIO DE EQUIPOS
# ─────────────────────────────────────────────────────────────

class Equipment(models.Model):

    DEVICE_TYPES = [
        ("desktop",  "Desktop / PC"),
        ("laptop",   "Notebook / Laptop"),
        ("server",   "Servidor"),
        ("printer",  "Impresora"),
        ("monitor",  "Monitor"),
        ("switch",   "Switch / Router"),
        ("other",    "Otro"),
    ]

    STATUS_CHOICES = [
        ("active",      "Activo"),
        ("maintenance", "En mantención"),
        ("retired",     "Dado de baja"),
        ("storage",     "En bodega"),
    ]

    company      = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="equipment", verbose_name="Empresa")
    assigned_to  = models.ForeignKey(CompanyUser, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="equipment", verbose_name="Asignado a")

    # Identificación
    device_type  = models.CharField(max_length=20, choices=DEVICE_TYPES, default="desktop", verbose_name="Tipo de equipo")
    brand        = models.CharField(max_length=100, verbose_name="Marca")
    model        = models.CharField(max_length=100, verbose_name="Modelo")
    serial_number= models.CharField(max_length=200, unique=True, verbose_name="Número de serie")
    year         = models.PositiveIntegerField(verbose_name="Año de adquisición")

    # Estado
    status       = models.CharField(max_length=20, choices=STATUS_CHOICES, default="active", verbose_name="Estado")

    # Especificaciones técnicas (opcional)
    specs        = models.TextField(blank=True, verbose_name="Especificaciones",
                                    help_text="CPU, RAM, disco, etc.")
    notes        = models.TextField(blank=True, verbose_name="Notas adicionales")

    # Imagen del equipo
    image        = models.FileField(upload_to="equipment/images/", blank=True, null=True, verbose_name="Imagen")

    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.get_device_type_display()} — {self.brand} {self.model} ({self.serial_number})"

    class Meta:
        verbose_name = "Equipo"
        verbose_name_plural = "Equipos"
        ordering = ["company", "device_type", "brand"]


# ─────────────────────────────────────────────────────────────
#  COBROS
# ─────────────────────────────────────────────────────────────

IVA_RATE = 19  # % de IVA en Chile; se guarda en cada cobro por si cambia


class Cobro(models.Model):
    """Agrupa tickets resueltos de una empresa en un documento con número y PDF.

    total es lo que se cobra: la suma de los tickets más el IVA si el cobro lo lleva."""
    STATUS_PENDING = "pending"
    STATUS_PAID = "paid"
    STATUS_VOID = "void"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente de pago"),
        (STATUS_PAID, "Pagado"),
        (STATUS_VOID, "Anulado"),
    ]

    number = models.CharField(max_length=20, unique=True, verbose_name="Número")
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="cobros", verbose_name="Empresa")
    period_label = models.CharField(max_length=60, verbose_name="Período")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, verbose_name="Estado")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="Total (CLP)")
    iva_rate = models.PositiveSmallIntegerField(default=0, verbose_name="IVA (%)",
                                                help_text="0 = el cobro no lleva IVA")
    iva_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="IVA (CLP)")
    due_date = models.DateField(null=True, blank=True, verbose_name="Vence")
    issued_at = models.DateTimeField(default=timezone.now, verbose_name="Emitido")
    issued_by = models.CharField(max_length=200, blank=True, verbose_name="Emitido por")
    paid_at = models.DateTimeField(null=True, blank=True, verbose_name="Pagado el")
    voided_at = models.DateTimeField(null=True, blank=True, verbose_name="Anulado el")
    notes = models.TextField(blank=True, verbose_name="Notas")

    def __str__(self):
        return f"{self.number} · {self.company.name}"

    @property
    def subtotal(self):
        """Suma de los tickets, sin IVA."""
        return self.total - self.iva_amount

    @property
    def has_iva(self):
        return self.iva_rate > 0

    @staticmethod
    def next_number(year):
        prefix = f"COB-{year}-"
        used = [
            int(n.rsplit("-", 1)[1])
            for n in Cobro.objects.filter(number__startswith=prefix).values_list("number", flat=True)
            if n.rsplit("-", 1)[1].isdigit()
        ]
        return f"{prefix}{(max(used) + 1 if used else 1):03d}"

    class Meta:
        verbose_name = "Cobro"
        verbose_name_plural = "Cobros"
        ordering = ["-issued_at", "-id"]


class CobroItem(models.Model):
    """Línea de un cobro. Copia los datos del ticket al emitir: si después
    cambia el valor del ticket, el cobro emitido no cambia."""
    cobro = models.ForeignKey(Cobro, on_delete=models.CASCADE, related_name="items")
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True, related_name="cobro_items")
    token = models.CharField(max_length=12)
    subject = models.CharField(max_length=300)
    category = models.CharField(max_length=20, blank=True)
    requester = models.CharField(max_length=200, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    value = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.cobro.number} · {self.token}"

    def get_category_display(self):
        return dict(Ticket.CATEGORY_CHOICES).get(self.category, self.category)

    class Meta:
        verbose_name = "Línea de cobro"
        verbose_name_plural = "Líneas de cobro"
        ordering = ["closed_at", "id"]


# ─────────────────────────────────────────────────────────────
#  CONFIGURACIÓN
# ─────────────────────────────────────────────────────────────

DEFAULT_COBRO_NOTE = (
    "Este documento detalla los servicios de soporte prestados en el período. "
    "No es un documento tributario: la factura se emite por separado."
)


class AppSettings(models.Model):
    """Reglas que se editan desde Configuración. Siempre una sola fila (pk=1)."""
    csat_enabled = models.BooleanField(
        default=True, verbose_name="Preguntar «¿Quedó solucionado?» al resolver",
    )
    autoclose_enabled = models.BooleanField(default=True, verbose_name="Cerrar resueltos sin respuesta")
    autoclose_days = models.PositiveSmallIntegerField(default=5, verbose_name="Días para cerrar")
    sla_alert_enabled = models.BooleanField(default=True, verbose_name="Avisarme cuando un ticket sale de SLA")
    reminder_enabled = models.BooleanField(default=False, verbose_name="Recordar al cliente que esperamos su respuesta")
    reminder_days = models.PositiveSmallIntegerField(default=3, verbose_name="Días esperando antes del recordatorio")
    automations_ran_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Datos que van en los PDF de cobro y comprobantes
    issuer_name = models.CharField(max_length=120, default="Perseus Technology", verbose_name="Nombre o razón social")
    issuer_rut = models.CharField(max_length=12, blank=True, verbose_name="RUT", validators=[validate_rut])
    issuer_address = models.CharField(max_length=200, blank=True, verbose_name="Dirección")
    issuer_email = models.EmailField(blank=True, default="soporte@perseustechnology.dev", verbose_name="Email")
    issuer_phone = models.CharField(max_length=30, blank=True, verbose_name="Teléfono")
    bank_name = models.CharField(max_length=80, blank=True, verbose_name="Banco")
    bank_account_type = models.CharField(max_length=40, blank=True, default="Cuenta corriente", verbose_name="Tipo de cuenta")
    bank_account_number = models.CharField(max_length=40, blank=True, verbose_name="Número de cuenta")
    bank_holder = models.CharField(max_length=120, blank=True, verbose_name="Titular",
                                   help_text="Si queda vacío se usa el nombre del emisor")
    bank_holder_rut = models.CharField(max_length=12, blank=True, verbose_name="RUT del titular",
                                       validators=[validate_rut], help_text="Si queda vacío se usa el RUT del emisor")
    payment_email = models.EmailField(blank=True, verbose_name="Enviar comprobante de pago a",
                                      help_text="Si queda vacío se usa el email del emisor")
    payment_days = models.PositiveSmallIntegerField(default=15, verbose_name="Días para pagar",
                                                    help_text="0 = el cobro no muestra vencimiento")
    cobro_note = models.TextField(blank=True, default=DEFAULT_COBRO_NOTE, verbose_name="Nota al pie del cobro")

    # Última vez que se descargó un respaldo fuera del servidor (Configuración > Respaldo)
    backup_downloaded_at = models.DateTimeField(null=True, blank=True, editable=False)

    BACKUP_REMINDER_DAYS = 7

    @property
    def backup_overdue_days(self):
        """Días desde el último respaldo descargado (None si nunca), solo si ya toca otro."""
        if not self.backup_downloaded_at:
            return None
        days = (timezone.now() - self.backup_downloaded_at).days
        return days if days >= self.BACKUP_REMINDER_DAYS else 0

    @property
    def backup_due(self):
        return self.backup_downloaded_at is None or self.backup_overdue_days > 0

    def __str__(self):
        return "Configuración"

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def payment_rows(self):
        """Filas de "Datos para transferencia"; vacío si falta el número de cuenta."""
        if not self.bank_account_number.strip():
            return []
        rows = [
            ("Banco", self.bank_name),
            (self.bank_account_type or "Cuenta", self.bank_account_number),
            ("Titular", self.bank_holder or self.issuer_name),
            ("RUT", self.bank_holder_rut or self.issuer_rut),
            ("Comprobante a", self.payment_email or self.issuer_email),
        ]
        return [(k, v) for k, v in rows if v]

    class Meta:
        verbose_name = "Configuración"
        verbose_name_plural = "Configuración"
