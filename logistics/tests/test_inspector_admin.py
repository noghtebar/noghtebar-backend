from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from logistics.models import InspectorAccount, PhoneLoginCode, User


@override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
class InspectorDossierTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(
            username="admin.demo", phone="09120000006", role=User.Role.OPERATOR, is_staff=True
        )
        cls.viewer = User.objects.create_user(
            username="viewer", phone="09120001701", role=User.Role.OPERATOR,
            is_staff=True, capabilities=["verification"],
        )
        cls.owner = User.objects.create_user(username="owner", phone="09120001702")
        cls.root = User.objects.create_superuser(
            username="root", phone="09120001704", role=User.Role.INSPECTOR
        )

    def setUp(self):
        self.client.force_login(self.manager)
        self.index_url = reverse("admin:alamut_inspector_dossiers")
        self.add_url = reverse("admin:alamut_inspector_add")
        self.data = {
            "first_name": "علی",
            "last_name": "متصدی",
            "phone": "+۹۸۹۱۲۳۴۵۶۷۸۹",
            "notes": "پایانه",
        }

    def test_sample_manager_provisions_inspector_and_sms_login_works_on_panel_host(self):
        self.assertContains(self.client.get(reverse("admin:index")), "پرونده‌های متصدی")
        self.assertEqual(self.client.get(reverse("admin:logistics_user_changelist")).status_code, 403)
        self.assertRedirects(self.client.post(self.add_url, self.data), self.index_url)
        person = User.objects.get(phone="09123456789", role=User.Role.INSPECTOR)
        self.assertFalse(person.has_usable_password())
        self.assertFalse(person.is_staff)
        self.assertEqual(person.inspector_account.notes, "پایانه")
        self.assertContains(self.client.get(self.index_url, {"q": self.data["phone"]}), "علی متصدی")
        self.assertContains(self.client.post(self.add_url, self.data), "این شماره قبلاً ثبت شده است.")
        self.assertEqual(InspectorAccount.objects.count(), 1)

        inspector_host = "inspector.example.test"
        with self.settings(
            MULTI_APP=True,
            ALLOWED_HOSTS=[inspector_host],
            SITE_PUBLIC_URL="https://www.example.test",
            ROLE_ORIGINS={"inspector": f"https://{inspector_host}"},
            DEBUG=False,
            LOCAL_LOGIN_CODES=False,
            DEMO_ENABLED=False,
        ), patch("logistics.sms.send_pattern_sms", return_value={"sent": True}) as send:
            panel = Client(enforce_csrf_checks=True, HTTP_HOST=inspector_host)
            csrf = panel.get("/api/auth/csrf/", secure=True).json()["csrfToken"]
            headers = {"HTTP_ORIGIN": f"https://{inspector_host}", "HTTP_X_CSRFTOKEN": csrf}
            payload = {"phone": person.phone, "role": User.Role.INSPECTOR}
            response = panel.post("/api/auth/otp/request/", payload, secure=True, **headers)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertNotIn("demo_code", response.json())
            send.assert_called_once()
            recipient, code = send.call_args.args
            self.assertEqual(recipient, person.phone)
            response = panel.post(
                "/api/auth/otp/verify/", {**payload, "code": code}, secure=True, **headers
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["role"], User.Role.INSPECTOR)

    def test_only_permitted_operator_can_manage_and_only_inspectors_can_be_edited(self):
        self.client.force_login(self.viewer)
        self.assertNotContains(self.client.get(reverse("admin:index")), "پرونده‌های متصدی")
        self.assertEqual(self.client.get(self.index_url).status_code, 403)
        self.assertEqual(self.client.post(self.add_url, self.data).status_code, 403)
        self.client.force_login(self.manager)
        for account in (self.owner, self.root):
            self.assertEqual(
                self.client.post(
                    reverse("admin:alamut_inspector_change", args=[account.pk]), self.data
                ).status_code, 404,
            )

    def test_inspector_menu_is_directly_below_driver_dossiers(self):
        response = self.client.get(reverse("admin:index"))
        logistics = next(
            app for app in response.context["available_apps"] if app["app_label"] == "logistics"
        )
        entries = logistics["models"]
        driver = next(i for i, entry in enumerate(entries) if entry["object_name"] == "DriverProfile")
        self.assertEqual(entries[driver + 1]["name"], "پرونده‌های متصدی")
        self.assertEqual(entries[driver + 1]["admin_url"], self.index_url)
        self.assertContains(response, 'class="model-inspectordossiers"')

    def test_saving_note_from_stale_form_does_not_reactivate_inspector(self):
        self.assertRedirects(self.client.post(self.add_url, self.data), self.index_url)
        person = User.objects.get(phone="09123456789", role=User.Role.INSPECTOR)
        change_url = reverse("admin:alamut_inspector_change", args=[person.pk])
        other_operator = User.objects.create_user(
            username="dispatcher", phone="09120001705", role=User.Role.OPERATOR, is_staff=True
        )
        note_editor = Client()
        note_editor.force_login(other_operator)
        stale_page = note_editor.get(change_url)
        self.assertEqual(stale_page.status_code, 200)
        self.assertTrue(stale_page.context["inspector"].is_active)

        details = {**self.data, "phone": person.phone, "version": stale_page.context["form"]["version"].value()}
        self.assertRedirects(
            self.client.post(change_url, {**details, "account_status": "deactivate"}),
            self.index_url,
        )
        person.refresh_from_db()
        self.assertFalse(person.is_active)
        revision = person.session_revision

        self.assertRedirects(
            note_editor.post(change_url, {**details, "notes": "یادداشت جدید", "is_active": "on"}),
            self.index_url,
        )
        person.refresh_from_db()
        self.assertFalse(person.is_active)
        self.assertEqual(person.session_revision, revision)
        self.assertEqual(person.inspector_account.notes, "یادداشت جدید")
        self.assertRedirects(
            self.client.post(change_url, {"account_status": "activate"}), self.index_url
        )
        person.refresh_from_db()
        self.assertTrue(person.is_active)

    def test_stale_note_after_surname_edit_requires_reload(self):
        self.assertRedirects(self.client.post(self.add_url, self.data), self.index_url)
        person = User.objects.get(phone="09123456789")
        url = reverse("admin:alamut_inspector_change", args=[person.pk])

        def open_form():
            form = self.client.get(url).context["form"]
            return {field.name: field.value() for field in form}

        first, second = open_form(), open_form()
        self.assertRedirects(self.client.post(url, {**first, "last_name": "رضایی"}), self.index_url)
        response = self.client.post(url, {**second, "notes": "یادداشت جدید"})
        self.assertContains(response, "صفحه را دوباره بارگذاری کنید")
        person.refresh_from_db()
        self.assertEqual(person.last_name, "رضایی")
        self.assertEqual(person.inspector_account.notes, self.data["notes"])
        self.assertRedirects(self.client.post(url, {**open_form(), "notes": "یادداشت جدید"}), self.index_url)
        self.assertEqual(InspectorAccount.objects.get(user=person).notes, "یادداشت جدید")

    def test_saving_note_from_stale_form_preserves_new_login_phone(self):
        self.assertRedirects(self.client.post(self.add_url, self.data), self.index_url)
        person = User.objects.get(phone="09123456789", role=User.Role.INSPECTOR)
        change_url = reverse("admin:alamut_inspector_change", args=[person.pk])
        other_operator = User.objects.create_user(
            username="dispatcher", phone="09120001705", role=User.Role.OPERATOR, is_staff=True
        )
        note_editor = Client()
        note_editor.force_login(other_operator)
        stale_page = note_editor.get(change_url)
        self.assertEqual(stale_page.status_code, 200)
        old_phone = stale_page.context["inspector"].phone
        details = {**self.data, "phone": old_phone, "version": stale_page.context["form"]["version"].value()}

        new_phone = "09120001706"
        self.assertRedirects(
            self.client.post(change_url, {**details, "phone": new_phone, "change_phone": "1"}),
            self.index_url,
        )
        person.refresh_from_db()
        self.assertEqual(person.phone, new_phone)
        revision = person.session_revision

        self.assertRedirects(
            note_editor.post(change_url, {**details, "notes": "یادداشت جدید"}),
            self.index_url,
        )
        person.refresh_from_db()
        self.assertEqual(person.phone, new_phone)
        self.assertEqual(person.session_revision, revision)
        self.assertEqual(person.inspector_account.notes, "یادداشت جدید")

    @override_settings(DEBUG=False, LOCAL_LOGIN_CODES=False, DEMO_ENABLED=False)
    def test_edit_legacy_inspector_revokes_login_when_disabled(self):
        person = User.objects.create_user(
            username="legacy", phone="09120001703", role=User.Role.INSPECTOR
        )
        change_url = reverse("admin:alamut_inspector_change", args=[person.pk])
        self.assertEqual(self.client.get(change_url).status_code, 200)
        self.assertFalse(InspectorAccount.objects.filter(user=person).exists())
        self.assertRedirects(
            self.client.post(change_url, {**self.data, "version": self.client.get(change_url).context["form"]["version"].value()}),
            self.index_url,
        )
        panel = Client()
        panel.force_login(person)
        with patch("logistics.sms.send_pattern_sms", return_value={"sent": True}) as send:
            payload = {"phone": person.phone, "role": User.Role.INSPECTOR}
            self.assertEqual(panel.post("/api/auth/otp/request/", payload).status_code, 200)
            self.assertRedirects(
                self.client.post(change_url, {"account_status": "deactivate"}),
                self.index_url,
            )
            person.refresh_from_db()
            self.assertFalse(person.is_active)
            self.assertEqual(person.session_revision, 1)
            self.assertEqual(person.inspector_account.notes, "پایانه")
            self.assertFalse(PhoneLoginCode.objects.filter(
                phone=person.phone, expires_at__gt=timezone.now()
            ).exists())
            self.assertNotEqual(panel.get("/api/auth/me/").status_code, 200)
            anonymous = Client()
            response = anonymous.post("/api/auth/otp/request/", payload)
            self.assertEqual(response.status_code, 200)
            send.assert_called_once()
