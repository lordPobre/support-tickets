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
        r = self.client.get(reverse("portal_home", args=["vcchile"]))
        self.assertContains(r, "Ticket de Ana")
        self.assertContains(r, "Ticket de Pedro")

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
        self.assertRedirects(r, reverse("portal_home", args=["vcchile"]) + "?tab=history", fetch_redirect_response=False)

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
