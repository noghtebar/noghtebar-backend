"""Pattern SMS through the same Melipayamak template metaTest already uses.

bodyId 577506 is the metaTest pattern. Alamut's own pattern is ordered and
not active yet, so login codes are delivered inside that existing template.
"""

import logging
import re
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

PANEL_URL = "http://api.payamak-panel.com/post/Send.asmx/SendByBaseNumber2"
# Shared with metaTest until the Alamut-specific pattern is approved.
DEFAULT_BODY_ID = "577506"


def send_pattern_sms(phone, code):
    username = getattr(settings, "SMS_USERNAME", "") or ""
    password = getattr(settings, "SMS_PASSWORD", "") or ""
    if not username or not password:
        return {"sent": False, "skipped": True}
    body_id = getattr(settings, "SMS_BODY_ID", "") or DEFAULT_BODY_ID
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
        PANEL_URL,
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
