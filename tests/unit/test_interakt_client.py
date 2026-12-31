import json

import httpx
import pytest

from app.core.config import settings
from app.core.exceptions import WhatsAppIntegrationError
from app.integrations.whatsapp import interakt_client as module


def _fake_transport(monkeypatch, handler) -> None:
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )


async def _send(phone_number: str = "+919876543210"):
    return await module.interakt_client.send_template_message(
        phone_number=phone_number,
        template_name="appointment_confirmation",
        language_code="en",
        body_values=["Priya Shah", "05 Jan 2027", "10:30 AM"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phone_number", "country_code", "national_number"),
    [("+919876543210", "+91", "9876543210"), ("+14155552671", "+1", "4155552671")],
)
async def test_send_builds_expected_request(monkeypatch, phone_number, country_code, national_number):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"result": True, "message": "ok", "id": "msg-1"})

    _fake_transport(monkeypatch, handler)
    result = await _send(phone_number)

    assert result.message_id == "msg-1"
    assert str(seen[0].url) == "https://api.interakt.ai/v1/public/message/"
    assert seen[0].headers["Authorization"] == f"Basic {settings.interakt_api_key}"
    body = json.loads(seen[0].content)
    assert body["countryCode"] == country_code
    assert body["phoneNumber"] == national_number
    assert body["type"] == "Template"
    assert body["template"] == {
        "name": "appointment_confirmation",
        "languageCode": "en",
        "bodyValues": ["Priya Shah", "05 Jan 2027", "10:30 AM"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"result": False, "message": "bad template"}),
        httpx.Response(200, json={"result": False, "message": "opted out"}),
        httpx.Response(200, json={"result": True}),
        httpx.Response(502, text="<html>bad gateway</html>"),
    ],
)
async def test_send_failure_raises(monkeypatch, response):
    _fake_transport(monkeypatch, lambda request: response)
    with pytest.raises(WhatsAppIntegrationError):
        await _send()


@pytest.mark.asyncio
async def test_send_without_api_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "interakt_api_key", None)
    with pytest.raises(WhatsAppIntegrationError):
        await _send()
