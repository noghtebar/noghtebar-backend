"""Send transactional messages through the configured template SMS provider."""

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


def send_pattern_sms(phone, code):
    provider = settings.SMS_PROVIDER
    if provider == "smsir":
        return _send_sms_ir(phone, code, settings.SMS_IR_TEMPLATE_ID, settings.SMS_IR_CODE_PARAMETER)
    if provider == "melipayamak":
        return _send_melipayamak(phone, code, settings.SMS_BODY_ID or DEFAULT_BODY_ID)
    logger.warning("Unsupported login SMS provider")
    return {"sent": False, "error": "not_configured"}


def send_document_rejection_sms(phone, document):
    if settings.SMS_PROVIDER == "smsir" and settings.SMS_IR_REJECTION_TEMPLATE_ID:
        return _send_sms_ir(
            phone, document, settings.SMS_IR_REJECTION_TEMPLATE_ID, settings.SMS_IR_REJECTION_PARAMETER,
        )
    if settings.SMS_PROVIDER == "melipayamak" and settings.SMS_REJECTION_BODY_ID:
        return _send_melipayamak(phone, document, settings.SMS_REJECTION_BODY_ID)
    return {"sent": False, "error": "not_configured"}


def _send_sms_ir(phone, value, template_id, parameter):
    api_key = settings.SMS_IR_API_KEY
    try:
        template_id = int(template_id)
    except (TypeError, ValueError):
        template_id = 0
    if not api_key or not parameter or template_id <= 0:
        logger.warning("SMS.ir template is not configured")
        return {"sent": False, "error": "not_configured"}

    payload = {
        "mobile": phone,
        "templateId": template_id,
        "parameters": [{"name": parameter, "value": str(value)}],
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


def _send_melipayamak(phone, value, body_id):
    username = getattr(settings, "SMS_USERNAME", "") or ""
    password = getattr(settings, "SMS_PASSWORD", "") or ""
    if not username or not password:
        return {"sent": False, "skipped": True}
    payload = urllib.parse.urlencode(
        {
            "username": username,
            "password": password,
            "text": str(value),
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
    except (urllib.error.URLError, TimeoutError, OSError):
        logger.warning("Melipayamak template request failed")
        return {"sent": False, "error": "unreachable"}
    match = re.search(r"<string[^>]*>(.*?)</string>", raw, re.S)
    result = (match.group(1) if match else raw).strip()
    if len(result) > 15:
        return {"sent": True, "provider_id": result[:40]}
    logger.warning("Melipayamak rejected the template request")
    return {"sent": False, "error": "rejected"}
