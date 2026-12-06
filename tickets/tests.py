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
            "company_user": str(self.jefe.pk),  # intenta suplantar: debe ignorarse
        })
        t = Ticket.objects.get(subject="Nuevo")
        self.assertEqual(t.company_user, self.ana)
        self.assertEqual(t.requester_email, "ana@vc.cl")

    def test_mensaje_de_ticket_creado_muestra_codigo_en_negrita(self):
        r = self.client.post(reverse("portal_home", args=["vcchile"]), {
            "action": "create", "category": "software", "subject": "Con mensaje", "description": "d",
            "company_user": str(self.ana.pk),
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
