import logging
import uuid
from django.db import models
from django.utils import timezone
from django.core.mail import send_mail
from django.conf import settings

logger = logging.getLogger(__name__)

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
    is_active = models.BooleanField(default=True, verbose_name="Activa")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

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
                                help_text="Contraseña para acceder al inventario desde el portal")
    created_at = models.DateTimeField(auto_now_add=True)

    def set_portal_password(self, raw_password):
        from django.contrib.auth.hashers import make_password
        self.password = make_password(raw_password)

    def check_portal_password(self, raw_password):
        from django.contrib.auth.hashers import check_password
        return check_password(raw_password, self.password)

    def __str__(self):
        return f"{self.name} ({self.company.name})"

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


def ticket_token():
    return uuid.uuid4().hex[:12].upper()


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

    def __str__(self):
        return f"[{self.token}] {self.subject}"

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
            f"Gracias,\nEquipo de Soporte"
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

    def send_status_update_email(self, new_status_name):
        subject_line = f"Actualización ticket #{self.token} — {new_status_name}"
        message = (
            f"Hola {self.requester_name},\n\n"
            f"El estado de tu ticket ha cambiado a: {new_status_name}\n\n"
            f"Ticket: #{self.token}\n"
            f"Asunto: {self.subject}\n\n"
            f"Puedes ver los detalles en:\n"
            f"{settings.SITE_URL}/portal/{self.company.slug}/ticket/{self.token}/\n\n"
            f"Gracias,\nEquipo de Soporte"
        )
        self._send_mail(subject_line, message, [self.requester_email])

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

    class Meta:
        verbose_name = "Comentario"
        verbose_name_plural = "Comentarios"
        ordering = ["created_at"]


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
