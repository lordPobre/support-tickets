from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Company, CompanyUser, Ticket, TicketComment, TicketStatus, send_notification_email


class BaseData(TestCase):
    def setUp(self):
        cache.clear()
        self.company = Company.objects.create(name="VC Chile", slug="vcchile", contact_email="c@vc.cl")
        self.other_company = Company.objects.create(name="Otra", slug="otra", contact_email="o@o.cl")
        self.open = TicketStatus.objects.create(name="Abierto", slug="open", order=1)
        self.closed = TicketStatus.objects.create(name="Resuelto", slug="resolved", order=4, is_closed_state=True)

        self.ana = CompanyUser.objects.create(company=self.company, name="Ana", email="ana@vc.cl")
        self.ana.set_portal_password("clave-ana")
        self.ana.save()
        self.jefe = CompanyUser.objects.create(company=self.company, name="Jefe", email="jefe@vc.cl", is_manager=True)
        self.jefe.set_portal_password("clave-jefe")
        self.jefe.save()

        self.t_ana = Ticket.objects.create(
            company=self.company, company_user=self.ana, subject="Ticket de Ana",
            description="x", requester_name="Ana", requester_email="ana@vc.cl", status=self.open,
        )
        self.t_otro = Ticket.objects.create(
            company=self.company, subject="Ticket de Pedro",
            description="x", requester_name="Pedro", requester_email="pedro@vc.cl", status=self.open,
        )

    def portal_login(self, email, password, next_url=None):
        url = reverse("portal_login", args=[self.company.slug])
        if next_url:
            url += "?next=" + next_url
        return self.client.post(url, {"email": email, "password": password})


class PortalHistoryTests(BaseData):
    def test_anonimo_no_ve_historial(self):
        r = self.client.get(reverse("portal_home", args=["vcchile"]))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Ticket de Ana")
        self.assertNotContains(r, "Ticket de Pedro")
        self.assertContains(r, "Inicia sesión para ver tus tickets")

    def test_usuario_ve_solo_sus_tickets(self):
        self.portal_login("ana@vc.cl", "clave-ana")
        r = self.client.get(reverse("portal_home", args=["vcchile"]))
        self.assertContains(r, "Ticket de Ana")
        self.assertNotContains(r, "Ticket de Pedro")

    def test_jefatura_ve_toda_la_empresa(self):
        self.portal_login("jefe@vc.cl", "clave-jefe")
        r = self.client.get(reverse("portal_company", args=["vcchile"]))
        self.assertContains(r, "Ticket de Ana")
        self.assertContains(r, "Ticket de Pedro")
        # En "Mis tickets" ve solo los suyos (no tiene)
        self.assertNotContains(self.client.get(reverse("portal_home", args=["vcchile"])), "Ticket de Pedro")

    def test_usuario_normal_no_ve_toda_la_empresa(self):
        self.portal_login("ana@vc.cl", "clave-ana")
        r = self.client.get(reverse("portal_company", args=["vcchile"]))
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]), fetch_redirect_response=False)

    def test_sesion_de_una_empresa_no_sirve_en_otra(self):
        self.portal_login("jefe@vc.cl", "clave-jefe")
        r = self.client.get(reverse("portal_home", args=["otra"]))
        self.assertIsNone(r.context["portal_user"])

    def test_ticket_creado_con_sesion_queda_a_nombre_del_usuario(self):
        self.portal_login("ana@vc.cl", "clave-ana")
        self.client.post(reverse("portal_home", args=["vcchile"]), {
            "action": "create", "category": "software", "subject": "Nuevo", "description": "d",
            "impact_work": "yes", "impact_scope": "me",
            # intenta suplantar: debe ignorarse
            "company_user": str(self.jefe.pk), "requester_email": "jefe@vc.cl", "requester_name": "Jefe",
        })
        t = Ticket.objects.get(subject="Nuevo")
        self.assertEqual(t.company_user, self.ana)
        self.assertEqual(t.requester_email, "ana@vc.cl")

    def test_mensaje_de_ticket_creado_muestra_codigo_en_negrita(self):
        r = self.client.post(reverse("portal_home", args=["vcchile"]), {
            "action": "create", "category": "software", "subject": "Con mensaje", "description": "d",
            "requester_name": "Ana", "requester_email": "ana@vc.cl",
            "impact_work": "yes", "impact_scope": "me",
        }, follow=True)
        t = Ticket.objects.get(subject="Con mensaje")
        self.assertContains(r, f"<strong>{t.token}</strong>", html=False)


class PortalLoginTests(BaseData):
    def test_usuario_normal_puede_entrar(self):
        r = self.portal_login("ana@vc.cl", "clave-ana")
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]), fetch_redirect_response=False)
        self.ana.refresh_from_db()
        self.assertIsNotNone(self.ana.last_login)

    def test_next_externo_se_ignora(self):
        r = self.portal_login("ana@vc.cl", "clave-ana", next_url="https://evil.example.com/")
        self.assertTrue(r["Location"].startswith("/portal/vcchile/"))

    def test_next_interno_se_respeta(self):
        r = self.portal_login("jefe@vc.cl", "clave-jefe", next_url="/portal/vcchile/inventario/")
        self.assertEqual(r["Location"], "/portal/vcchile/inventario/")

    def test_mismo_mensaje_si_email_no_existe_o_clave_mala(self):
        r1 = self.portal_login("nadie@vc.cl", "x")
        r2 = self.portal_login("ana@vc.cl", "mala")
        self.assertEqual(r1.context["error"], r2.context["error"])

    def test_usuario_sin_contrasena_no_entra(self):
        CompanyUser.objects.create(company=self.company, name="Sin", email="sin@vc.cl")
        r = self.portal_login("sin@vc.cl", "")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["error"], "Email o contraseña incorrectos.")

    @override_settings(LOGIN_MAX_ATTEMPTS=5)
    def test_bloqueo_tras_5_intentos(self):
        for _ in range(5):
            self.portal_login("ana@vc.cl", "mala")
        r = self.portal_login("ana@vc.cl", "clave-ana")  # correcta, pero bloqueada
        self.assertEqual(r.status_code, 200)
        self.assertIn("Demasiados intentos", r.context["error"])
        self.assertNotIn("portal_user_vcchile", self.client.session)


class PortalInventoryTests(BaseData):
    def test_anonimo_va_al_login(self):
        r = self.client.get(reverse("portal_inventory", args=["vcchile"]))
        self.assertTrue(r["Location"].startswith("/portal/vcchile/login/?next="))

    def test_usuario_normal_no_ve_inventario(self):
        self.portal_login("ana@vc.cl", "clave-ana")
        r = self.client.get(reverse("portal_inventory", args=["vcchile"]))
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]), fetch_redirect_response=False)

    def test_jefatura_ve_inventario(self):
        self.portal_login("jefe@vc.cl", "clave-jefe")
        r = self.client.get(reverse("portal_inventory", args=["vcchile"]))
        self.assertEqual(r.status_code, 200)


class StaffLoginLockoutTests(TestCase):
    def setUp(self):
        cache.clear()
        get_user_model().objects.create_user("carlos", password="correcta")

    @override_settings(LOGIN_MAX_ATTEMPTS=5)
    def test_bloqueo_panel(self):
        url = reverse("login")
        for _ in range(5):
            self.client.post(url, {"username": "carlos", "password": "mala"})
        r = self.client.post(url, {"username": "carlos", "password": "correcta"})
        self.assertContains(r, "Demasiados intentos")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_correcto_limpia_contador(self):
        url = reverse("login")
        self.client.post(url, {"username": "carlos", "password": "mala"})
        r = self.client.post(url, {"username": "carlos", "password": "correcta"})
        self.assertEqual(r.status_code, 302)


class StaffTicketTests(BaseData):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user("carlos", password="x", email="c@p.dev")
        self.client.force_login(self.staff)

    def test_reabrir_limpia_fecha_de_cierre(self):
        url = reverse("ticket_detail", args=[self.t_ana.token])
        self.client.post(url, {"action": "update_status", "status_id": self.closed.pk})
        self.t_ana.refresh_from_db()
        self.assertIsNotNone(self.t_ana.closed_at)
        self.client.post(url, {"action": "update_status", "status_id": self.open.pk})
        self.t_ana.refresh_from_db()
        self.assertIsNone(self.t_ana.closed_at)

    def test_valor_invalido_no_rompe(self):
        url = reverse("ticket_detail", args=[self.t_ana.token])
        for malo in ["abc", "NaN", "Infinity", "-5", "999999999"]:
            r = self.client.post(url, {"action": "update_value", "assigned_value": malo}, follow=True)
            self.assertEqual(r.status_code, 200)
        self.t_ana.refresh_from_db()
        self.assertIsNone(self.t_ana.assigned_value)
        self.client.post(url, {"action": "update_value", "assigned_value": "25000"})
        self.t_ana.refresh_from_db()
        self.assertEqual(int(self.t_ana.assigned_value), 25000)

    def test_paginas_del_panel_cargan(self):
        for name, args in [
            ("dashboard", []), ("ticket_list", []), ("ticket_detail", [self.t_ana.token]),
            ("inventory_list", []), ("inventory_add", []),
            ("ticket_pdf", [self.t_ana.token]), ("ticket_image", [self.t_ana.token]),
        ]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200)

    def test_ticket_por_enlace_sigue_funcionando_sin_sesion(self):
        self.client.logout()
        r = self.client.get(reverse("portal_ticket", args=["vcchile", self.t_ana.token]))
        self.assertContains(r, "Ticket de Ana")

    def test_filtros_invalidos_no_dan_500(self):
        r = self.client.get(reverse("ticket_list"), {"company": "abc", "date_from": "no-es-fecha", "status": "x"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["tickets"].count(), 2)

    def test_lista_excel_y_pdf_usan_los_mismos_filtros(self):
        Ticket.objects.create(company=self.other_company, subject="De otra", description="x",
                              requester_name="X", requester_email="x@o.cl", status=self.open)
        params = {"company": str(self.company.pk)}
        r = self.client.get(reverse("ticket_list"), params)
        self.assertEqual(r.context["tickets"].count(), 2)
        with mock.patch("tickets.views._filter_tickets", wraps=__import__("tickets.views", fromlist=["x"])._filter_tickets) as spy:
            pdf = self.client.get(reverse("ticket_export_billing_pdf"), params)
            xls = self.client.get(reverse("ticket_export_excel"), params)
        self.assertEqual(spy.call_count, 2)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertIn("vc_chile", pdf["Content-Disposition"])
        self.assertEqual(xls.status_code, 200)


class EmailTests(BaseData):
    def test_respuesta_del_cliente_avisa_al_admin(self):
        with mock.patch("tickets.models.send_notification_email", return_value=True) as send:
            self.client.post(
                reverse("portal_ticket", args=["vcchile", self.t_ana.token]),
                {"message": "Sigue fallando"},
            )
        subjects = [c.args[0] for c in send.call_args_list]
        self.assertTrue(any("[Respuesta del cliente]" in s for s in subjects))
        self.assertEqual(TicketComment.objects.filter(ticket=self.t_ana).count(), 1)

    @override_settings(RESEND_API_KEY="", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_envio_sin_resend_usa_backend_django(self):
        self.assertTrue(send_notification_email("Hola", "cuerpo", ["a@b.cl"]))
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(RESEND_API_KEY="re_test")
    def test_error_de_resend_no_lanza_excepcion(self):
        with mock.patch("resend.Emails.send", side_effect=ConnectionError("bloqueado")):
            self.assertFalse(send_notification_email("Hola", "cuerpo", ["a@b.cl"]))

    def test_sin_destinatarios_no_envia(self):
        self.assertFalse(send_notification_email("Hola", "cuerpo", ["", None]))


# ─────────────────────────────────────────────────────────────
#  FASE 2: SLA, prioridad por impacto, eventos, respuestas guardadas
# ─────────────────────────────────────────────────────────────

from datetime import timedelta  # noqa: E402

from .models import CannedResponse, TicketEvent, TicketPriority  # noqa: E402


class Fase2Base(BaseData):
    def setUp(self):
        super().setUp()
        self.low = TicketPriority.objects.create(name="Baja", slug="low", order=1, sla_hours=72)
        self.medium = TicketPriority.objects.create(name="Media", slug="medium", order=2, sla_hours=24)
        self.high = TicketPriority.objects.create(name="Alta", slug="high", order=3, sla_hours=8)
        self.critical = TicketPriority.objects.create(name="Crítica", slug="critical", order=4, sla_hours=2)
        self.progress = TicketStatus.objects.create(name="En progreso", slug="in-progress", order=2)
        TicketStatus.objects.filter(slug="open").update(notify_client=False)
        self.open.refresh_from_db()
        self.staff = get_user_model().objects.create_user("carlos", password="x", email="c@p.dev",
                                                          first_name="Carlos", last_name="López")


class SlaTests(Fase2Base):
    def test_vencimiento_segun_prioridad(self):
        t = Ticket.objects.create(company=self.company, subject="s", description="d", requester_name="A",
                                  requester_email="a@a.cl", status=self.open, priority=self.high)
        self.assertEqual(t.sla_due_at, t.created_at + timedelta(hours=8))

    def test_sin_prioridad_no_hay_vencimiento(self):
        self.assertIsNone(self.t_ana.sla_due_at)
        self.assertEqual(self.t_ana.sla_info()["state"], "none")

    def test_estados_del_sla(self):
        t = Ticket.objects.create(company=self.company, subject="s", description="d", requester_name="A",
                                  requester_email="a@a.cl", status=self.open, priority=self.critical)
        self.assertEqual(t.sla_info(now=t.created_at + timedelta(minutes=30))["state"], "pending")
        self.assertEqual(t.sla_info(now=t.created_at + timedelta(minutes=30))["tone"], "soon")
        late = t.sla_info(now=t.created_at + timedelta(hours=3))
        self.assertEqual(late["state"], "overdue")
        self.assertEqual(late["label"], "Vencido hace 1 h")

    def test_respuesta_publica_cumple_sla_y_nota_interna_no(self):
        t = Ticket.objects.create(company=self.company, subject="s", description="d", requester_name="A",
                                  requester_email="a@a.cl", status=self.open, priority=self.high)
        TicketComment.objects.create(ticket=t, author_name="C", author_email="c@p.dev",
                                     is_staff=True, is_internal=True, message="nota")
        t.refresh_from_db()
        self.assertIsNone(t.first_response_at)
        TicketComment.objects.create(ticket=t, author_name="C", author_email="c@p.dev",
                                     is_staff=True, message="hola")
        t.refresh_from_db()
        self.assertIsNotNone(t.first_response_at)
        self.assertEqual(t.sla_info()["state"], "met")

    def test_respuesta_del_cliente_no_cuenta(self):
        TicketComment.objects.create(ticket=self.t_ana, author_name="Ana", author_email="ana@vc.cl",
                                     is_staff=False, message="¿novedades?")
        self.t_ana.refresh_from_db()
        self.assertIsNone(self.t_ana.first_response_at)

    def test_filtros_sla(self):
        now = timezone.now()
        vencido = Ticket.objects.create(company=self.company, subject="vencido", description="d",
                                        requester_name="A", requester_email="a@a.cl", status=self.open,
                                        priority=self.critical)
        Ticket.objects.filter(pk=vencido.pk).update(sla_due_at=now - timedelta(hours=1))
        respondido = Ticket.objects.create(company=self.company, subject="respondido", description="d",
                                           requester_name="A", requester_email="a@a.cl", status=self.open,
                                           priority=self.critical)
        Ticket.objects.filter(pk=respondido.pk).update(sla_due_at=now - timedelta(hours=1), first_response_at=now)
        cerrado = Ticket.objects.create(company=self.company, subject="cerrado", description="d",
                                        requester_name="A", requester_email="a@a.cl", status=self.closed,
                                        priority=self.critical)
        Ticket.objects.filter(pk=cerrado.pk).update(sla_due_at=now - timedelta(hours=1))

        self.client.force_login(self.staff)
        late = self.client.get(reverse("ticket_list"), {"sla": "late"}).context["tickets"]
        self.assertEqual([t.subject for t in late], ["vencido"])
        pending = {t.subject for t in self.client.get(reverse("ticket_list"), {"sla": "pending"}).context["tickets"]}
        self.assertIn("vencido", pending)
        self.assertNotIn("respondido", pending)
        self.assertNotIn("cerrado", pending)


class PortalImpactTests(Fase2Base):
    def crear(self, **extra):
        data = {"action": "create", "category": "hardware", "subject": "Impacto", "description": "d",
                "requester_name": "Pedro", "requester_email": "pedro@vc.cl"}
        data.update(extra)
        return self.client.post(reverse("portal_home", args=["vcchile"]), data)

    def test_prioridad_sugerida_por_impacto(self):
        self.crear(impact_work="no", impact_scope="me")
        t = Ticket.objects.get(subject="Impacto")
        self.assertEqual(t.priority, self.high)
        self.assertEqual(t.sla_due_at, t.created_at + timedelta(hours=8))
        self.assertTrue(TicketEvent.objects.filter(ticket=t, kind="created").exists())

    def test_toda_la_empresa_sin_trabajar_es_critica(self):
        self.crear(impact_work="no", impact_scope="all")
        self.assertEqual(Ticket.objects.get(subject="Impacto").priority, self.critical)

    def test_impacto_es_obligatorio(self):
        r = self.crear()
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Ticket.objects.filter(subject="Impacto").exists())
        self.assertIn("impact_work", r.context["create_form"].errors)

    def test_anonimo_no_ve_lista_de_usuarios(self):
        r = self.client.get(reverse("portal_home", args=["vcchile"]))
        self.assertNotContains(r, "jefe@vc.cl")
        self.assertNotContains(r, "Selecciona tu nombre")

    def test_anonimo_no_queda_vinculado_a_un_usuario(self):
        self.crear(impact_work="yes", impact_scope="me", requester_email="ana@vc.cl")
        self.assertIsNone(Ticket.objects.get(subject="Impacto").company_user)


class StaffWorkflowTests(Fase2Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.url = reverse("ticket_detail", args=[self.t_ana.token])
        mail.outbox = []

    def test_responder_y_marcar_resuelto_envia_un_solo_email(self):
        self.client.post(self.url, {"action": "comment", "mode": "reply", "message": "Listo, reinicié el equipo",
                                    "then_status": str(self.closed.pk)})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.status, self.closed)
        self.assertIsNotNone(self.t_ana.closed_at)
        self.assertIsNotNone(self.t_ana.first_response_at)
        to_client = [m for m in mail.outbox if "ana@vc.cl" in m.to]
        self.assertEqual(len(to_client), 1)
        self.assertIn("Listo, reinicié el equipo", to_client[0].body)
        self.assertIn("Resuelto", to_client[0].body)
        self.assertTrue(TicketEvent.objects.filter(ticket=self.t_ana, kind="status").exists())

    def test_nota_interna_no_envia_email(self):
        self.client.post(self.url, {"action": "comment", "mode": "note", "message": "diagnóstico"})
        self.assertEqual(mail.outbox, [])
        c = TicketComment.objects.get(ticket=self.t_ana)
        self.assertTrue(c.is_internal)

    def test_sin_modo_se_trata_como_respuesta(self):
        self.client.post(self.url, {"action": "comment", "message": "hola"})
        self.assertFalse(TicketComment.objects.get(ticket=self.t_ana).is_internal)

    def test_estado_que_no_avisa_no_manda_email(self):
        self.t_ana.status = self.progress
        self.t_ana.save()
        self.client.post(self.url, {"action": "update_status", "status_id": str(self.open.pk)})
        self.assertEqual(mail.outbox, [])
        self.client.post(self.url, {"action": "update_status", "status_id": str(self.progress.pk)})
        self.assertEqual(len(mail.outbox), 1)

    def test_mismo_estado_no_genera_evento_ni_email(self):
        self.client.post(self.url, {"action": "update_status", "status_id": str(self.open.pk)})
        self.assertEqual(mail.outbox, [])
        self.assertFalse(TicketEvent.objects.filter(ticket=self.t_ana, kind="status").exists())

    def test_cambiar_prioridad_recalcula_sla_y_registra(self):
        self.client.post(self.url, {"action": "update_priority", "priority_id": str(self.critical.pk)})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.sla_due_at, self.t_ana.created_at + timedelta(hours=2))
        ev = TicketEvent.objects.get(ticket=self.t_ana, kind="priority")
        self.assertIn("Crítica", ev.message)
        self.assertEqual(ev.actor, "Carlos López")

    def test_valor_y_facturacion_quedan_en_historial(self):
        self.client.post(self.url, {"action": "update_value", "assigned_value": "25000"})
        self.client.post(self.url, {"action": "toggle_billed"})
        kinds = list(TicketEvent.objects.filter(ticket=self.t_ana).values_list("kind", flat=True))
        self.assertEqual(kinds, ["value", "billed"])
        self.assertIn("$ 25.000", TicketEvent.objects.get(kind="value").message)

    def test_respuesta_guardada_cuenta_uso_y_reemplaza_variables(self):
        cr = CannedResponse.objects.create(title="Hola", body="Hola {nombre}, ticket {token} de {empresa}")
        r = self.client.get(self.url)
        body = r.context["canned_responses"][0]["body"]
        self.assertEqual(body, f"Hola Ana, ticket {self.t_ana.token} de VC Chile")
        self.client.post(self.url, {"action": "comment", "mode": "reply", "message": body, "canned_id": str(cr.pk)})
        cr.refresh_from_db()
        self.assertEqual(cr.times_used, 1)

    def test_detalle_muestra_historial(self):
        self.client.post(self.url, {"action": "update_priority", "priority_id": str(self.high.pk)})
        r = self.client.get(self.url)
        self.assertContains(r, "Prioridad: sin prioridad → Alta")


class AdminRulesTests(Fase2Base):
    def test_admin_respeta_aviso_por_estado_y_registra(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        admin_obj = site._registry[Ticket]
        request = RequestFactory().post("/")
        request.user = self.staff
        mail.outbox = []

        self.t_ana.status = self.closed
        admin_obj.save_model(request, self.t_ana, form=None, change=True)
        self.t_ana.refresh_from_db()
        self.assertIsNotNone(self.t_ana.closed_at)
        self.assertEqual(len(mail.outbox), 1)  # Resuelto avisa

        mail.outbox = []
        self.t_ana.status = self.open
        admin_obj.save_model(request, self.t_ana, form=None, change=True)
        self.t_ana.refresh_from_db()
        self.assertIsNone(self.t_ana.closed_at)  # reabierto
        self.assertEqual(mail.outbox, [])        # Abierto no avisa
        self.assertEqual(TicketEvent.objects.filter(ticket=self.t_ana, kind="status").count(), 2)


# ─────────────────────────────────────────────────────────────
#  FASE 3: diseño del panel (vistas, bandeja, acciones masivas)
# ─────────────────────────────────────────────────────────────

from .templatetags.ui import badge_colors, clp, contrast_ratio, _hex_to_rgb  # noqa: E402


class UiHelpersTests(TestCase):
    def test_etiquetas_siempre_legibles(self):
        for color in ["#F59E0B", "#10B981", "#3B82F6", "#8B5CF6", "#6B7280", "#EF4444", "#FFFF00", "#ffffff", "nope"]:
            with self.subTest(color=color):
                bg, fg = badge_colors(color)
                self.assertGreaterEqual(contrast_ratio(_hex_to_rgb(fg), _hex_to_rgb(bg)), 4.5)

    def test_clp(self):
        self.assertEqual(clp(25000), "$ 25.000")
        self.assertEqual(clp(None), "—")
        self.assertEqual(clp("1234567.6"), "$ 1.234.568")


class BandejaTests(Fase2Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        now = timezone.now()
        self.cerrado = Ticket.objects.create(company=self.company, subject="Ya resuelto", description="d",
                                             requester_name="A", requester_email="a@a.cl", status=self.closed,
                                             assigned_value=20000)
        self.urgente = Ticket.objects.create(company=self.company, subject="Urgente", description="d",
                                             requester_name="A", requester_email="a@a.cl", status=self.open,
                                             priority=self.critical)
        Ticket.objects.filter(pk=self.urgente.pk).update(sla_due_at=now - timedelta(minutes=5))
        self.respondido = Ticket.objects.create(company=self.company, subject="Respondido", description="d",
                                                requester_name="A", requester_email="a@a.cl", status=self.open,
                                                priority=self.critical)
        Ticket.objects.filter(pk=self.respondido.pk).update(sla_due_at=now - timedelta(hours=1), first_response_at=now)

    def subjects(self, **params):
        return [t.subject for t in self.client.get(reverse("ticket_list"), params).context["tickets"]]

    def test_por_defecto_abiertos_y_primero_lo_urgente(self):
        subjects = self.subjects()
        self.assertNotIn("Ya resuelto", subjects)
        self.assertEqual(subjects[0], "Urgente")
        self.assertEqual(subjects[-1], "Respondido")  # ya respondido va al final

    def test_vista_por_cobrar(self):
        self.assertEqual(self.subjects(view="unbilled"), ["Ya resuelto"])

    def test_estado_explicito_manda_sobre_la_vista(self):
        self.assertEqual(self.subjects(status=str(self.closed.pk)), ["Ya resuelto"])

    def test_vista_invalida_vuelve_a_abiertos(self):
        self.assertNotIn("Ya resuelto", self.subjects(view="hackeo"))

    def test_exportes_llevan_la_vista_efectiva(self):
        r = self.client.get(reverse("ticket_list"))
        self.assertContains(r, reverse("ticket_export_billing_pdf") + "?view=open")

    def test_paginacion(self):
        for i in range(55):
            Ticket.objects.create(company=self.company, subject=f"T{i}", description="d",
                                  requester_name="A", requester_email="a@a.cl", status=self.open)
        r = self.client.get(reverse("ticket_list"))
        self.assertEqual(len(r.context["tickets"]), 50)
        r2 = self.client.get(reverse("ticket_list"), {"page": 2})
        self.assertEqual(r2.context["page_obj"].number, 2)
        self.assertGreater(len(r2.context["tickets"]), 0)

    def test_detalle_muestra_la_lista_y_conserva_filtros_al_guardar(self):
        url = reverse("ticket_detail", args=[self.urgente.token]) + "?view=open&sla=late"
        r = self.client.get(url)
        self.assertEqual(r.context["filters"]["sla"], "late")
        self.assertContains(r, 'aria-current="true"')
        r = self.client.post(url, {"action": "update_priority", "priority_id": str(self.low.pk)})
        self.assertEqual(r["Location"], url)

    def test_contadores_de_la_barra_lateral(self):
        nav = self.client.get(reverse("dashboard")).context["nav"]
        self.assertEqual(nav["late"], 1)
        self.assertEqual(nav["unbilled"], 1)
        self.assertEqual(int(nav["unbilled_total"]), 20000)

    def test_inicio_carga_con_datos(self):
        r = self.client.get(reverse("dashboard"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context["weeks"]), 8)
        self.assertEqual(sum(w["count"] for w in r.context["weeks"]), Ticket.objects.count())
        self.assertTrue(any(a["ticket"] == self.urgente for a in r.context["attention"]))
        # La altura de las barras va al CSS: con es-cl un float saldría "40,0%" (inválido).
        self.assertNotContains(r, ",0%")
        self.assertEqual(r.context["axis_max"] % 2, 0)


class AccionesMasivasTests(Fase2Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        mail.outbox = []

    def test_cambiar_estado_avisando(self):
        r = self.client.post(reverse("ticket_bulk"), {
            "tokens": [self.t_ana.token, self.t_otro.token], "bulk_action": "status",
            "status_id": str(self.closed.pk), "notify": "1", "next": "/tickets/?view=open",
        })
        self.assertEqual(r["Location"], "/tickets/?view=open")
        self.assertEqual(Ticket.objects.filter(status=self.closed).count(), 2)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(TicketEvent.objects.filter(kind="status").count(), 2)

    def test_cambiar_estado_sin_avisar(self):
        self.client.post(reverse("ticket_bulk"), {
            "tokens": [self.t_ana.token], "bulk_action": "status", "status_id": str(self.closed.pk),
        })
        self.assertEqual(mail.outbox, [])

    def test_marcar_facturado(self):
        self.client.post(reverse("ticket_bulk"), {"tokens": [self.t_ana.token, self.t_otro.token], "bulk_action": "billed"})
        self.assertEqual(Ticket.objects.filter(is_billed=True).count(), 2)

    def test_next_externo_se_ignora(self):
        r = self.client.post(reverse("ticket_bulk"), {"tokens": [self.t_ana.token], "bulk_action": "billed",
                                                      "next": "https://evil.example.com/"})
        self.assertEqual(r["Location"], reverse("ticket_list"))

    def test_sin_seleccion(self):
        r = self.client.post(reverse("ticket_bulk"), {"bulk_action": "billed"}, follow=True)
        self.assertContains(r, "No marcaste ningún ticket")

    def test_requiere_login_y_post(self):
        self.client.logout()
        self.assertEqual(self.client.post(reverse("ticket_bulk"), {}).status_code, 302)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("ticket_bulk")).status_code, 405)


# ─────────────────────────────────────────────────────────────
#  FASE 4A: cobros, equipos, encuesta, automatizaciones, tablero
# ─────────────────────────────────────────────────────────────

from decimal import Decimal  # noqa: E402

from django.core.management import call_command  # noqa: E402

from .models import AppSettings, Cobro, Equipment  # noqa: E402
from .services import run_automations  # noqa: E402


class Fase4Base(Fase2Base):
    def setUp(self):
        super().setUp()
        self.waiting = TicketStatus.objects.create(name="Esperando Cliente", slug="waiting-client", order=3)
        self.cerrado = TicketStatus.objects.create(name="Cerrado", slug="closed", order=5,
                                                   is_closed_state=True, notify_client=False)
        mail.outbox = []

    def make_ticket(self, subject="T", company=None, status=None, value=None, **extra):
        t = Ticket.objects.create(
            company=company or self.company, subject=subject, description="d", requester_name="Ana",
            requester_email="ana@vc.cl", status=status or self.open, assigned_value=value, **extra,
        )
        if (status or self.open).is_closed_state:
            Ticket.objects.filter(pk=t.pk).update(closed_at=timezone.now())
            t.refresh_from_db()
        return t


class CobrosTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.a = self.make_ticket("A", status=self.closed, value=Decimal("30000"))
        self.b = self.make_ticket("B", status=self.closed, value=Decimal("15000"))
        self.sin_valor = self.make_ticket("Sin valor", status=self.closed)

    def emit(self, *tickets, company=None):
        return self.client.post(reverse("cobro_new"), {
            "company": str((company or self.company).pk), "period": "all",
            "tickets": [str(t.pk) for t in tickets],
        })

    def test_emitir_cobro(self):
        r = self.emit(self.a, self.b)
        cobro = Cobro.objects.get()
        self.assertRedirects(r, reverse("cobro_detail", args=[cobro.pk]))
        self.assertEqual(cobro.number, f"COB-{timezone.localdate().year}-001")
        self.assertEqual(cobro.total, Decimal("45000"))
        self.assertEqual(cobro.items.count(), 2)
        self.a.refresh_from_db()
        self.assertTrue(self.a.is_billed)
        self.assertEqual(self.a.cobro, cobro)
        self.assertTrue(TicketEvent.objects.filter(ticket=self.a, message__contains=cobro.number).exists())

    def test_numero_correlativo(self):
        self.emit(self.a)
        self.emit(self.b)
        self.assertEqual(sorted(Cobro.objects.values_list("number", flat=True)),
                         [f"COB-{timezone.localdate().year}-001", f"COB-{timezone.localdate().year}-002"])

    def test_un_ticket_no_entra_en_dos_cobros(self):
        self.emit(self.a)
        r = self.emit(self.a, self.b)
        self.assertEqual(Cobro.objects.count(), 1)
        self.assertContains(self.client.get(r.url) if r.status_code == 302 else r, "ya no se pueden cobrar", status_code=200)

    def test_sin_valor_no_entra(self):
        self.emit(self.sin_valor)
        self.assertFalse(Cobro.objects.exists())

    def test_ticket_de_otra_empresa_no_entra(self):
        otro = self.make_ticket("Otra", company=self.other_company, status=self.closed, value=Decimal("1000"))
        self.emit(self.a, otro)
        self.assertFalse(Cobro.objects.exists())

    def test_el_cobro_no_cambia_si_cambia_el_ticket(self):
        self.emit(self.a)
        Ticket.objects.filter(pk=self.a.pk).update(assigned_value=Decimal("99999"))
        self.assertEqual(Cobro.objects.get().items.get().value, Decimal("30000"))

    def test_anular_libera_los_tickets_y_no_reusa_el_numero(self):
        self.emit(self.a)
        cobro = Cobro.objects.get()
        self.client.post(reverse("cobro_action", args=[cobro.pk]), {"action": "void"})
        cobro.refresh_from_db()
        self.a.refresh_from_db()
        self.assertEqual(cobro.status, Cobro.STATUS_VOID)
        self.assertFalse(self.a.is_billed)
        self.assertIsNone(self.a.cobro)
        self.emit(self.a)
        self.assertTrue(Cobro.objects.filter(number__endswith="-002").exists())

    def test_pagar_y_anulado_no_se_paga(self):
        self.emit(self.a)
        cobro = Cobro.objects.get()
        self.client.post(reverse("cobro_action", args=[cobro.pk]), {"action": "pay"})
        cobro.refresh_from_db()
        self.assertEqual(cobro.status, Cobro.STATUS_PAID)
        self.assertIsNotNone(cobro.paid_at)
        self.client.post(reverse("cobro_action", args=[cobro.pk]), {"action": "void"})
        self.client.post(reverse("cobro_action", args=[cobro.pk]), {"action": "pay"})
        cobro.refresh_from_db()
        self.assertEqual(cobro.status, Cobro.STATUS_VOID)

    def test_pdf_y_vista_previa(self):
        self.emit(self.a)
        cobro = Cobro.objects.get()
        pdf = self.client.get(reverse("cobro_pdf", args=[cobro.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertIn(cobro.number, pdf["Content-Disposition"])
        preview = self.client.post(reverse("cobro_preview_pdf"), {
            "company": str(self.company.pk), "period": "all", "tickets": [str(self.b.pk)]})
        self.assertTrue(preview.content.startswith(b"%PDF"))
        self.assertEqual(Cobro.objects.count(), 1)  # la vista previa no emite

    def test_pantallas(self):
        self.emit(self.a)
        r = self.client.get(reverse("cobro_new"), {"company": self.company.pk})
        self.assertContains(r, "Sin valor")
        self.assertContains(r, "Asignar valor")
        self.assertEqual(r.context["selected_count"], 1)  # solo B queda por cobrar con valor
        r = self.client.get(reverse("cobros_list"), {"estado": "pending"})
        self.assertContains(r, Cobro.objects.get().number)
        self.assertEqual(self.client.get(reverse("cobro_detail", args=[Cobro.objects.get().pk])).status_code, 200)

    def test_facturado_manual_no_toca_tickets_de_un_cobro(self):
        self.emit(self.a)
        self.client.post(reverse("ticket_detail", args=[self.a.token]), {"action": "toggle_billed"})
        self.client.post(reverse("ticket_bulk"), {"tokens": [self.a.token], "bulk_action": "unbilled"})
        self.a.refresh_from_db()
        self.assertTrue(self.a.is_billed)

    def test_requiere_login(self):
        self.client.logout()
        for name in ("cobros_list", "cobro_new"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)


class EquipoTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.nb = Equipment.objects.create(company=self.company, assigned_to=self.ana, device_type="laptop",
                                           brand="HP", model="ProBook", serial_number="SN1", year=2021)
        self.server = Equipment.objects.create(company=self.company, device_type="server",
                                               brand="Dell", model="T150", serial_number="SN2", year=2023)
        self.ajeno = Equipment.objects.create(company=self.other_company, device_type="laptop",
                                              brand="X", model="Y", serial_number="SN3", year=2020)

    def test_asociar_equipo_desde_el_detalle(self):
        url = reverse("ticket_detail", args=[self.t_ana.token])
        self.client.post(url, {"action": "update_equipment", "equipment_id": str(self.nb.pk)})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.equipment, self.nb)
        self.client.post(url, {"action": "update_equipment", "equipment_id": str(self.ajeno.pk)})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.equipment, self.nb)  # el de otra empresa se rechaza
        self.client.post(url, {"action": "update_equipment", "equipment_id": ""})
        self.t_ana.refresh_from_db()
        self.assertIsNone(self.t_ana.equipment)

    def test_patron_con_tres_tickets_en_60_dias(self):
        for i in range(3):
            self.make_ticket(f"Falla {i}", equipment=self.nb)
        t = Ticket.objects.filter(equipment=self.nb).first()
        r = self.client.get(reverse("ticket_detail", args=[t.token]))
        self.assertEqual(r.context["equipment_insight"]["count"], 3)
        r = self.client.get(reverse("inventory_detail", args=[self.nb.pk]))
        self.assertTrue(r.context["pattern"])
        self.assertContains(r, "Falla 0")

    def test_portal_ofrece_equipos_segun_el_rol(self):
        form_cls = __import__("tickets.forms", fromlist=["x"]).TicketPublicForm
        self.assertEqual(list(form_cls(company=self.company, portal_user=self.ana).fields["equipment"].queryset), [self.nb])
        self.assertEqual(set(form_cls(company=self.company, portal_user=self.jefe).fields["equipment"].queryset),
                         {self.nb, self.server})
        self.assertFalse(form_cls(company=self.company).show_equipment)

    def test_portal_guarda_el_equipo(self):
        self.portal_login("ana@vc.cl", "clave-ana")
        self.client.post(reverse("portal_home", args=[self.company.slug]), {
            "action": "create", "category": "hardware", "impact_work": "no", "impact_scope": "me",
            "subject": "No enciende", "description": "d", "equipment": str(self.nb.pk),
        })
        self.assertEqual(Ticket.objects.get(subject="No enciende").equipment, self.nb)


class CsatTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.portal_url = reverse("portal_ticket", args=[self.company.slug, self.t_ana.token])

    def resolve(self):
        self.client.force_login(self.staff)
        self.client.post(reverse("ticket_detail", args=[self.t_ana.token]),
                         {"action": "update_status", "status_id": str(self.closed.pk)})
        self.client.logout()
        self.t_ana.refresh_from_db()

    def test_email_de_resuelto_pregunta(self):
        self.resolve()
        self.assertIn("¿Quedó solucionado?", mail.outbox[-1].body)
        self.assertIn("solucionado=si", mail.outbox[-1].body)
        self.assertContains(self.client.get(self.portal_url), "Sí, quedó solucionado")

    def test_si_cierra_el_ticket(self):
        self.resolve()
        self.client.post(self.portal_url, {"action": "csat", "answer": "yes"})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.csat_rating, "yes")
        self.assertEqual(self.t_ana.status, self.cerrado)
        r = self.client.post(self.portal_url, {"action": "csat", "answer": "no"}, follow=True)
        self.assertContains(r, "ya no está esperando")  # no se responde dos veces

    def test_no_reabre_guarda_comentario_y_avisa(self):
        self.resolve()
        mail.outbox = []
        self.client.post(self.portal_url, {"action": "csat", "answer": "no", "comment": "Sigue sin imprimir"})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.status, self.open)
        self.assertIsNone(self.t_ana.closed_at)
        self.assertTrue(TicketComment.objects.filter(ticket=self.t_ana, message="Sigue sin imprimir").exists())
        self.assertIn("No quedó solucionado", mail.outbox[0].subject)
        self.resolve()  # al resolverse de nuevo se vuelve a preguntar
        self.assertEqual(self.t_ana.csat_rating, "")
        self.assertTrue(self.t_ana.asks_csat())

    def test_desactivada(self):
        AppSettings.objects.update_or_create(pk=1, defaults={"csat_enabled": False})
        self.resolve()
        self.assertNotIn("¿Quedó solucionado?", mail.outbox[-1].body)
        self.client.post(self.portal_url, {"action": "csat", "answer": "yes"})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.csat_rating, "")


class RespuestaDelClienteTests(Fase4Base):
    def reply(self, ticket):
        self.client.post(reverse("portal_ticket", args=[self.company.slug, ticket.token]), {"message": "Hola"})
        ticket.refresh_from_db()

    def test_esperando_pasa_a_en_progreso(self):
        t = self.make_ticket(status=self.waiting)
        self.reply(t)
        self.assertEqual(t.status, self.progress)

    def test_resuelto_se_reabre(self):
        t = self.make_ticket(status=self.closed)
        self.reply(t)
        self.assertEqual(t.status, self.open)

    def test_cerrado_no_se_reabre(self):
        t = self.make_ticket(status=self.cerrado)
        self.reply(t)
        self.assertEqual(t.status, self.cerrado)
        self.assertEqual(len(mail.outbox), 1)  # soporte igual recibe el aviso


class AutomatizacionesTests(Fase4Base):
    def test_cierra_resueltos_viejos(self):
        viejo = self.make_ticket("Viejo", status=self.closed)
        nuevo = self.make_ticket("Nuevo", status=self.closed)
        Ticket.objects.filter(pk=viejo.pk).update(status_changed_at=timezone.now() - timedelta(days=6))
        Ticket.objects.filter(pk=nuevo.pk).update(status_changed_at=timezone.now() - timedelta(days=2))
        summary = run_automations(force=True)
        self.assertEqual(summary["closed"], 1)
        viejo.refresh_from_db(); nuevo.refresh_from_db()
        self.assertEqual(viejo.status, self.cerrado)
        self.assertEqual(nuevo.status, self.closed)

    def test_corre_como_maximo_una_vez_por_hora(self):
        self.assertIsNotNone(run_automations())
        self.assertIsNone(run_automations())
        self.assertIsNotNone(run_automations(now=timezone.now() + timedelta(hours=2)))

    def test_aviso_de_sla_una_sola_vez(self):
        t = self.make_ticket("Urgente", priority=self.critical)
        Ticket.objects.filter(pk=t.pk).update(sla_due_at=timezone.now() - timedelta(minutes=10))
        run_automations(force=True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Fuera de SLA", mail.outbox[0].subject)
        run_automations(force=True)
        self.assertEqual(len(mail.outbox), 1)

    def test_recordatorio_al_cliente(self):
        AppSettings.objects.update_or_create(pk=1, defaults={"reminder_enabled": True, "reminder_days": 3})
        t = self.make_ticket("Esperando", status=self.waiting)
        Ticket.objects.filter(pk=t.pk).update(status_changed_at=timezone.now() - timedelta(days=4))
        run_automations(force=True)
        self.assertEqual([m.to for m in mail.outbox], [["ana@vc.cl"]])
        run_automations(force=True)
        self.assertEqual(len(mail.outbox), 1)

    def test_comando(self):
        viejo = self.make_ticket("Viejo", status=self.closed)
        Ticket.objects.filter(pk=viejo.pk).update(status_changed_at=timezone.now() - timedelta(days=30))
        call_command("automatizaciones", stdout=__import__("io").StringIO())
        viejo.refresh_from_db()
        self.assertEqual(viejo.status, self.cerrado)


class TableroTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def test_columnas(self):
        self.make_ticket("Por cobrar", status=self.closed, value=Decimal("1000"))
        r = self.client.get(reverse("ticket_board"))
        cols = r.context["columns"]
        self.assertEqual([c["status"].slug for c in cols[:-1]], ["open", "in-progress", "waiting-client"])
        self.assertTrue(cols[-1]["is_resolved"])
        self.assertEqual([t.subject for t in cols[-1]["cards"]], ["Por cobrar"])

    def test_mover_por_ajax_avisa_si_corresponde(self):
        r = self.client.post(reverse("ticket_move", args=[self.t_ana.token]), {"status_id": str(self.progress.pk)},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.json()["ok"], True)
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.status, self.progress)
        self.assertEqual(len(mail.outbox), 1)  # "En progreso" avisa

    def test_mover_sin_js_vuelve_al_tablero(self):
        r = self.client.post(reverse("ticket_move", args=[self.t_ana.token]),
                             {"status_id": str(self.waiting.pk), "next": "/tickets/tablero/?company=1"})
        self.assertEqual(r["Location"], "/tickets/tablero/?company=1")


class BusquedaRapidaTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def test_busca_tickets_empresas_y_equipos(self):
        Equipment.objects.create(company=self.company, device_type="laptop", brand="Lenovo", model="E14",
                                 serial_number="VC-LEN-1", year=2024)
        types = lambda q: [r["type"] for r in self.client.get(reverse("quick_search"), {"q": q}).json()["results"]]
        self.assertIn("Ticket", types(self.t_ana.token[:6]))
        self.assertIn("Empresa", types("VC Ch"))
        self.assertIn("Equipo", types("lenovo"))
        self.assertEqual(types("a"), [])  # muy corto

    def test_requiere_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("quick_search"), {"q": "ana"}).status_code, 302)


class ConfiguracionEmpresasTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def test_cambiar_sla_recalcula_los_abiertos(self):
        t = self.make_ticket("Alta", priority=self.high)
        self.client.post(reverse("app_settings"), {"section": "sla", f"sla_{self.high.pk}": "4",
                                                   f"sla_{self.low.pk}": "72", f"sla_{self.medium.pk}": "24",
                                                   f"sla_{self.critical.pk}": "2"})
        t.refresh_from_db()
        self.assertEqual(t.sla_due_at, t.created_at + timedelta(hours=4))

    def test_estados_y_automatizaciones(self):
        self.client.post(reverse("app_settings"), {"section": "states", f"notify_{self.open.pk}": "1"})
        self.open.refresh_from_db()
        self.assertTrue(self.open.notify_client)
        self.client.post(reverse("app_settings"), {"section": "automations", "autoclose_enabled": "1",
                                                   "autoclose_days": "9", "reminder_days": "abc"})
        config = AppSettings.load()
        self.assertEqual((config.csat_enabled, config.autoclose_days, config.reminder_days), (False, 9, 3))

    def test_respuestas_guardadas(self):
        url = reverse("app_settings")
        self.client.post(url, {"section": "canned", "op": "create", "title": "Hola", "body": "Hola {nombre}"})
        c = CannedResponse.objects.get(title="Hola")
        self.client.post(url, {"section": "canned", "op": "update", "id": str(c.pk), "title": "Hola 2",
                               "body": "x", "is_active": "1"})
        c.refresh_from_db()
        self.assertEqual(c.title, "Hola 2")
        self.client.post(url, {"section": "canned", "op": ["update", "delete"], "id": str(c.pk), "title": "t", "body": "b"})
        self.assertFalse(CannedResponse.objects.filter(pk=c.pk).exists())

    def test_empresas(self):
        r = self.client.get(reverse("company_list"), {"c": self.company.pk})
        self.assertEqual(r.context["company"], self.company)
        self.assertContains(r, f"/portal/{self.company.slug}/")
        self.assertContains(r, "Jefatura")
        self.assertEqual(r.context["detail"]["open"], 2)


# ─────────────────────────────────────────────────────────────
#  FASE 4B: portal del cliente y acceso
# ─────────────────────────────────────────────────────────────

import re  # noqa: E402

from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402

from . import portal_auth  # noqa: E402
from .models import TicketAttachment  # noqa: E402
from .views_portal import client_progress  # noqa: E402


class PortalAccesoTests(Fase4Base):
    def test_enlace_para_entrar_sirve_una_vez(self):
        url = reverse("portal_login", args=["vcchile"])
        r = self.client.post(url, {"mode": "link", "email": "ana@vc.cl"})
        self.assertContains(r, "Revisa tu email")
        self.assertEqual(len(mail.outbox), 1)
        link = "/" + re.search(r"https?://[^/]+/(\S+)", mail.outbox[0].body).group(1)
        r = self.client.get(link)
        self.assertContains(r, "Entrar al portal")
        self.assertNotIn("portal_user_vcchile", self.client.session)  # abrir el enlace no basta
        r = self.client.post(link)
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]), fetch_redirect_response=False)
        self.assertIn("portal_user_vcchile", self.client.session)
        self.client.get(reverse("portal_logout", args=["vcchile"]))
        r = self.client.post(link)
        self.assertContains(r, "Este enlace ya no sirve")
        self.assertNotIn("portal_user_vcchile", self.client.session)

    def test_email_desconocido_misma_respuesta_y_sin_email(self):
        r = self.client.post(reverse("portal_login", args=["vcchile"]), {"mode": "link", "email": "nadie@vc.cl"})
        self.assertContains(r, "Revisa tu email")
        self.assertEqual(mail.outbox, [])

    def test_limite_de_enlaces_por_email(self):
        for _ in range(5):
            self.client.post(reverse("portal_login", args=["vcchile"]), {"mode": "link", "email": "ana@vc.cl"})
        self.assertEqual(len(mail.outbox), portal_auth.EMAIL_REQUEST_LIMIT)

    def test_enlace_vencido_o_de_otra_empresa(self):
        token = portal_auth.make_token(self.ana, portal_auth.LOGIN_SALT)
        self.assertIsNone(portal_auth.read_token(token, portal_auth.LOGIN_SALT, -1, self.company))
        self.assertIsNone(portal_auth.read_token(token, portal_auth.LOGIN_SALT, 60, self.other_company))
        self.assertIsNone(portal_auth.read_token(token, portal_auth.PASSWORD_SALT, 60, self.company))
        self.assertEqual(portal_auth.read_token(token, portal_auth.LOGIN_SALT, 60, self.company), self.ana)

    def test_invitacion_desde_el_panel_y_crear_contrasena(self):
        nuevo = CompanyUser.objects.create(company=self.company, name="Camila Fuentes", email="camila@vc.cl")
        self.client.force_login(self.staff)
        r = self.client.post(reverse("company_user_access", args=[nuevo.pk]))
        self.assertRedirects(r, reverse("company_list") + f"?c={self.company.pk}", fetch_redirect_response=False)
        nuevo.refresh_from_db()
        self.assertIsNotNone(nuevo.invited_at)
        self.assertEqual(nuevo.portal_access, "invited")
        self.assertIn("Crea tu contraseña", mail.outbox[0].body)
        self.client.logout()
        link = "/" + re.search(r"https?://[^/]+/(\S+)", mail.outbox[0].body).group(1)
        self.assertContains(self.client.get(link), "Crea tu contraseña")
        r = self.client.post(link, {"password1": "una-clave-larga-9", "password2": "otra-cosa"})
        self.assertContains(r, "no coinciden")
        r = self.client.post(link, {"password1": "una-clave-larga-9", "password2": "una-clave-larga-9"})
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]), fetch_redirect_response=False)
        nuevo.refresh_from_db()
        self.assertTrue(nuevo.check_portal_password("una-clave-larga-9"))
        self.assertEqual(nuevo.portal_access, "active")
        self.assertContains(self.client.post(link, {"password1": "x" * 12, "password2": "x" * 12}), "ya no sirve")

    def test_recuperar_contrasena(self):
        r = self.client.post(reverse("portal_password_reset", args=["vcchile"]), {"email": "ANA@vc.cl"})
        self.assertContains(r, "te llegará un enlace")
        self.assertIn("contraseña nueva", mail.outbox[0].body)
        self.client.post(reverse("portal_password_reset", args=["vcchile"]), {"email": "nadie@vc.cl"})
        self.assertEqual(len(mail.outbox), 1)


class PortalRediseñoTests(Fase4Base):
    def test_progreso_en_palabras_del_cliente(self):
        self.assertEqual(client_progress(self.t_ana)["key"], "received")
        t = self.make_ticket(status=self.waiting)
        self.assertTrue(client_progress(t)["waiting"])
        resuelto = self.make_ticket(status=self.closed)
        p = client_progress(resuelto)
        self.assertEqual((p["key"], p["asks_csat"]), ("resolved", True))
        self.assertEqual(sum(s["done"] for s in p["steps"]), 4)

    def test_mis_tickets_y_encuesta_desde_el_inicio(self):
        resuelto = self.make_ticket("Impresora", status=self.closed, company_user=self.ana)
        self.portal_login("ana@vc.cl", "clave-ana")
        home = reverse("portal_home", args=["vcchile"])
        r = self.client.get(home)
        self.assertContains(r, "Hola, Ana")
        self.assertContains(r, "Sí, todo bien")
        r = self.client.post(reverse("portal_ticket", args=["vcchile", resuelto.token]),
                             {"action": "csat", "answer": "yes", "next": home})
        self.assertRedirects(r, home, fetch_redirect_response=False)
        resuelto.refresh_from_db()
        self.assertEqual(resuelto.status, self.cerrado)

    def test_cliente_cierra_su_ticket(self):
        url = reverse("portal_ticket", args=["vcchile", self.t_ana.token])
        self.client.post(url, {"action": "close"})
        self.t_ana.refresh_from_db()
        self.assertEqual(self.t_ana.status, self.cerrado)
        self.assertTrue(TicketEvent.objects.filter(ticket=self.t_ana, message__contains="Cerrado por el cliente").exists())

    def test_respuesta_con_adjunto(self):
        url = reverse("portal_ticket", args=["vcchile", self.t_ana.token])
        self.client.post(url, {"message": "Adjunto captura",
                               "attachments": SimpleUploadedFile("captura.png", b"x", content_type="image/png")})
        self.assertTrue(TicketAttachment.objects.filter(ticket=self.t_ana, original_name="captura.png").exists())
        r = self.client.post(url, {"message": "Ejecutable",
                                   "attachments": SimpleUploadedFile("virus.exe", b"x")})
        self.assertContains(r, "no es un tipo de archivo permitido")
        self.assertFalse(TicketComment.objects.filter(message="Ejecutable").exists())

    def test_cobros_en_el_portal_solo_para_jefatura(self):
        t = self.make_ticket("Cobrable", status=self.closed, value=Decimal("1000"))
        from .services import emit_cobro, void_cobro
        cobro = emit_cobro(self.company, [t.pk], "Carlos")
        pdf_url = reverse("portal_cobro_pdf", args=["vcchile", cobro.pk])
        self.portal_login("ana@vc.cl", "clave-ana")
        self.assertEqual(self.client.get(pdf_url).status_code, 302)
        self.client.get(reverse("portal_logout", args=["vcchile"]))
        self.portal_login("jefe@vc.cl", "clave-jefe")
        self.assertContains(self.client.get(reverse("portal_company", args=["vcchile"])), cobro.period_label)
        self.assertTrue(self.client.get(pdf_url).content.startswith(b"%PDF"))
        otro = Cobro.objects.create(number="COB-X-1", company=self.other_company, period_label="x")
        self.assertEqual(self.client.get(reverse("portal_cobro_pdf", args=["vcchile", otro.pk])).status_code, 404)
        void_cobro(cobro, "Carlos")
        self.assertEqual(self.client.get(pdf_url).status_code, 404)

    def test_inventario_en_tarjetas_con_filtro(self):
        Equipment.objects.create(company=self.company, assigned_to=self.jefe, device_type="laptop",
                                 brand="HP", model="ProBook", serial_number="A1", year=2021)
        Equipment.objects.create(company=self.company, device_type="printer",
                                 brand="Brother", model="HL", serial_number="A2", year=2020)
        self.portal_login("jefe@vc.cl", "clave-jefe")
        r = self.client.get(reverse("portal_inventory", args=["vcchile"]), {"tipo": "printer"})
        self.assertContains(r, "Brother HL")
        self.assertNotContains(r, "HP ProBook")
        r = self.client.get(reverse("portal_inventory", args=["vcchile"]))
        self.assertContains(r, "Mi equipo")
        self.assertContains(r, "Reportar un problema")


class UsuariosEnEmpresasTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.url = reverse("company_user_create", args=[self.company.pk])

    def test_agregar_usuario_e_invitar(self):
        r = self.client.post(self.url, {"nuevo-name": "Camila Fuentes", "nuevo-email": "Camila@VC.cl",
                                        "nuevo-position": "Finanzas", "nuevo-invite": "on"})
        self.assertRedirects(r, reverse("company_list") + f"?c={self.company.pk}#usuarios", fetch_redirect_response=False)
        u = CompanyUser.objects.get(email="camila@vc.cl")
        self.assertEqual((u.company, u.is_active, u.is_manager), (self.company, True, False))
        self.assertEqual(u.portal_access, "invited")
        self.assertIn("Crea tu contraseña", mail.outbox[0].body)

    def test_agregar_sin_invitar(self):
        self.client.post(self.url, {"nuevo-name": "Bodega", "nuevo-email": "bodega@vc.cl", "nuevo-is_manager": "on"})
        u = CompanyUser.objects.get(email="bodega@vc.cl")
        self.assertTrue(u.is_manager)
        self.assertEqual(mail.outbox, [])

    def test_email_repetido_muestra_el_error_en_la_misma_pagina(self):
        r = self.client.post(self.url, {"nuevo-name": "Otra Ana", "nuevo-email": "ANA@vc.cl"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Ya hay un usuario con ese email")
        self.assertContains(r, 'value="Otra Ana"')  # no se pierde lo escrito
        self.assertEqual(CompanyUser.objects.filter(email__iexact="ana@vc.cl").count(), 1)
        # El mismo email sí puede existir en otra empresa
        self.client.post(reverse("company_user_create", args=[self.other_company.pk]),
                         {"nuevo-name": "Ana", "nuevo-email": "ana@vc.cl"})
        self.assertTrue(CompanyUser.objects.filter(company=self.other_company, email="ana@vc.cl").exists())

    def test_editar_y_desactivar(self):
        url = reverse("company_user_update", args=[self.company.pk, self.ana.pk])
        p = f"u{self.ana.pk}"
        self.client.post(url, {f"{p}-name": "Ana María", f"{p}-email": "ana@vc.cl", f"{p}-position": "Contabilidad"})
        self.ana.refresh_from_db()
        self.assertEqual((self.ana.name, self.ana.position, self.ana.is_active), ("Ana María", "Contabilidad", False))
        self.assertTrue(self.ana.check_portal_password("clave-ana"))  # la contraseña no se toca

    def test_no_edita_usuarios_de_otra_empresa(self):
        url = reverse("company_user_update", args=[self.other_company.pk, self.ana.pk])
        self.assertEqual(self.client.post(url, {}).status_code, 404)

    def test_pagina_abre_el_formulario_sin_ir_al_admin(self):
        r = self.client.get(reverse("company_list"), {"c": self.company.pk, "nuevo": "1"})
        self.assertContains(r, 'id="nuevo-usuario"')
        self.assertNotContains(r, "admin/tickets/companyuser")
        self.client.logout()
        self.assertEqual(self.client.post(self.url, {}).status_code, 302)


class MarcaSolvoTests(Fase4Base):
    def test_nombre_logo_y_favicon(self):
        self.client.force_login(self.staff)
        r = self.client.get(reverse("dashboard"))
        self.assertContains(r, "<title>Inicio — Solvo</title>", html=False)
        self.assertContains(r, 'aria-label="Solvo"')
        self.assertContains(r, "img/solvo-favicon.svg")
        self.assertNotContains(r, "SoporteApp")
        self.assertTrue(self.client.get("/favicon.ico")["Location"].endswith("img/favicon-32.png"))

    def test_firma_de_los_emails(self):
        self.t_ana.send_status_update_email("En progreso")
        self.assertTrue(mail.outbox[-1].body.endswith("Enviado con Solvo"))


# ─────────────────────────────────────────────────────────────
#  PDF de cobro estilo B, IVA por cobro y datos del emisor
# ─────────────────────────────────────────────────────────────

import io  # noqa: E402

from django.core.exceptions import ValidationError  # noqa: E402

from .exports import _chunks, generate_ticket_pdf, render_cobro_pdf  # noqa: E402
from .models import CobroItem  # noqa: E402
from .rut import clean_rut  # noqa: E402
from .services import emit_cobro, iva_for  # noqa: E402


def pdf_text(content):
    """Texto y número de páginas del PDF; None si pypdf no está instalado (solo se usa en tests)."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None, None
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() for page in reader.pages), len(reader.pages)


class CobroPdfIvaTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.a = self.make_ticket("Teclado no responde", status=self.closed, value=Decimal("30000"))
        self.b = self.make_ticket("Impresora sin red", status=self.closed, value=Decimal("15000"))
        config = AppSettings.load()
        config.issuer_rut = "76.086.428-5"
        config.bank_name = "Banco de Chile"
        config.bank_account_number = "00-123-45678-09"
        config.save()
        self.company.rut = "77.123.456-9"
        self.company.save()

    def emit(self, *tickets, add_iva=False):
        data = {"company": str(self.company.pk), "period": "all", "tickets": [str(t.pk) for t in tickets]}
        if add_iva:
            data["add_iva"] = "1"
        return self.client.post(reverse("cobro_new"), data)

    def assertPdf(self, content, *needles, absent=()):
        self.assertTrue(content.startswith(b"%PDF"))
        text, _ = pdf_text(content)
        if text is None:
            return
        for needle in needles:
            self.assertIn(needle, text)
        for needle in absent:
            self.assertNotIn(needle, text)

    # ── RUT ──────────────────────────────────────────────────
    def test_rut_se_valida_y_se_formatea(self):
        self.assertEqual(clean_rut("760864285"), "76.086.428-5")
        self.assertEqual(clean_rut(" 76086428-5 "), "76.086.428-5")
        self.assertEqual(clean_rut("10000013-k"), "10.000.013-K")
        self.assertEqual(clean_rut(""), "")
        with self.assertRaises(ValidationError):
            clean_rut("76.086.428-4")  # dígito verificador incorrecto
        with self.assertRaises(ValidationError):
            clean_rut("hola")
        company = Company(name="X", slug="x", contact_email="x@x.cl", rut="771234569")
        company.full_clean()
        self.assertEqual(company.rut, "77.123.456-9")

    # ── IVA ──────────────────────────────────────────────────
    def test_iva_redondea_al_peso(self):
        self.assertEqual(iva_for(Decimal("10005")), Decimal("1901"))  # 1900,95
        self.assertEqual(iva_for(Decimal("45000")), Decimal("8550"))

    def test_emitir_sin_iva_por_defecto(self):
        self.emit(self.a, self.b)
        cobro = Cobro.objects.get()
        self.assertEqual((cobro.iva_rate, cobro.iva_amount, cobro.total), (0, 0, Decimal("45000")))
        self.assertEqual(cobro.due_date, timezone.localdate() + timedelta(days=15))

    def test_emitir_con_iva(self):
        self.emit(self.a, self.b, add_iva=True)
        cobro = Cobro.objects.get()
        self.assertEqual(cobro.iva_rate, 19)
        self.assertEqual(cobro.subtotal, Decimal("45000"))
        self.assertEqual(cobro.iva_amount, Decimal("8550"))
        self.assertEqual(cobro.total, Decimal("53550"))
        r = self.client.get(reverse("cobro_detail", args=[cobro.pk]))
        self.assertContains(r, "IVA 19%")
        self.assertContains(r, "$ 53.550")
        self.assertContains(r, "Quitar IVA")

    def test_agregar_y_quitar_iva_a_un_cobro_pendiente(self):
        self.emit(self.a, self.b)
        cobro = Cobro.objects.get()
        url = reverse("cobro_action", args=[cobro.pk])
        self.client.post(url, {"action": "iva_on"})
        cobro.refresh_from_db()
        self.assertEqual((cobro.iva_rate, cobro.total), (19, Decimal("53550")))
        self.client.post(url, {"action": "iva_off"})
        cobro.refresh_from_db()
        self.assertEqual((cobro.iva_rate, cobro.iva_amount, cobro.total), (0, 0, Decimal("45000")))
        # pagado: ya no se toca
        self.client.post(url, {"action": "pay"})
        self.client.post(url, {"action": "iva_on"})
        cobro.refresh_from_db()
        self.assertEqual(cobro.total, Decimal("45000"))

    def test_sin_dias_de_pago_no_hay_vencimiento(self):
        config = AppSettings.load()
        config.payment_days = 0
        config.save()
        cobro = emit_cobro(self.company, [self.a.pk], "carlos")
        self.assertIsNone(cobro.due_date)

    def test_formulario_de_emision_muestra_iva_y_aviso_de_datos_de_pago(self):
        r = self.client.get(reverse("cobro_new"), {"company": self.company.pk})
        self.assertContains(r, 'name="add_iva"')
        self.assertNotContains(r, "saldrá sin datos para transferencia")
        AppSettings.objects.update(bank_account_number="")
        r = self.client.get(reverse("cobro_new"), {"company": self.company.pk})
        self.assertContains(r, "saldrá sin datos para transferencia")

    # ── PDF ──────────────────────────────────────────────────
    def test_pdf_de_cobro_pendiente_con_iva(self):
        self.emit(self.a, self.b, add_iva=True)
        cobro = Cobro.objects.get()
        pdf = self.client.get(reverse("cobro_pdf", args=[cobro.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertPdf(pdf.content, "Cobro de soporte", cobro.number, "Pendiente de pago", "Subtotal neto",
                       "IVA 19%", "$ 53.550", "RUT 77.123.456-9", "RUT 76.086.428-5",
                       "Datos para transferencia", "00-123-45678-09", "Página 1 de 1")

    def test_pdf_pagado_y_anulado(self):
        self.emit(self.a)
        cobro = Cobro.objects.get()
        url = reverse("cobro_action", args=[cobro.pk])
        self.client.post(url, {"action": "pay"})
        pdf = self.client.get(reverse("cobro_pdf", args=[cobro.pk]))
        self.assertPdf(pdf.content, "Pagado", "Pago recibido", absent=["Datos para transferencia"])
        self.client.post(url, {"action": "unpay"})
        self.client.post(url, {"action": "void"})
        pdf = self.client.get(reverse("cobro_pdf", args=[cobro.pk]))
        self.assertPdf(pdf.content, "Anulado", "no debe pagarse", absent=["Datos para transferencia"])

    def test_pdf_sin_cuenta_no_muestra_datos_de_pago(self):
        AppSettings.objects.update(bank_account_number="")
        cobro = emit_cobro(self.company, [self.a.pk], "carlos")
        self.assertPdf(render_cobro_pdf(cobro).read(), "Cobro de soporte", absent=["Datos para transferencia"])

    def test_pdf_largo_repite_encabezado_en_cada_pagina(self):
        cobro = emit_cobro(self.company, [self.a.pk], "carlos")
        CobroItem.objects.bulk_create([
            CobroItem(cobro=cobro, token=f"TK{n:010d}", subject=f"Ticket de prueba {n}", category="software",
                      requester="Ana", closed_at=timezone.now(), value=Decimal("1000"))
            for n in range(60)
        ])
        content = render_cobro_pdf(cobro).read()
        text, pages = pdf_text(content)
        self.assertTrue(content.startswith(b"%PDF"))
        if text is not None:
            self.assertGreater(pages, 1)
            self.assertIn(f"Página 2 de {pages}", text)
            self.assertIn(f"Cobro de soporte · {cobro.number}", text)  # encabezado reducido

    def test_vista_previa_con_iva(self):
        r = self.client.post(reverse("cobro_preview_pdf"), {
            "company": str(self.company.pk), "period": "all", "tickets": [str(self.a.pk)], "add_iva": "1",
        })
        self.assertPdf(r.content, "Borrador", "IVA 19%", "$ 35.700")
        self.assertFalse(Cobro.objects.exists())

    def test_portal_descarga_el_mismo_pdf(self):
        cobro = emit_cobro(self.company, [self.a.pk], "carlos", add_iva=True)
        self.portal_login("jefe@vc.cl", "clave-jefe")
        r = self.client.get(reverse("portal_cobro_pdf", args=["vcchile", cobro.pk]))
        self.assertPdf(r.content, cobro.number, "IVA 19%")
        page = self.client.get(reverse("portal_company", args=["vcchile"]))
        self.assertContains(page, "con IVA")

    def test_comprobante_del_ticket(self):
        TicketComment.objects.create(ticket=self.a, author_name="Ana", author_email="ana@vc.cl",
                                     message="Gracias, quedó funcionando")
        TicketComment.objects.create(ticket=self.a, author_name="Carlos", author_email="c@p.cl", is_staff=True,
                                     is_internal=True, message="NOTA INTERNA: cobrar visita extra")
        TicketComment.objects.create(ticket=self.a, author_name="Carlos", author_email="c@p.cl", is_staff=True,
                                     message="log:\n" + "\n".join(f"línea {n} " + "x" * 90 for n in range(300)))
        content = generate_ticket_pdf(self.a).read()
        text, pages = pdf_text(content)
        self.assertTrue(content.startswith(b"%PDF"))
        if text is not None:
            self.assertIn("Comprobante de servicio", text)
            self.assertIn("Gracias, quedó funcionando", text)
            self.assertNotIn("NOTA INTERNA", text)
            self.assertIn("línea 299", text)  # un mensaje enorme se parte entre páginas sin romper el PDF
            self.assertGreater(pages, 2)

    def test_partir_textos_largos(self):
        blocks = _chunks("a" * 2000)
        self.assertTrue(all(len(b) <= 420 for b in blocks))
        self.assertEqual("".join(blocks), "a" * 2000)
        self.assertEqual(_chunks(""), [""])
        self.assertTrue(all(b.count("\n") < 10 for b in _chunks("\n".join(["x"] * 100))))

    # ── Configuración ────────────────────────────────────────
    def test_configuracion_guarda_datos_para_cobros(self):
        data = {
            "section": "billing", "issuer_name": "Perseus Technology SpA", "issuer_rut": "760864285",
            "issuer_address": "", "issuer_email": "soporte@perseustechnology.dev", "issuer_phone": "",
            "bank_name": "Banco Estado", "bank_account_type": "Cuenta vista", "bank_account_number": "123",
            "bank_holder": "", "bank_holder_rut": "", "payment_email": "", "payment_days": "30",
            "cobro_note": "Nota",
        }
        r = self.client.post(reverse("app_settings"), data)
        self.assertEqual(r.status_code, 302)
        config = AppSettings.load()
        self.assertEqual(config.issuer_rut, "76.086.428-5")
        self.assertEqual(config.payment_days, 30)
        self.assertIn(("Cuenta vista", "123"), config.payment_rows)
        self.assertIn(("Titular", "Perseus Technology SpA"), config.payment_rows)  # sin titular usa el emisor

        r = self.client.post(reverse("app_settings"), {**data, "issuer_rut": "76.086.428-4"})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "dígito verificador", status_code=400)
        self.assertEqual(AppSettings.load().issuer_rut, "76.086.428-5")


# ─────────────────────────────────────────────────────────────
#  Seguridad: acceso, CSRF, cabeceras y plantillas
# ─────────────────────────────────────────────────────────────

from pathlib import Path  # noqa: E402

from django.test import Client  # noqa: E402
from django.urls import URLPattern  # noqa: E402
from django.urls.converters import IntConverter, SlugConverter  # noqa: E402

from .urls import urlpatterns as ticket_urlpatterns  # noqa: E402

# Rutas del portal que se abren sin sesión, a propósito: entrar, recuperar la
# contraseña, crear un ticket y seguirlo con su token (12 caracteres al azar).
PORTAL_PUBLIC = {
    "portal_home", "portal_login", "portal_logout", "portal_magic_login", "portal_password_reset",
    "portal_set_password", "portal_ticket", "portal_ticket_pdf", "portal_ticket_image",
}


def _url_for(pattern, slug):
    kwargs = {}
    for name, converter in pattern.pattern.converters.items():
        if isinstance(converter, IntConverter):
            kwargs[name] = 999999
        elif isinstance(converter, SlugConverter):
            kwargs[name] = slug
        else:
            kwargs[name] = "NOEXISTE0000"
    return reverse(pattern.name, kwargs=kwargs)


class SeguridadTests(Fase4Base):
    def routes(self):
        return [p for p in ticket_urlpatterns if isinstance(p, URLPattern) and p.name]

    def test_todas_las_pantallas_del_panel_exigen_sesion(self):
        """Una vista nueva del panel sin @login_required hace fallar este test."""
        panel = [p for p in self.routes() if not p.name.startswith("portal_")]
        self.assertGreater(len(panel), 20)
        for pattern in panel:
            url = _url_for(pattern, self.company.slug)
            for method in ("get", "post"):
                with self.subTest(route=pattern.name, method=method):
                    r = getattr(self.client, method)(url)
                    self.assertEqual(r.status_code, 302, f"{url} responde {r.status_code} sin sesión")
                    self.assertTrue(r["Location"].startswith(reverse("login")), r["Location"])

    def test_portal_exige_sesion_salvo_las_rutas_publicas(self):
        login_url = reverse("portal_login", args=[self.company.slug])
        portal = [p for p in self.routes() if p.name.startswith("portal_")]
        unknown = {p.name for p in portal} - PORTAL_PUBLIC - {"portal_company", "portal_cobro_pdf", "portal_inventory"}
        # Una ruta nueva del portal se agrega a mano a una de las dos listas: obliga a decidir si es pública
        self.assertEqual(unknown, set(), "Ruta del portal sin clasificar en SeguridadTests")
        for pattern in portal:
            url = _url_for(pattern, self.company.slug)
            with self.subTest(route=pattern.name):
                r = self.client.get(url)
                if pattern.name in PORTAL_PUBLIC:
                    self.assertIn(r.status_code, (200, 302, 404))
                else:
                    self.assertEqual(r.status_code, 302)
                    self.assertTrue(r["Location"].startswith(login_url), r["Location"])

    def test_sesion_del_portal_no_sirve_en_otra_empresa(self):
        self.portal_login("jefe@vc.cl", "clave-jefe")
        self.assertEqual(self.client.get(reverse("portal_company", args=["vcchile"])).status_code, 200)
        r = self.client.get(reverse("portal_company", args=[self.other_company.slug]))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("portal_login", args=[self.other_company.slug]), r["Location"])
        # y tampoco abre el panel interno
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)

    def test_formularios_exigen_token_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(reverse("app_settings"), {"section": "states"}).status_code, 403)
        portal = Client(enforce_csrf_checks=True)
        r = portal.post(reverse("portal_login", args=["vcchile"]), {"email": "ana@vc.cl", "password": "clave-ana"})
        self.assertEqual(r.status_code, 403)

    def test_cabeceras_de_seguridad(self):
        r = self.client.get(reverse("portal_login", args=["vcchile"]))
        self.assertEqual(r["X-Frame-Options"], "DENY")
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r["Referrer-Policy"], "same-origin")
        self.assertEqual(r["Cross-Origin-Opener-Policy"], "same-origin")

    def test_plantillas_no_desactivan_el_escape_html(self):
        """|safe o autoescape off sobre datos del cliente abre la puerta a XSS."""
        templates = Path(__file__).resolve().parent.parent / "templates"
        offenders = [
            f"{path.relative_to(templates)}:{n}"
            for path in templates.rglob("*.html")
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if "|safe" in line.replace(" ", "") or "autoescape off" in line
        ]
        self.assertEqual(offenders, [])

    def test_las_contrasenas_del_portal_se_guardan_con_hash(self):
        self.assertNotIn("clave-ana", self.ana.password)
        self.assertTrue(self.ana.password.startswith(("pbkdf2_", "argon2", "bcrypt", "scrypt")))


class RespaldoBaseTests(TestCase):
    def test_respalda_y_conserva_solo_los_ultimos(self):
        import sqlite3
        import tempfile

        from django.conf import settings

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite3"
            with sqlite3.connect(db) as conn:
                conn.execute("create table t (x)")
                conn.execute("insert into t values (42)")
            folder = Path(tmp) / "respaldos"
            folder.mkdir()
            for day in ("01", "02", "03"):
                (folder / f"db-200001{day}-000000.sqlite3").write_bytes(b"viejo")
            with mock.patch.dict(settings.DATABASES["default"], {"NAME": str(db)}):
                call_command("respaldar_base", "--dejar", "2", stdout=io.StringIO())
            backups = sorted(folder.glob("db-*.sqlite3"))
            self.assertEqual(len(backups), 2)
            self.assertEqual(backups[0].name, "db-20000103-000000.sqlite3")
            with sqlite3.connect(backups[-1]) as conn:
                self.assertEqual(conn.execute("select x from t").fetchone(), (42,))


# ─────────────────────────────────────────────────────────────
#  Credenciales filtradas, revisión de seguridad y respaldo descargable
# ─────────────────────────────────────────────────────────────

import importlib  # noqa: E402
import tempfile  # noqa: E402
import zipfile  # noqa: E402

from django.apps import apps as django_apps  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402

from . import security  # noqa: E402
from .checks import secret_key_not_public  # noqa: E402


class CredencialesFiltradasTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("clopez", "c@p.dev", "vieja-clave")
        # Simula que su hash es el publicado (el real solo está como huella)
        self.leaked = mock.patch.object(security, "LEAKED_PASSWORD_HASHES",
                                        {security.fingerprint(self.user.password)})
        self.leaked.start()
        self.addCleanup(self.leaked.stop)

    def test_la_migracion_inutiliza_solo_la_contrasena_publicada(self):
        other = get_user_model().objects.create_user("ana", password="otra-clave")
        migration = importlib.import_module("tickets.migrations.0014_invalidar_contrasena_filtrada")
        with mock.patch("builtins.print"):
            migration.invalidate(django_apps, None)
        self.user.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())
        self.assertTrue(other.check_password("otra-clave"))

    def test_revisar_seguridad_detiene_el_despliegue(self):
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("revisar_seguridad", stdout=out)
        self.assertIn("changepassword clopez", out.getvalue())

    def test_revisar_seguridad_avisa_sin_detener(self):
        self.leaked.stop()
        out = io.StringIO()
        call_command("revisar_seguridad", stdout=out)
        self.assertIn("Sin problemas graves", out.getvalue())
        self.assertIn("Nunca has descargado un respaldo", out.getvalue())
        self.leaked.start()

    @override_settings(DEBUG=False, SECRET_KEY="django-insecure-solo-para-desarrollo-local")
    def test_secret_key_publicada(self):
        self.assertEqual([e.id for e in secret_key_not_public(None)], ["solvo.E001"])
        with self.assertRaises(CommandError):
            call_command("revisar_seguridad", stdout=io.StringIO())

    @override_settings(DEBUG=False, SECRET_KEY="otra-clave-larga-y-privada-para-produccion-1234567890")
    def test_secret_key_privada(self):
        self.assertEqual(secret_key_not_public(None), [])


class RespaldoDescargableTests(Fase4Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "db.sqlite3"
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("create table t (x)")
            conn.execute("insert into t values ('dato')")
        media = Path(self.tmp.name) / "media" / "logos"
        media.mkdir(parents=True)
        (media / "vc.png").write_bytes(b"png")
        for target in ("tickets.backup.sqlite_path", "tickets.views_panel.sqlite_path",
                       "tickets.context_processors.sqlite_path"):
            patcher = mock.patch(target, return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = get_user_model().objects.create_superuser("jefe", "j@p.dev", "clave-jefe")

    @override_settings(MEDIA_ROOT="/no-existe")
    def test_solo_superusuarios_y_por_post(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(reverse("backup_download")).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("backup_download")).status_code, 405)

    def test_descarga_base_archivos_y_registra_la_fecha(self):
        self.client.force_login(self.admin)
        with self.settings(MEDIA_ROOT=Path(self.tmp.name) / "media"):
            r = self.client.post(reverse("backup_download"))
            self.assertEqual(r.status_code, 200)
            self.assertIn("attachment", r["Content-Disposition"])
            content = b"".join(r.streaming_content)
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
            self.assertIn("db.sqlite3", names)
            self.assertIn("media/logos/vc.png", names)
            self.assertIn("LEEME.txt", names)
            restored = Path(self.tmp.name) / "restaurada.sqlite3"
            restored.write_bytes(zf.read("db.sqlite3"))
        import sqlite3
        with sqlite3.connect(restored) as conn:
            self.assertEqual(conn.execute("select x from t").fetchone(), ("dato",))
        self.assertIsNotNone(AppSettings.load().backup_downloaded_at)

    def test_aviso_en_el_panel_hasta_descargar(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("dashboard")), "Todavía no tienes un respaldo")
        AppSettings.load()
        AppSettings.objects.update(backup_downloaded_at=timezone.now() - timedelta(days=9))
        self.assertContains(self.client.get(reverse("dashboard")), "Hace 9 días que no descargas")
        AppSettings.objects.update(backup_downloaded_at=timezone.now())
        self.assertNotContains(self.client.get(reverse("dashboard")), "Descargar respaldo")
        # quien no es superusuario no ve el aviso ni la sección
        self.client.force_login(self.staff)
        AppSettings.objects.update(backup_downloaded_at=None)
        self.assertNotContains(self.client.get(reverse("dashboard")), "Descargar respaldo")
        self.assertNotContains(self.client.get(reverse("app_settings")), 'id="backup"')
