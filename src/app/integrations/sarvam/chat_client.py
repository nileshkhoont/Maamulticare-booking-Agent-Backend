"""Sarvam's text chat API (api.sarvam.ai), used by the WhatsApp chatbot. This is a different
service from the Samvaad voice agents in client.py, with its own API key.
"""

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_CHAT_URL = "https://api.sarvam.ai/v2/chat/completions"


class SarvamChatError(Exception):
    pass


class SarvamChatClient:
    async def complete(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """Returns the assistant message: text in "content", or "tool_calls" to run first."""
        if not settings.sarvam_chat_api_key:
            raise SarvamChatError("SARVAM_CHAT_API_KEY is not configured")

        body = {
            "model": settings.chatbot_model,
            "messages": messages,
            "temperature": 0.2,  # low: answers should stick to the hospital facts
            "max_tokens": 700,
        }
        if tools:
            body["tools"] = tools
        headers = {"api-subscription-key": settings.sarvam_chat_api_key}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(_CHAT_URL, json=body, headers=headers)
        except httpx.RequestError as exc:
            raise SarvamChatError(f"Sarvam chat request failed: {exc}") from exc

        if response.status_code >= 400:
            raise SarvamChatError(f"Sarvam chat returned {response.status_code}: {response.text[:500]}")
        try:
            message = response.json()["choices"][0]["message"]
            content = message.get("content")
            tool_calls = message.get("tool_calls")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise SarvamChatError("Sarvam chat response had no message") from exc
        content = content.strip() if isinstance(content, str) else ""
        if not content and not tool_calls:
            raise SarvamChatError("Sarvam chat returned an empty reply")
        return {"content": content, "tool_calls": tool_calls or []}


sarvam_chat_client = SarvamChatClient()
