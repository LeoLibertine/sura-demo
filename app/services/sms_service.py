import asyncio
import logging
import re

from app.config import settings

logger = logging.getLogger(__name__)

_client = None


def get_client():
    global _client
    if _client is None and settings.twilio_account_sid and settings.twilio_auth_token:
        from twilio.rest import Client
        _client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
    return _client


def normalize_phone_mx(phone: str) -> str:
    """
    Normalize a Mexican phone number to E.164 format.
    Examples:
        "5538699300"     → "+525538699300"
        "55 3869 9300"   → "+525538699300"
        "+525538699300"  → "+525538699300"
        "+15551234567"   → "+15551234567"  (non-MX, leave as-is)
    """
    digits = re.sub(r"[^\d+]", "", phone)
    if digits.startswith("+"):
        return digits
    # Remove leading country code if someone typed 52... without +
    if digits.startswith("52") and len(digits) == 12:
        return f"+{digits}"
    # 10-digit Mexican number
    if len(digits) == 10:
        return f"+52{digits}"
    # Fallback: prepend + and hope for the best
    return f"+{digits}"


class SmsService:

    def __init__(self):
        self.client = get_client()
        self.from_number = settings.twilio_phone_number

    async def send_sms(self, to_phone: str, body: str) -> bool:
        if not self.client:
            logger.warning("Twilio not configured — skipping SMS to %s", to_phone)
            return False
        if not to_phone:
            logger.warning("No phone number provided — skipping SMS")
            return False
        if not self.from_number:
            logger.warning("No Twilio phone number configured — skipping SMS")
            return False

        normalized = normalize_phone_mx(to_phone)

        try:
            loop = asyncio.get_event_loop()
            message = await loop.run_in_executor(
                None,
                lambda: self.client.messages.create(
                    body=body,
                    from_=self.from_number,
                    to=normalized,
                ),
            )
            logger.info("SMS sent to %s (SID: %s)", normalized, message.sid)
            return True
        except Exception as e:
            logger.error("Failed to send SMS to %s: %s", normalized, e)
            return False
