"""Send one-time login codes through the configured template SMS provider."""

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

MELIPAYAMAK_URL = "https://api.payamak-panel.com/post/Send.asmx/SendByBaseNumber2"
SMS_IR_URL = "https://api.sms.ir/v1/send/verify"
# Shared with metaTest until the Alamut-specific pattern is approved.
DEFAULT_BODY_ID = "577506"


def send_pattern_sms(phone, code, *, template_id=None):
    provider = settings.SMS_PROVIDER
    if provider == "smsir":
        return _send_sms_ir(phone, code, template_id)
    if provider == "melipayamak":
        return _send_melipayamak(phone, code, template_id)
    logger.warning("Unsupported login SMS provider")
    return {"sent": False, "error": "not_configured"}


def _send_sms_ir(phone, code, template_id):
    api_key = settings.SMS_IR_API_KEY
    parameter = settings.SMS_IR_CODE_PARAMETER
    try:
        template_id = template_id or int(settings.SMS_IR_TEMPLATE_ID)
    except ValueError:
        template_id = 0
    if not api_key or not parameter or template_id <= 0:
        logger.warning("SMS.ir login template is not configured")
        return {"sent": False, "error": "not_configured"}

    payload = {
        "mobile": phone,
        "templateId": template_id,
        "parameters": [{"name": parameter, "value": str(code)}],
    }
    request = urllib.request.Request(
        SMS_IR_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    request.add_unredirected_header("X-API-KEY", api_key)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.loads(response.read())
    except (urllib.error.URLError, OSError):
        logger.warning("SMS.ir verification request failed")
        return {"sent": False, "error": "unreachable"}
    except ValueError:
        logger.warning("SMS.ir returned invalid JSON")
        return {"sent": False, "error": "invalid_response"}

    if not isinstance(result, dict):
        return {"sent": False, "error": "invalid_response"}
    if result.get("status") != 1:
        logger.warning("SMS.ir rejected the verification request")
        return {"sent": False, "error": "rejected"}
    data = result.get("data")
    message_id = data.get("messageId") if isinstance(data, dict) else None
    if type(message_id) is not int or message_id <= 0:
        logger.warning("SMS.ir returned no valid message ID")
        return {"sent": False, "error": "invalid_response"}
    return {"sent": True, "provider_id": str(message_id)}


def _send_melipayamak(phone, code, template_id):
    username = getattr(settings, "SMS_USERNAME", "") or ""
    password = getattr(settings, "SMS_PASSWORD", "") or ""
    if not username or not password:
        return {"sent": False, "skipped": True}
    body_id = template_id or getattr(settings, "SMS_BODY_ID", "") or DEFAULT_BODY_ID
    payload = urllib.parse.urlencode(
        {
            "username": username,
            "password": password,
            "text": str(code),
            "to": phone,
            "bodyId": body_id,
        }
    ).encode()
    request = urllib.request.Request(
        MELIPAYAMAK_URL,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("pattern sms failed for %s: %s", phone, exc)
        return {"sent": False, "error": "unreachable"}
    match = re.search(r"<string[^>]*>(.*?)</string>", raw, re.S)
    result = (match.group(1) if match else raw).strip()
    if len(result) > 15:
        return {"sent": True, "provider_id": result[:40]}
    logger.warning("pattern sms rejected for %s: %s", phone, result[:80])
    return {"sent": False, "error": "rejected"}
