"""Interakt as the WhatsApp provider: what gets sent for each event, and the status webhook."""

import hashlib
import hmac
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.integrations.whatsapp.schemas import WhatsAppSendResult
from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.models.person import Person
from app.services import whatsapp_notification_service as module


async def _appointment(notification_type: str, status: str, **extra) -> Appointment:
    person = Person(full_name="Priya Shah", phone_number="+919876543210")
    await person.insert()
    appointment = Appointment(
        person_id=str(person.id),
        appointment_datetime=datetime(2027, 1, 5, 10, 30, tzinfo=UTC),
        status="booked",
        booking_source="inbound_call",
        whatsapp_notification_type=notification_type,
        whatsapp_notification_status=status,
        **extra,
    )
    await appointment.insert()
    return appointment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notification_type", "template_name"),
    [
        ("booked", "appointment_confirmation"),
        ("rescheduled", "appointment_rescheduled"),
        ("cancelled", "appointment_cancelled"),
    ],
)
async def test_each_event_sends_its_interakt_template(
    monkeypatch, business_config: BusinessConfig, notification_type, template_name
):
    fake_interakt = AsyncMock(return_value=WhatsAppSendResult(message_id="msg-1"))
    fake_meta = AsyncMock()
    monkeypatch.setattr(settings, "whatsapp_provider", "interakt")
    monkeypatch.setattr(module.interakt_client, "send_template_message", fake_interakt)
    monkeypatch.setattr(module.whatsapp_client, "send_template_message", fake_meta)
    appointment = await _appointment(notification_type, "pending")

    await module.whatsapp_notification_service.process_pending_appointment(appointment)

    fake_meta.assert_not_awaited()
    fake_interakt.assert_awaited_once_with(
        phone_number="+919876543210",
        template_name=template_name,
        language_code="en",
        body_values=["Priya Shah", "05 Jan 2027", "10:30 AM"],
    )
    assert (await Appointment.get(appointment.id)).whatsapp_message_id == "msg-1"


async def _post(client: AsyncClient, body: bytes, signature: str | None = None):
    if signature is None:
        digest = hmac.new(settings.interakt_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        signature = f"sha256={digest}"
    return await client.post(
        "/api/v1/webhooks/interakt",
        content=body,
        headers={"Content-Type": "application/json", "Interakt-Signature": signature},
    )


def _event(event_type: str, message_id: str, **message) -> bytes:
    return json.dumps({"type": event_type, "data": {"message": {"id": message_id, **message}}}).encode()


@pytest.mark.asyncio
async def test_webhook_applies_delivery_status(client: AsyncClient):
    appointment = await _appointment("booked", "sent", whatsapp_message_id="msg-ok")

    response = await _post(client, _event("message_api_delivered", "msg-ok"))

    assert response.status_code == 200
    assert (await Appointment.get(appointment.id)).whatsapp_notification_status == "delivered"


@pytest.mark.asyncio
async def test_webhook_records_failure_reason(client: AsyncClient):
    appointment = await _appointment("booked", "sent", whatsapp_message_id="msg-bad")

    await _post(client, _event("message_api_failed", "msg-bad", channel_failure_reason="Not on WhatsApp"))

    refreshed = await Appointment.get(appointment.id)
    assert refreshed.whatsapp_notification_status == "failed"
    assert refreshed.whatsapp_notification_error == "Not on WhatsApp"


@pytest.mark.asyncio
async def test_webhook_rejects_bad_signature(client: AsyncClient):
    response = await _post(client, _event("message_api_read", "msg-1"), signature="sha256=wrong")
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [b"{not json", b"[]", b'{"type": "message_received"}', b'{"type": "message_api_read", "data": null}'],
)
async def test_webhook_answers_200_for_events_it_does_not_use(client: AsyncClient, body):
    assert (await _post(client, body)).status_code == 200
