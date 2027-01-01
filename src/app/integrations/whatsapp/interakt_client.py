"""Sends an approved WhatsApp template through Interakt's public API (POST /v1/public/message/).
Used instead of client.py (Meta's Cloud API) when WHATSAPP_PROVIDER=interakt.
"""

import httpx
import phonenumbers

from app.core.config import settings
from app.core.exceptions import WhatsAppIntegrationError
from app.core.logging import get_logger
from app.integrations.whatsapp.schemas import WhatsAppSendResult

logger = get_logger(__name__)

_SEND_URL = "https://api.interakt.ai/v1/public/message/"


class InteraktClient:
    def _split_phone(self, phone_number: str) -> tuple[str, str]:
        """Interakt takes the country code and the national number separately; we store E.164."""
        try:
            parsed = phonenumbers.parse(phone_number, None)
        except phonenumbers.NumberParseException as exc:
            raise WhatsAppIntegrationError(f"Unreadable phone number {phone_number}: {exc}") from exc
        return f"+{parsed.country_code}", phonenumbers.national_significant_number(parsed)

    async def send_template_message(
        self, phone_number: str, template_name: str, language_code: str, body_values: list[str]
    ) -> WhatsAppSendResult:
        if not settings.interakt_api_key:
            raise WhatsAppIntegrationError("INTERAKT_API_KEY is not configured")

        country_code, national_number = self._split_phone(phone_number)
        body = {
            "countryCode": country_code,
            "phoneNumber": national_number,
            "type": "Template",
            "template": {
                "name": template_name,
                "languageCode": language_code,
                "bodyValues": body_values,
            },
        }
        logger.info("interakt_send_template_request", to=phone_number, template_name=template_name)
        payload = await self._post(body)
        logger.info("interakt_send_template_response", to=phone_number, message_id=payload["id"])
        return WhatsAppSendResult(message_id=payload["id"])

    async def send_text_message(self, phone_number: str, text: str) -> None:
        """A free-form reply. WhatsApp allows it only within 24 hours of the patient's last
        message, which is always the case for the chatbot.
        """
        if not settings.interakt_api_key:
            raise WhatsAppIntegrationError("INTERAKT_API_KEY is not configured")
        country_code, national_number = self._split_phone(phone_number)
        await self._post(
            {
                "countryCode": country_code,
                "phoneNumber": national_number,
                "type": "Text",
                "data": {"message": text},
            },
            require_id=False,
        )

    async def _post(self, body: dict, require_id: bool = True) -> dict:
        headers = {"Authorization": f"Basic {settings.interakt_api_key}"}

        # No retry, for the same reason as the Meta client: there is no idempotency key, so
        # retrying after an ambiguous timeout could message the patient twice.
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(_SEND_URL, json=body, headers=headers)
        except httpx.RequestError as exc:
            logger.error("interakt_request_error", error=str(exc))
            raise WhatsAppIntegrationError(f"Interakt API request failed: {exc}") from exc

        try:
            payload = response.json()
        except ValueError:
            payload = None
        if (
            response.status_code >= 400
            or not isinstance(payload, dict)
            or not payload.get("result")
            or (require_id and not payload.get("id"))
        ):
            logger.error("interakt_request_failed", status_code=response.status_code, body=response.text)
            raise WhatsAppIntegrationError(
                f"Interakt API returned {response.status_code}: {response.text}"
            )
        return payload


interakt_client = InteraktClient()
