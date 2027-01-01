"""Zarna, the WhatsApp chat assistant: answers questions and books, reschedules and cancels.
Interakt delivers the patient's message to our webhook, Sarvam writes the reply following
prompts/whatsapp_chatbot_prompt.txt (using services/chatbot_tools.py for appointments), and
Interakt sends it back.

Off unless CHATBOT_ENABLED=true; when on, it answers everyone who sends a text message.
"""

import json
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
from app.services.chatbot_language import reply_language
from app.services.chatbot_tools import TOOLS, ChatbotTools

logger = get_logger(__name__)

_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "whatsapp_chatbot_prompt.txt"
_HISTORY_MESSAGES = 24
_MAX_TOOL_ROUNDS = 5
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

        incoming = ChatbotMessage(
            phone_number=phone, role="user", text=text[:_MAX_INCOMING_CHARS], provider_message_id=message_id
        )
        try:
            await incoming.insert()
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
                {"role": {"$in": ["user", "assistant"]}},
                ChatbotMessage.created_at >= utcnow() - timedelta(hours=24),
            )
            .sort(-ChatbotMessage.created_at)
            .limit(_HISTORY_MESSAGES)
            .to_list()
        )
        tools = ChatbotTools(phone, incoming.created_at)
        instructions = _PROMPT_PATH.read_text(encoding="utf-8") + "\n" + await tools.current_details()
        messages = [{"role": "system", "content": instructions}]
        messages += [{"role": item.role, "content": item.text} for item in reversed(history)]
        language = reply_language([item.text for item in reversed(history) if item.role == "user"])
        if language:
            # Put on the latest message, where the model heeds it. Not stored.
            messages[-1]["content"] += f"\n\n(Instruction: reply only in {language}.)"

        try:
            reply = (await self._answer(messages, tools))[:_MAX_REPLY_CHARS]
        except SarvamChatError as exc:
            logger.error("chatbot_answer_failed", error=str(exc))
            reply = _FALLBACK_REPLY

        try:
            await interakt_client.send_text_message(phone, reply)
        except WhatsAppIntegrationError as exc:
            logger.error("chatbot_reply_not_sent", error=str(exc))
            return
        await ChatbotMessage(phone_number=phone, role="assistant", text=reply).insert()

    async def _answer(self, messages: list[dict], tools: ChatbotTools) -> str:
        """Runs the tools the model asks for until it has something to say to the patient."""
        for _ in range(_MAX_TOOL_ROUNDS):
            answer = await sarvam_chat_client.complete(messages, TOOLS)
            if not answer["tool_calls"]:
                return answer["content"]
            messages.append({"role": "assistant", "content": answer["content"], "tool_calls": answer["tool_calls"]})
            for call in answer["tool_calls"]:
                try:
                    name = call["function"]["name"]
                    arguments = json.loads(call["function"]["arguments"] or "{}")
                    call_id = call["id"]
                    assert isinstance(arguments, dict)
                except (KeyError, TypeError, ValueError, AssertionError) as exc:
                    raise SarvamChatError("Sarvam sent an unreadable tool call") from exc
                result = await tools.run(name, arguments)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)})
        raise SarvamChatError("Too many tool calls for one message")


chatbot_service = ChatbotService()
