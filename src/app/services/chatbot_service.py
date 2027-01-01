"""Answers patients' typed WhatsApp messages (questions only: it cannot book, reschedule or
cancel). Interakt delivers the message to our webhook, Sarvam writes the answer from the hospital
facts in prompts/whatsapp_chatbot_prompt.txt, and Interakt sends it back.

Off unless CHATBOT_ENABLED=true; when on, it answers everyone who sends a text message.
"""

from datetime import timedelta
from pathlib import Path

from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.core.exceptions import WhatsAppIntegrationError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.integrations.sarvam.chat_client import SarvamChatError, sarvam_chat_client
from app.integrations.whatsapp.interakt_client import interakt_client
from app.models.chatbot_message import ChatbotMessage

logger = get_logger(__name__)

_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "whatsapp_chatbot_prompt.txt"
_HISTORY_MESSAGES = 10
_MAX_REPLIES_PER_HOUR = 30  # per number: stops a loop or a flood from running up charges
_MAX_INCOMING_CHARS = 1000
_MAX_REPLY_CHARS = 4000  # WhatsApp's text limit is 4096
_FALLBACK_REPLY = "Sorry, I cannot answer right now. Please call +91 94293 97585."


class ChatbotService:
    async def handle_incoming(self, phone_number: str, message_id: str, text: str) -> None:
        """phone_number is digits with the country code, as Interakt sends it."""
        phone = "+" + phone_number.lstrip("+")
        if not settings.chatbot_enabled:
            return

        try:
            await ChatbotMessage(
                phone_number=phone, role="user", text=text[:_MAX_INCOMING_CHARS], provider_message_id=message_id
            ).insert()
        except DuplicateKeyError:
            return

        recent_replies = await ChatbotMessage.find(
            ChatbotMessage.phone_number == phone,
            ChatbotMessage.role == "assistant",
            ChatbotMessage.created_at >= utcnow() - timedelta(hours=1),
        ).count()
        if recent_replies >= _MAX_REPLIES_PER_HOUR:
            logger.warning("chatbot_rate_limited")
            return

        history = (
            await ChatbotMessage.find(
                ChatbotMessage.phone_number == phone,
                ChatbotMessage.created_at >= utcnow() - timedelta(hours=24),
            )
            .sort(-ChatbotMessage.created_at)
            .limit(_HISTORY_MESSAGES)
            .to_list()
        )
        messages = [{"role": "system", "content": _PROMPT_PATH.read_text(encoding="utf-8")}]
        messages += [{"role": item.role, "content": item.text} for item in reversed(history)]

        try:
            reply = (await sarvam_chat_client.complete(messages))[:_MAX_REPLY_CHARS]
        except SarvamChatError as exc:
            logger.error("chatbot_answer_failed", error=str(exc))
            reply = _FALLBACK_REPLY

        try:
            await interakt_client.send_text_message(phone, reply)
        except WhatsAppIntegrationError as exc:
            logger.error("chatbot_reply_not_sent", error=str(exc))
            return
        await ChatbotMessage(phone_number=phone, role="assistant", text=reply).insert()


chatbot_service = ChatbotService()
