import json
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from logistics.management.commands.deliver_realtime import drain
from logistics.models import RealtimeEvent, User
from logistics.sms import send_document_rejection_sms, send_pattern_sms


@override_settings(SMS_PROVIDER="melipayamak", SMS_USERNAME="", SMS_PASSWORD="")
class PatternSmsTests(SimpleTestCase):
    def test_skips_when_panel_is_not_configured(self):
        self.assertEqual(send_pattern_sms("09120000000", "1234")["skipped"], True)

    @override_settings(SMS_USERNAME="panel-user", SMS_PASSWORD="panel-secret", SMS_BODY_ID="577506")
    def test_posts_the_metatest_pattern(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'<string xmlns="http://tempuri.org/">1234567890123456</string>'

        with patch("logistics.sms.urllib.request.urlopen", return_value=Response()) as opened:
            result = send_pattern_sms("09120000000", "4321")
        self.assertTrue(result["sent"])
        request = opened.call_args.args[0]
        self.assertEqual(request.type, "https")
        body = request.data.decode()
        self.assertIn("bodyId=577506", body)
        self.assertIn("text=4321", body)
        self.assertIn("to=09120000000", body)
        self.assertNotIn("panel-secret", result["provider_id"])

    @override_settings(SMS_USERNAME="panel-user", SMS_PASSWORD="panel-secret", SMS_REJECTION_BODY_ID="678901")
    @patch("logistics.sms.urllib.request.urlopen")
    def test_document_rejection_uses_a_separate_melipayamak_pattern(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = b"<string>1234567890123456</string>"
        result = send_document_rejection_sms("09120000000", "مدارک رانندگی")
        self.assertTrue(result["sent"])
        self.assertIn("bodyId=678901", opened.call_args.args[0].data.decode())


@override_settings(
    DEMO_ENABLED=False,
    MULTI_APP=False,
    SMS_PROVIDER="smsir",
    SMS_IR_API_KEY="test-api-key",
    SMS_IR_TEMPLATE_ID="12345",
    SMS_IR_CODE_PARAMETER="OTP",
)
class SmsIrLoginTests(APITestCase):
    phone = "09120000000"

    @classmethod
    def setUpTestData(cls):
        User.objects.create_user(username="test-driver", phone=cls.phone, role=User.Role.DRIVER)

    @patch("logistics.driver_flow.secrets.randbelow", return_value=42)
    @patch("logistics.sms.urllib.request.urlopen")
    def test_login_sends_the_code_through_sms_ir(self, opened, random_code):
        opened.return_value.__enter__.return_value.read.return_value = (
            b'{"status":1,"data":{"messageId":123456789}}'
        )
        response = self.client.post("/api/auth/otp/request/", {"phone": self.phone}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("demo_code", response.data)

        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.sms.ir/v1/send/verify")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-api-key"), "test-api-key")
        self.assertEqual(
            json.loads(request.data),
            {
                "mobile": self.phone,
                "templateId": 12345,
                "parameters": [{"name": "OTP", "value": "0042"}],
            },
        )

        response = self.client.post(
            "/api/auth/otp/verify/",
            {"phone": self.phone, "code": "0042", "role": "driver"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    @patch("logistics.sms.urllib.request.urlopen")
    def test_login_reports_a_rejected_send(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = (
            b'{"status":115,"data":null}'
        )
        response = self.client.post("/api/auth/otp/request/", {"phone": self.phone}, format="json")
        self.assertEqual(response.status_code, 400, response.data)

    @patch("logistics.sms.urllib.request.urlopen")
    def test_sms_ir_requires_a_valid_template_id(self, opened):
        with self.settings(SMS_IR_TEMPLATE_ID=""):
            result = send_pattern_sms(self.phone, "0042")
        self.assertEqual(result, {"sent": False, "error": "not_configured"})
        opened.assert_not_called()

    @patch("logistics.sms.urllib.request.urlopen")
    def test_sms_ir_requires_a_message_id(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = b'{"status":1,"data":null}'
        result = send_pattern_sms(self.phone, "0042")
        self.assertEqual(result, {"sent": False, "error": "invalid_response"})

    @override_settings(DEBUG=False, SMS_IR_REJECTION_TEMPLATE_ID="67890")
    @patch("logistics.sms.urllib.request.urlopen")
    def test_rejection_worker_retries_using_the_document_template(self, opened):
        from django.utils import timezone

        user = User.objects.get(phone=self.phone)
        event = RealtimeEvent.objects.create(kind="sms.document_rejected", user_id=user.pk, channel="driver")
        opened.return_value.__enter__.return_value.read.return_value = b'{"status":115,"data":null}'
        worker_logger = "logistics.management.commands.deliver_realtime"
        with self.assertLogs(worker_logger, level="ERROR"):
            drain()
        event.refresh_from_db()
        self.assertEqual(event.attempts, 1)
        RealtimeEvent.objects.filter(pk=event.pk).update(available_at=timezone.now())
        opened.return_value.__enter__.return_value.read.return_value = b'{"status":1,"data":{"messageId":123}}'
        drain()
        self.assertFalse(RealtimeEvent.objects.filter(pk=event.pk).exists())
        self.assertEqual(json.loads(opened.call_args.args[0].data), {
            "mobile": self.phone, "templateId": 67890,
            "parameters": [{"name": "Document", "value": "مدارک رانندگی"}],
        })

    @override_settings(DEBUG=True, SITE_PUBLIC_URL="http://127.0.0.1:3005", SMS_IR_REJECTION_TEMPLATE_ID="67890")
    @patch("logistics.sms.urllib.request.urlopen")
    def test_rejection_worker_skips_live_sms_in_local_development(self, opened):
        user = User.objects.get(phone=self.phone)
        event = RealtimeEvent.objects.create(kind="sms.document_rejected", user_id=user.pk, channel="driver")
        drain()
        opened.assert_not_called()
        self.assertFalse(RealtimeEvent.objects.filter(pk=event.pk).exists())
