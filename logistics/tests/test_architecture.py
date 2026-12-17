from datetime import timedelta
from unittest.mock import call, patch
import pyotp
from django.conf import settings
from django.test import TestCase, Client, override_settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from logistics.models import AdminPhoneLoginCode, User, Shipment, AuditLog, Article, Lead, AccountSecurity
from logistics.security import decrypt


ORIGINS = {role: f"https://{role}.example.test" for role in ("owner", "driver", "inspector")}
ORIGINS["operator"] = "https://admin.example.test"


@override_settings(MULTI_APP=True, SITE_PUBLIC_URL="https://www.example.test", ROLE_ORIGINS=ORIGINS,
                   ALLOWED_HOSTS=[".example.test", "testserver"], SECURE_SSL_REDIRECT=False)
class HostIsolationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(username="owner", password="StrongTest!2026", role="owner", phone="09120008761")
        self.driver = User.objects.create_user(username="driver", password="StrongTest!2026", role="driver", phone="09120008762")

    def test_public_host_only_exposes_public_api(self):
        for path in ["/api/auth/me/", "/api/shipments/", "/api/editorial/articles/", "/django-admin/", "/api/articles-extra/"]:
            self.assertEqual(self.client.get(path, HTTP_HOST="www.example.test").status_code, 404, path)
        self.assertEqual(self.client.get("/api/articles/", HTTP_HOST="www.example.test").status_code, 200)

    def test_unknown_host_and_admin_on_driver_host_are_rejected(self):
        self.assertEqual(self.client.get("/api/auth/csrf/", HTTP_HOST="evil.example.test").status_code, 421)
        self.assertEqual(self.client.get("/django-admin/", HTTP_HOST="driver.example.test").status_code, 404)

    def test_owner_cookie_cannot_authenticate_on_driver_host_even_if_replayed(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get("/api/auth/me/", HTTP_HOST="owner.example.test").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me/", HTTP_HOST="driver.example.test").status_code, 403)

    def test_sibling_origin_cannot_mutate(self):
        self.client.force_login(self.driver)
        response = self.client.post("/api/auth/logout/", HTTP_HOST="driver.example.test", HTTP_ORIGIN=ORIGINS["owner"])
        self.assertEqual(response.status_code, 403)

    def test_phone_auth_must_match_host_role(self):
        response = self.client.post(
            "/api/auth/otp/request/",
            {"role": "owner", "phone": "09120008763"},
            HTTP_HOST="driver.example.test",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(phone="09120008763").exists())

    def test_old_registration_endpoint_has_no_signup(self):
        response = self.client.post("/api/auth/register/", {"role": "owner", "phone": "09120008763"}, HTTP_HOST="owner.example.test")
        self.assertEqual(response.status_code, 410)
        self.assertFalse(User.objects.filter(phone="09120008763").exists())


@override_settings(
    DEBUG=True, MULTI_APP=False, LOCAL_LOGIN_CODES=True,
    SITE_PUBLIC_URL="http://127.0.0.1:3005", APP_PUBLIC_URL="http://127.0.0.1:3005",
    SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False,
)
class LocalPanelIsolationTests(TestCase):
    def test_logins_logout_and_referrer_keep_each_panels_session(self):
        cache.clear()
        client = Client(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1:8002")
        for index, role in enumerate(("owner", "driver", "inspector", "operator")):
            phone = f"0912000922{index}"
            User.objects.create_user(username=role, phone=phone, role=role, is_staff=role == "operator")
            headers = {"HTTP_X_ALAMUT_PANEL": role}
            csrf = client.get("/api/auth/csrf/", **headers)
            csrf_name = f"{settings.CSRF_COOKIE_NAME}_{role}"
            self.assertIn(csrf_name, csrf.cookies)
            token = csrf.json()["csrfToken"]
            payload = {"phone": phone, "role": role}
            request = client.post(
                "/api/auth/otp/request/", payload, HTTP_X_CSRFTOKEN=token, **headers,
            )
            self.assertEqual(request.json()["demo_code"], "1234")
            login = client.post(
                "/api/auth/otp/verify/", {**payload, "code": "1234"},
                HTTP_X_CSRFTOKEN=token, **headers,
            )
            self.assertEqual(login.status_code, 200, login.json())
            session_name = f"{settings.SESSION_COOKIE_NAME}_{role}"
            self.assertTrue(login.cookies[session_name]["httponly"])
            self.assertNotIn(settings.SESSION_COOKIE_NAME, login.cookies)

        for role, panel in (("owner", "owner"), ("driver", "driver"),
                            ("inspector", "inspector"), ("operator", "admin")):
            response = client.get("/api/auth/me/", HTTP_REFERER=f"http://127.0.0.1:3005/{panel}/settings")
            self.assertEqual(response.json()["role"], role)
        self.assertEqual(client.get("/django-admin/").status_code, 200)

        headers = {"HTTP_X_ALAMUT_PANEL": "driver"}
        token = client.get("/api/auth/csrf/", **headers).json()["csrfToken"]
        response = client.post("/api/auth/logout/", {}, HTTP_X_CSRFTOKEN=token, **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies[f"{settings.SESSION_COOKIE_NAME}_driver"]["max-age"], 0)
        self.assertEqual(client.get("/api/auth/me/", **headers).json()["code"], "not_authenticated")
        self.assertEqual(client.get("/api/auth/me/", HTTP_X_ALAMUT_PANEL="owner").json()["role"], "owner")


@override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
class DjangoOperationsTests(TestCase):
    def setUp(self):
        self.operator = User.objects.create_user(username="staff", password="StrongTest!2026", role="operator", phone="09120008770", is_staff=True)
        self.owner = User.objects.create_user(username="owner", role="owner", phone="09120008771")
        self.shipment = Shipment.objects.create(owner=self.owner, title="Test cargo", origin="تهران", destination="قزوین", weight=5, price=10000000, cargo_value=90000000, vehicle_type="truck", pickup_date=timezone.localdate() + timedelta(days=4))
        self.client.force_login(self.operator)
        self.url = reverse("admin:alamut_operations")

    def test_console_renders_and_handles_bad_driver_id(self):
        self.assertContains(self.client.get(self.url), self.shipment.code)
        self.assertEqual(self.client.get(self.url + "?driver=bad").status_code, 200)

    def test_console_transition_uses_domain_rules_and_audit(self):
        url = f"{self.url}?section=shipment&record={self.shipment.pk}"
        approval_option = '<option value="approved">آماده تخصیص</option>'
        self.assertContains(self.client.get(url), approval_option, html=True)
        self.client.post(url, {"action": "transition", "record": self.shipment.pk, "status": "completed"})
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "pending")
        self.client.post(url, {"action": "transition", "record": self.shipment.pk, "status": "approved"})
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "approved")
        self.assertTrue(AuditLog.objects.filter(action="shipment.approved").exists())

    def test_capability_cannot_be_bypassed_by_posting_hidden_action(self):
        self.operator.capabilities = ["content"]
        self.operator.save()
        self.client.post(self.url, {"action": "transition", "record": self.shipment.pk, "status": "approved"})
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "pending")
        self.assertEqual(self.client.get(f"/django-admin/logistics/shipment/{self.shipment.pk}/change/").status_code, 403)

    def test_raw_model_admin_cannot_skip_workflow(self):
        response = self.client.post(f"/django-admin/logistics/shipment/{self.shipment.pk}/change/", {"status": "completed"})
        self.assertEqual(response.status_code, 403)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "pending")

    def test_console_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        self.assertEqual(client.post(self.url, {"action": "transition", "record": self.shipment.pk, "status": "approved"}).status_code, 403)

    def test_content_admin_validates_publish_rules(self):
        response = self.client.post("/django-admin/logistics/article/add/", {"title": "Test article", "slug": "test-article", "summary": "Test summary", "body": "short", "category": "حمل", "status": "published", "_save": "Save"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Article.objects.filter(slug="test-article").exists())

    def test_crm_admin_creates_audited_lead(self):
        response = self.client.post("/django-admin/logistics/lead/add/", {"name": "Test lead", "phone": "09120008772", "stage": "new", "source": "manual", "_save": "Save"})
        self.assertEqual(response.status_code, 302)
        lead = Lead.objects.get(name="Test lead")
        self.assertEqual(lead.created_by, self.operator)
        self.assertTrue(AuditLog.objects.filter(action="lead.create", object_id=str(lead.pk)).exists())

    def test_admin_remember_device_and_logout(self):
        login_url = reverse("admin:login")
        self.client.logout()
        login_page = self.client.get(login_url)
        self.assertContains(login_page, 'name="remember"')
        self.assertContains(login_page, 'id="id_remember" checked')
        credentials = {"username": self.operator.username, "password": "StrongTest!2026", "phone": self.operator.phone}

        for remember in (True, False):
            with self.subTest(remember=remember):
                form = {**credentials, **({"remember": "on"} if remember else {})}
                form["sms_code"] = self.operator_sms_code(admin=True)
                response = self.client.post(login_url, form)
                self.assertEqual(response.status_code, 302)
                cookie = response.cookies[settings.SESSION_COOKIE_NAME]
                self.assertEqual(cookie["max-age"], settings.REMEMBER_SESSION_AGE if remember else "")
                index = self.client.get(reverse("admin:index"))
                self.assertContains(index, "confirm-logout.js")
                self.client.post(reverse("admin:logout"))
                self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)

    def operator_sms_code(self, *, admin=False):
        with patch("logistics.sms.send_pattern_sms", return_value={"sent": True}) as send:
            path = reverse("admin:login") if admin else "/api/auth/otp/request/"
            data = {"phone": self.operator.phone, **({"send_sms": "1"} if admin else {"role": "operator"})}
            response = self.client.post(path, data)
            self.assertEqual(response.status_code, 200)
        return send.call_args.args[1]

    @override_settings(
        DJANGO_ADMIN_SHARED_SMS_USERNAME="staff",
        DJANGO_ADMIN_SHARED_SMS_RECIPIENTS=("09120008771", "09120008772"),
    )
    @patch("logistics.sms.send_pattern_sms", return_value={"sent": True})
    @patch("logistics.driver_flow.secrets.randbelow", side_effect=[5432, 6789])
    def test_shared_admin_sms_preserves_existing_phone_ownership_and_admin_checks(self, random_code, send):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.logout()
        login_url = reverse("admin:login")
        primary, alternate = settings.DJANGO_ADMIN_SHARED_SMS_RECIPIENTS
        second_owner = User.objects.create_user(username="second-owner", role="owner", phone=alternate)
        credentials = {"username": self.operator.username, "password": "StrongTest!2026", "phone": alternate}
        send_request = {**credentials, "send_sms": "1"}

        bad_password = self.client.post(login_url, {**send_request, "password": "wrong"})
        send.assert_not_called()
        good_password = self.client.post(login_url, send_request)
        self.assertEqual(good_password.context["sms_notice"], bad_password.context["sms_notice"])
        self.assertEqual(send.call_args_list, [call(primary, "5432"), call(alternate, "5432")])
        self.assertNotContains(good_password, credentials["password"])

        portal_request = {"phone": primary, "role": "owner"}
        self.assertEqual(self.client.post("/api/auth/otp/request/", portal_request).status_code, 200)
        self.assertEqual(send.call_args, call(primary, "6789"))
        self.assertNotEqual(
            self.client.post("/api/auth/otp/verify/", {**portal_request, "code": "5432"}).status_code, 200,
        )
        self.assertEqual(self.client.post(login_url, {**credentials, "sms_code": "6789"}).status_code, 200)
        self.assertEqual(self.client.post(login_url, {**credentials, "sms_code": "5432"}).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.post(login_url, {**credentials, "sms_code": "5432"}).status_code, 200)
        self.assertEqual(
            self.client.post("/api/auth/otp/verify/", {**portal_request, "code": "6789"}).status_code, 200,
        )
        self.assertEqual(User.objects.get(phone=primary), self.owner)
        self.assertEqual(User.objects.get(phone=alternate), second_owner)

    @override_settings(
        DJANGO_ADMIN_SHARED_SMS_USERNAME="staff",
        DJANGO_ADMIN_SHARED_SMS_RECIPIENTS=("09120008771", "09120008772"),
    )
    @patch("logistics.sms.send_pattern_sms", side_effect=[{"sent": True}, {"sent": False}])
    def test_shared_admin_sms_rejects_code_when_either_send_fails(self, send):
        self.client.logout()
        login_url = reverse("admin:login")
        credentials = {"username": self.operator.username, "password": "StrongTest!2026", "phone": self.owner.phone}
        self.assertEqual(self.client.post(login_url, {**credentials, "send_sms": "1"}).status_code, 200)
        code = send.call_args.args[1]
        self.assertEqual(send.call_count, 2)
        self.assertFalse(AdminPhoneLoginCode.objects.get(phone=self.operator.phone).delivered)
        self.assertEqual(self.client.post(login_url, {**credentials, "sms_code": code}).status_code, 200)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True, SITE_PUBLIC_URL="http://127.0.0.1:3005")
    @patch("logistics.sms.send_pattern_sms")
    def test_admin_console_displays_the_local_code(self, send):
        self.client.logout()
        response = self.client.post(reverse("admin:login"), {
            "phone": self.operator.phone,
            "send_sms": "1",
        })
        self.assertContains(response, "کد ورود توسعه")
        self.assertEqual(response.context["development_sms_code"], "1234")
        send.assert_not_called()

    def test_operator_api_login_honors_remember_when_selected(self):
        self.client.logout()
        credentials = {"username": self.operator.username, "password": "StrongTest!2026", "phone": self.operator.phone}
        for remember in (True, False):
            with self.subTest(remember=remember):
                cache.clear()
                response = self.client.post("/api/auth/login/", {**credentials, "remember": remember,
                                                                 "sms_code": self.operator_sms_code()},
                                            content_type="application/json")
                self.assertEqual(response.status_code, 200, response.data)
                cookie = response.cookies[settings.SESSION_COOKIE_NAME]
                self.assertEqual(cookie["max-age"], settings.REMEMBER_SESSION_AGE if remember else "")
                self.client.logout()

    @patch("logistics.security.time.time", return_value=1_800_000_000)
    def test_admin_enrollment_protects_the_admin_login(self, mocked_time):
        path = reverse("admin:alamut_security")
        setup = self.client.post(path, {"action": "setup", "password": "StrongTest!2026"})
        self.assertEqual(setup.status_code, 200)
        self.assertIn("no-store", setup["Cache-Control"])
        account = AccountSecurity.objects.get(user=self.operator)
        codes = pyotp.TOTP(decrypt(account.pending_secret))
        result = self.client.post(path, {"action": "enable", "code": codes.at(mocked_time.return_value - 30)})
        self.assertEqual(result.status_code, 302)
        self.client.logout()
        credentials = {"username": self.operator.username, "password": "StrongTest!2026", "phone": self.operator.phone}
        credentials["sms_code"] = self.operator_sms_code(admin=True)
        self.assertEqual(self.client.post(reverse("admin:login"), credentials).status_code, 200)
        credentials["sms_code"] = self.operator_sms_code(admin=True)
        credentials["code"] = codes.at(mocked_time.return_value)
        self.assertEqual(self.client.post(reverse("admin:login"), credentials).status_code, 302)
