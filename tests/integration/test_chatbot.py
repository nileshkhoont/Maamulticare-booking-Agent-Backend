"""The WhatsApp chatbot, from Interakt's webhook to the reply. Sarvam and Interakt are faked."""

import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.integrations.sarvam import chat_client as chat_module
from app.integrations.whatsapp import interakt_client as interakt_module
from app.models.chatbot_message import ChatbotMessage
from app.services import chatbot_service as module

PHONE = "919876543210"


@pytest.fixture
def bot(monkeypatch):
    ask = AsyncMock(return_value={"content": "We are in Nikol, Ahmedabad.", "tool_calls": []})
    send = AsyncMock()
    monkeypatch.setattr(settings, "chatbot_enabled", True)
    monkeypatch.setattr(module.sarvam_chat_client, "complete", ask)
    monkeypatch.setattr(module.interakt_client, "send_text_message", send)
    return ask, send


async def _receive(client: AsyncClient, message_id: str = "m1", phone: str = PHONE, **message):
    fields = {
        "id": message_id,
        "chat_message_type": "CustomerMessage",
        "message_content_type": "Text",
        "message": "Where is the hospital?",
    }
    fields.update(message)
    body = json.dumps(
        {"type": "message_received", "data": {"customer": {"channel_phone_number": phone}, "message": fields}}
    ).encode()
    digest = hmac.new(settings.interakt_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return await client.post(
        "/api/v1/webhooks/interakt", content=body, headers={"Interakt-Signature": f"sha256={digest}"}
    )


@pytest.mark.asyncio
async def test_question_is_answered_and_history_kept(client: AsyncClient, bot):
    ask, send = bot

    assert (await _receive(client)).status_code == 200
    await _receive(client, "m2", message="And the fee?")

    assert send.await_args.args == ("+919876543210", "We are in Nikol, Ahmedabad.")
    messages = ask.await_args.args[0]
    assert messages[0]["role"] == "system"
    assert "Maa MultiCare Hospital" in messages[0]["content"]
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert messages[-1]["content"] == "And the fee?\n\n(Instruction: reply only in English.)"


@pytest.mark.asyncio
async def test_redelivered_message_is_answered_once(client: AsyncClient, bot):
    _, send = bot
    await _receive(client)
    await _receive(client)
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_silent_when_off(client: AsyncClient, bot, monkeypatch):
    ask, send = bot
    monkeypatch.setattr(settings, "chatbot_enabled", False)

    assert (await _receive(client)).status_code == 200

    ask.assert_not_awaited()
    send.assert_not_awaited()
    assert await ChatbotMessage.count() == 0


@pytest.mark.asyncio
async def test_answers_any_number(client: AsyncClient, bot):
    _, send = bot
    await _receive(client, phone="14155552671")
    assert send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message", [{"message_content_type": "Image"}, {"chat_message_type": "PublicApiMessage"}, {"message": ""}]
)
async def test_only_patient_text_is_answered(client: AsyncClient, bot, message):
    _, send = bot
    assert (await _receive(client, **message)).status_code == 200
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_sarvam_failure_sends_fallback(client: AsyncClient, bot):
    ask, send = bot
    ask.side_effect = chat_module.SarvamChatError("down")
    await _receive(client)
    assert "94293 97585" in send.await_args.args[1]


def _fake_transport(monkeypatch, module_, handler):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        module_.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.asyncio
async def test_sarvam_chat_request_and_response(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": " Hello "}}]})

    _fake_transport(monkeypatch, chat_module, handler)

    assert (await chat_module.sarvam_chat_client.complete([{"role": "user", "content": "hi"}]))["content"] == "Hello"
    assert seen[0].headers["api-subscription-key"] == settings.sarvam_chat_api_key
    assert json.loads(seen[0].content)["model"] == "sarvam-105b-conversations"


@pytest.mark.asyncio
async def test_interakt_text_message_body(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"result": True})

    _fake_transport(monkeypatch, interakt_module, handler)

    await interakt_module.interakt_client.send_text_message("+919876543210", "Hello")

    assert json.loads(seen[0].content) == {
        "countryCode": "+91",
        "phoneNumber": "9876543210",
        "type": "Text",
        "data": {"message": "Hello"},
    }
