from django import forms
from .models import AppSettings, Ticket, TicketComment, CompanyUser
from .rut import clean_rut


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            result = [single_file_clean(d, initial) for d in data]
        else:
            result = [single_file_clean(data, initial)]
        return result


# Clase del sistema de diseño (static_src/input.css → .field). Un solo lugar para
# el estilo de todos los campos del panel y del portal.
INPUT_CLASS = "field"

SELECT_CLASS = "field cursor-pointer"


class TicketPublicForm(forms.ModelForm):
    """Form for public portal ticket creation."""

    attachments = MultipleFileField(
        required=False,
        label="Archivos adjuntos",
        widget=MultipleFileInput(attrs={
            "class": "hidden",
            "accept": ".pdf,.png,.jpg,.jpeg,.gif,.txt,.doc,.docx,.xls,.xlsx,.zip",
            "id": "file-upload",
            "multiple": True,
        })
    )

    class Meta:
        model = Ticket
        # Sin company_user ni priority: la lista pública de usuarios exponía los
        # nombres del personal y permitía crear tickets a nombre de otro; la
        # prioridad ahora la sugiere el impacto y la confirma soporte.
        fields = [
            "requester_name", "requester_email",
            "category", "impact_work", "impact_scope", "subject", "description", "equipment",
        ]
        widgets = {
            "equipment": forms.Select(attrs={"class": SELECT_CLASS}),
            "impact_work": forms.RadioSelect,
            "impact_scope": forms.RadioSelect,
            "requester_name": forms.TextInput(attrs={
                "placeholder": "Tu nombre completo",
                "class": INPUT_CLASS,
            }),
            "requester_email": forms.EmailInput(attrs={
                "placeholder": "tu@email.com",
                "class": INPUT_CLASS,
            }),
            # category is rendered manually as card buttons in template
            "category": forms.HiddenInput(),
            "subject": forms.TextInput(attrs={
                "placeholder": "Ej: el notebook no enciende",
                "class": INPUT_CLASS,
            }),
            "description": forms.Textarea(attrs={
                "placeholder": "Qué estabas haciendo, qué mensaje aparece y desde cuándo.",
                "rows": 4,
                "class": INPUT_CLASS + " resize-y",
            }),
        }
        labels = {
            "requester_name": "Tu nombre",
            "requester_email": "Tu email",
            "category": "Tipo de soporte",
            "impact_work": "¿Puedes seguir trabajando?",
            "impact_scope": "¿A quién afecta?",
            "subject": "Asunto",
            "description": "Descripción del problema",
            "equipment": "Equipo afectado",
        }

    def __init__(self, company=None, portal_user=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.company = company
        self.portal_user = portal_user

        for name in ("impact_work", "impact_scope"):
            field = self.fields[name]
            field.required = True
            field.choices = [c for c in field.choices if c[0]]  # sin la opción vacía "------"

        if portal_user:
            # Con sesión, nombre y email salen de la cuenta (no se pueden suplantar).
            self.fields["requester_name"].required = False
            self.fields["requester_email"].required = False

        # Equipo afectado: solo con sesión (sin sesión mostraría el inventario a
        # cualquiera). Jefatura elige entre los de la empresa; el resto, los suyos.
        from .models import Equipment
        equipment = self.fields["equipment"]
        equipment.required = False
        equipment.empty_label = "No aplica / no sé"
        if portal_user:
            qs = Equipment.objects.filter(company=portal_user.company).exclude(status="retired")
            if not portal_user.is_manager:
                qs = qs.filter(assigned_to=portal_user)
            equipment.queryset = qs.select_related("assigned_to")
            equipment.label_from_instance = lambda e: (
                f"{e.brand} {e.model} · {e.serial_number}"
                + (f" · {e.assigned_to.name}" if portal_user.is_manager and e.assigned_to else "")
            )
        else:
            equipment.queryset = Equipment.objects.none()

    @property
    def show_equipment(self):
        return self.fields["equipment"].queryset.exists()

    def clean(self):
        cleaned = super().clean()
        if self.portal_user:
            cleaned["requester_name"] = self.portal_user.name
            cleaned["requester_email"] = self.portal_user.email

        if not cleaned.get("category"):
            self.add_error("category", "Selecciona el tipo de soporte.")

        return cleaned

    def suggested_priority(self):
        """TicketPriority sugerida por el impacto, o None si no existe ese slug."""
        from .models import TicketPriority
        slug = Ticket.priority_slug_for_impact(
            self.cleaned_data.get("impact_work"), self.cleaned_data.get("impact_scope")
        )
        return TicketPriority.objects.filter(slug=slug).first() if slug else None


class TicketCommentForm(forms.ModelForm):
    class Meta:
        model = TicketComment
        fields = ["message"]
        widgets = {
            "message": forms.Textarea(attrs={
                "placeholder": "Escribe tu respuesta...",
                "rows": 4,
                "class": INPUT_CLASS + " resize-y",
            })
        }
        labels = {"message": "Tu mensaje"}


class TicketSearchForm(forms.Form):
    token = forms.CharField(
        max_length=12,
        label="",
        widget=forms.TextInput(attrs={
            "placeholder": "Ej: A1B2C3D4E5F6",
            "class": INPUT_CLASS + " min-h-[46px] font-mono uppercase tracking-widest placeholder:normal-case placeholder:tracking-normal placeholder:font-sans",
            "autocomplete": "off",
        })
    )


class EquipmentForm(forms.ModelForm):
    """Form for creating and editing equipment."""

    class Meta:
        from tickets.models import Equipment as _Eq
        model = _Eq
        fields = [
            "company", "device_type", "brand", "model",
            "serial_number", "year", "status",
            "assigned_to", "specs", "notes", "image",
        ]
        widgets = {
            "company": forms.Select(attrs={"class": SELECT_CLASS, "id": "id_company"}),
            "device_type": forms.Select(attrs={"class": SELECT_CLASS}),
            "brand": forms.TextInput(attrs={"placeholder": "Ej: Dell, HP, Lenovo", "class": INPUT_CLASS}),
            "model": forms.TextInput(attrs={"placeholder": "Ej: Latitude 5520", "class": INPUT_CLASS}),
            "serial_number": forms.TextInput(attrs={"placeholder": "Ej: SN123456789", "class": INPUT_CLASS + " font-mono uppercase placeholder:normal-case placeholder:font-sans"}),
            "year": forms.NumberInput(attrs={"placeholder": "Ej: 2022", "min": 1990, "max": 2030, "class": INPUT_CLASS}),
            "status": forms.Select(attrs={"class": SELECT_CLASS}),
            "assigned_to": forms.Select(attrs={"class": SELECT_CLASS, "id": "id_assigned_to"}),
            "specs": forms.Textarea(attrs={
                "placeholder": "CPU: Intel i5 12a gen\nRAM: 16GB DDR4\nDisco: SSD 512GB",
                "rows": 4, "class": INPUT_CLASS + " resize-y",
            }),
            "notes": forms.Textarea(attrs={
                "placeholder": "Observaciones adicionales...",
                "rows": 3, "class": INPUT_CLASS + " resize-y",
            }),
            "image": forms.FileInput(attrs={"class": "hidden", "id": "equipment-image-input",
                                            "accept": "image/*"}),
        }
        labels = {
            "company": "Empresa",
            "device_type": "Tipo de equipo",
            "brand": "Marca",
            "model": "Modelo",
            "serial_number": "Número de serie",
            "year": "Año de adquisición",
            "status": "Estado",
            "assigned_to": "Asignado a",
            "specs": "Especificaciones técnicas",
            "notes": "Notas",
            "image": "Imagen del equipo",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import CompanyUser
        self.fields["assigned_to"].queryset = CompanyUser.objects.none()
        self.fields["assigned_to"].empty_label = "— Sin asignar —"
        self.fields["company"].empty_label = "Elige una empresa"
        self.fields["assigned_to"].required = False

        # If editing or POST with company, filter assigned_to
        company_id = None
        if self.instance and self.instance.pk and self.instance.company_id:
            company_id = self.instance.company_id
        if "company" in self.data:
            try:
                company_id = int(self.data["company"])
            except (ValueError, TypeError):
                pass
        if company_id:
            self.fields["assigned_to"].queryset = CompanyUser.objects.filter(
                company_id=company_id, is_active=True
            )


class CompanyUserPanelForm(forms.ModelForm):
    """Agregar o editar un usuario del portal desde la pantalla Empresas del panel."""

    invite = forms.BooleanField(
        required=False, initial=True, label="Enviarle la invitación por email ahora",
        help_text="Le llega un enlace para crear su contraseña (vence en 3 días).",
        widget=forms.CheckboxInput(attrs={"class": "switch", "role": "switch"}),
    )

    class Meta:
        model = CompanyUser
        fields = ["name", "email", "position", "is_manager", "is_active"]
        labels = {
            "name": "Nombre completo",
            "email": "Email de trabajo",
            "position": "Cargo",
            "is_manager": "Es jefatura",
            "is_active": "Activo",
        }
        help_texts = {
            "is_manager": "Ve los tickets de toda la empresa, sus cobros y el inventario.",
            "is_active": "Si lo desactivas, no puede entrar al portal.",
        }
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "Ej: Camila Fuentes", "autocomplete": "off"}),
            "email": forms.EmailInput(attrs={"class": INPUT_CLASS, "placeholder": "nombre@empresa.cl", "autocomplete": "off"}),
            "position": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "Ej: Finanzas"}),
            "is_manager": forms.CheckboxInput(attrs={"class": "switch", "role": "switch"}),
            "is_active": forms.CheckboxInput(attrs={"class": "switch", "role": "switch"}),
        }

    def __init__(self, *args, company=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.company = company
        self.fields["position"].required = False
        if self.instance.pk:
            del self.fields["invite"]  # al editar, la invitación va con su propio botón
        else:
            del self.fields["is_active"]  # un usuario nuevo siempre parte activo

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        taken = CompanyUser.objects.filter(company=self.company, email__iexact=email)
        if self.instance.pk:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise forms.ValidationError(f"Ya hay un usuario con ese email en {self.company.name}.")
        return email


class BillingSettingsForm(forms.ModelForm):
    """Datos del emisor y de pago que salen en los PDF de cobro (Configuración)."""

    class Meta:
        model = AppSettings
        fields = [
            "issuer_name", "issuer_rut", "issuer_address", "issuer_email", "issuer_phone",
            "bank_name", "bank_account_type", "bank_account_number", "bank_holder", "bank_holder_rut",
            "payment_email", "payment_days", "cobro_note",
        ]
        widgets = {
            "issuer_name": forms.TextInput(attrs={"class": INPUT_CLASS}),
            "issuer_rut": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "76.123.456-7", "inputmode": "text"}),
            "issuer_address": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "Calle 123, oficina 4, Santiago"}),
            "issuer_email": forms.EmailInput(attrs={"class": INPUT_CLASS}),
            "issuer_phone": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "+56 9 1234 5678", "inputmode": "tel"}),
            "bank_name": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "Ej: Banco de Chile"}),
            "bank_account_type": forms.TextInput(attrs={"class": INPUT_CLASS, "list": "account-types"}),
            "bank_account_number": forms.TextInput(attrs={"class": INPUT_CLASS, "inputmode": "numeric"}),
            "bank_holder": forms.TextInput(attrs={"class": INPUT_CLASS}),
            "bank_holder_rut": forms.TextInput(attrs={"class": INPUT_CLASS, "placeholder": "76.123.456-7"}),
            "payment_email": forms.EmailInput(attrs={"class": INPUT_CLASS}),
            "payment_days": forms.NumberInput(attrs={"class": INPUT_CLASS + " w-24 text-right", "min": 0, "max": 90}),
            "cobro_note": forms.Textarea(attrs={"class": INPUT_CLASS + " resize-y", "rows": 3}),
        }

    def clean_issuer_rut(self):
        return clean_rut(self.cleaned_data["issuer_rut"])

    def clean_bank_holder_rut(self):
        return clean_rut(self.cleaned_data["bank_holder_rut"])

    def clean_issuer_name(self):
        name = self.cleaned_data["issuer_name"].strip()
        if not name:
            raise forms.ValidationError("El cobro necesita el nombre de quien lo emite.")
        return name

    def clean_payment_days(self):
        days = self.cleaned_data["payment_days"]
        if days is None or days > 90:
            raise forms.ValidationError("Usa entre 0 y 90 días (0 = sin vencimiento).")
        return days
