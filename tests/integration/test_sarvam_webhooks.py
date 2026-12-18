"""Sarvam's after-call webhooks: outbound (our URL token) and inbound (Sarvam's signature).

Payload shapes follow Sarvam's documented webhook payloads (instant-outbound webhook-payload and
deployments webhook-payload, fetched 2026-12-15). Sarvam's API itself is faked (conftest.py).
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from tests.sarvam_helpers import (
    inbound_payload,
    outbound_payload,
    post_inbound_webhook,
    post_outbound_webhook,
    sign_inbound,
)

from app.core.config import settings
from app.core.constants import AppointmentStatus, BookingSource
from app.models.appointment import Appointment
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person

PHONE = "+919510211376"


async def _person(phone: str = PHONE) -> Person:
    person = Person(phone_number=phone, full_name="Test Patient")
    await person.insert()
    return person


async def _schedule(person: Person, purpose: str = "admin_scheduled", attempt: int = 1, **extra) -> CallSchedule:
    schedule = CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC),
        call_purpose=purpose,
        requested_by="admin",
        status="in_progress",
        attempt_number=attempt,
        dispatched_at=datetime.now(UTC),
        provider="sarvam",
        provider_call_id=f"attempt-{attempt}-{purpose}",
        **extra,
    )
    await schedule.insert()
    return schedule


# --- outbound: authentication ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbound_rejects_wrong_token(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-x", str(schedule.id))
    response = await post_outbound_webhook(client, payload, token="0" * 64)
    assert response.status_code == 401
    assert await Call.find_all().count() == 0


@pytest.mark.asyncio
async def test_outbound_token_is_bound_to_the_attempt(client: AsyncClient):
    """A token issued for attempt 1 can't be replayed as attempt 2."""
    from app.integrations.sarvam.webhook_security import make_outbound_token

    schedule = await _schedule(await _person(), attempt=2)
    payload = outbound_payload("attempt-x", str(schedule.id), attempt_number=2)
    response = await post_outbound_webhook(client, payload, token=make_outbound_token(str(schedule.id), 1))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_outbound_rejects_missing_token(client: AsyncClient):
    response = await client.post(
        "/api/v1/webhooks/sarvam/outbound", content=b"{}", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401


# --- outbound: connected calls --------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbound_connected_success_records_call_and_completes_schedule(client: AsyncClient, fake_sarvam):
    person = await _person()
    schedule = await _schedule(person)
    fake_sarvam.add_transcript(
        "20261215/i-1", [("assistant", "નમસ્તે! હું ડૉ. શ્યાણીની આસિસ્ટન્ટ છું."), ("user", "હા, બોલો.")]
    )
    payload = outbound_payload(
        "attempt-1-admin_scheduled", str(schedule.id), interaction_id="20261215/i-1", duration=45
    )
    response = await post_outbound_webhook(client, payload)
    assert response.status_code == 200

    call = await Call.find_one(Call.provider_call_id == "attempt-1-admin_scheduled")
    assert call.provider == "sarvam"
    assert call.provider_conversation_id == "20261215/i-1"
    assert call.call_schedule_id == str(schedule.id)
    assert call.person_id == str(person.id)
    assert call.call_type == "outbound_admin_scheduled"
    assert call.direction == "outbound"
    assert call.call_status == "answered"
    assert call.outcome == "success"
    assert call.duration_seconds == 45
    assert call.transcript_summary.startswith("outcome: appointment_booked")
    # Original-language transcript from Sarvam's transcripts API, roles mapped to agent/user.
    assert call.transcript == "agent: નમસ્તે! હું ડૉ. શ્યાણીની આસિસ્ટન્ટ છું.\nuser: હા, બોલો."
    assert call.recording_url is None
    assert call.end_time - call.start_time == timedelta(seconds=45)

    updated = await CallSchedule.get(schedule.id)
    assert updated.status == "completed"
    assert updated.provider_conversation_id == "20261215/i-1"


@pytest.mark.asyncio
async def test_outbound_transcript_falls_back_to_webhook_text(client: AsyncClient, fake_sarvam):
    fake_sarvam.transcript_error = True
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-fb", str(schedule.id), transcript=[("agent", "Hello"), ("user", "Yes")])
    await post_outbound_webhook(client, payload)
    call = await Call.find_one(Call.provider_call_id == "attempt-fb")
    assert call.transcript == "agent: Hello\nuser: Yes"


@pytest.mark.asyncio
async def test_outbound_callback_requested_is_busy_and_completed(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-cb", str(schedule.id), disposition="CALLBACK_SCHEDULED")
    await post_outbound_webhook(client, payload)
    call = await Call.find_one(Call.provider_call_id == "attempt-cb")
    assert call.call_status == "busy"
    assert call.outcome == "callback_requested"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.asyncio
async def test_outbound_silent_patient_is_no_answer_and_retried(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload(
        "attempt-silent", str(schedule.id), disposition="NO_RESPONSE", transcript=[("agent", "Namaste? Hello?")]
    )
    await post_outbound_webhook(client, payload)
    call = await Call.find_one(Call.provider_call_id == "attempt-silent")
    assert call.call_status == "no_answer"
    assert call.outcome == "no_response"
    updated = await CallSchedule.get(schedule.id)
    assert updated.status == "pending"
    assert updated.attempt_number == 2


@pytest.mark.asyncio
async def test_outbound_silent_on_last_attempt_is_no_response(client: AsyncClient):
    attempt = settings.scheduled_call_retry_max_attempts
    schedule = await _schedule(await _person(), attempt=attempt)
    payload = outbound_payload(
        "attempt-last", str(schedule.id), attempt_number=attempt, disposition="NO_DECISION", transcript=[("agent", "Hello?")]
    )
    await post_outbound_webhook(client, payload)
    assert (await CallSchedule.get(schedule.id)).status == "no_response"


@pytest.mark.asyncio
async def test_outbound_no_decision_but_patient_spoke_is_completed(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-nd", str(schedule.id), disposition="NO_DECISION")
    await post_outbound_webhook(client, payload)
    call = await Call.find_one(Call.provider_call_id == "attempt-nd")
    assert call.call_status == "answered"
    assert call.outcome == "no_decision"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.asyncio
async def test_outbound_voicemail_is_retried(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-vm", str(schedule.id), disposition="VOICEMAIL")
    await post_outbound_webhook(client, payload)
    call = await Call.find_one(Call.provider_call_id == "attempt-vm")
    assert call.call_status == "no_answer"
    assert call.outcome == "voicemail"
    assert (await CallSchedule.get(schedule.id)).status == "pending"


@pytest.mark.asyncio
async def test_outbound_without_disposition_decides_by_silence(client: AsyncClient):
    spoke = await _schedule(await _person())
    await post_outbound_webhook(client, outbound_payload("attempt-nodisp-1", str(spoke.id), disposition=None))
    call = await Call.find_one(Call.provider_call_id == "attempt-nodisp-1")
    assert call.call_status == "answered"
    assert call.outcome is None
    assert (await CallSchedule.get(spoke.id)).status == "completed"

    silent = await _schedule(await _person("+917600181441"))
    await post_outbound_webhook(
        client, outbound_payload("attempt-nodisp-2", str(silent.id), disposition=None, transcript=[("agent", "Hello?")])
    )
    call = await Call.find_one(Call.provider_call_id == "attempt-nodisp-2")
    assert call.call_status == "no_answer"
    assert (await CallSchedule.get(silent.id)).status == "pending"


# --- outbound: not connected ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected", [("no_answer", "no_answer"), ("busy", "line_busy"), ("failed", "failed")]
)
async def test_outbound_not_connected_statuses(client: AsyncClient, status: str, expected: str):
    schedule = await _schedule(await _person())
    response = await post_outbound_webhook(client, outbound_payload(f"attempt-{status}", str(schedule.id), status=status))
    assert response.status_code == 200
    call = await Call.find_one(Call.provider_call_id == f"attempt-{status}")
    assert call.call_status == expected
    assert call.outcome is None
    assert call.provider_conversation_id is None
    updated = await CallSchedule.get(schedule.id)
    assert updated.status == "pending"  # retried
    assert updated.attempt_number == 2


@pytest.mark.asyncio
async def test_outbound_not_connected_on_last_attempt_is_missed(client: AsyncClient):
    attempt = settings.scheduled_call_retry_max_attempts
    schedule = await _schedule(await _person(), attempt=attempt)
    await post_outbound_webhook(
        client, outbound_payload("attempt-na", str(schedule.id), attempt_number=attempt, status="no_answer")
    )
    assert (await CallSchedule.get(schedule.id)).status == "missed"


@pytest.mark.asyncio
async def test_late_webhook_for_earlier_attempt_does_not_settle_the_retry(client: AsyncClient):
    """Attempt 1's webhook arrives after attempt 2 is already ringing: it gets its call record but
    must not touch the schedule (attempt 2 is still in progress)."""
    schedule = await _schedule(await _person(), attempt=2)
    await post_outbound_webhook(client, outbound_payload("attempt-old", str(schedule.id), attempt_number=1, status="no_answer"))
    assert await Call.find_one(Call.provider_call_id == "attempt-old") is not None
    updated = await CallSchedule.get(schedule.id)
    assert updated.status == "in_progress"
    assert updated.attempt_number == 2
    assert updated.provider_call_id == "attempt-2-admin_scheduled"


@pytest.mark.asyncio
async def test_repeated_delivery_updates_instead_of_duplicating(client: AsyncClient):
    schedule = await _schedule(await _person())
    payload = outbound_payload("attempt-dup", str(schedule.id))
    await post_outbound_webhook(client, payload)
    await post_outbound_webhook(client, payload)
    assert await Call.find(Call.provider_call_id == "attempt-dup").count() == 1
    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.asyncio
async def test_outbound_web_enquiry_and_reminder_call_types(client: AsyncClient):
    web = await _schedule(await _person(), purpose="web_enquiry")
    await post_outbound_webhook(client, outbound_payload("attempt-web", str(web.id), app_id="web-app"))
    assert (await Call.find_one(Call.provider_call_id == "attempt-web")).call_type == "outbound_web_enquiry"

    reminder = await _schedule(await _person("+917600181441"), purpose="appointment_reminder_day_before")
    await post_outbound_webhook(
        client,
        outbound_payload("attempt-rem", str(reminder.id), disposition="NO_RESPONSE", transcript=[("agent", "Hello?")]),
    )
    call = await Call.find_one(Call.provider_call_id == "attempt-rem")
    assert call.call_type == "outbound_reminder"
    # Reminders are never retried by this rule: connected = completed.
    assert (await CallSchedule.get(reminder.id)).status == "completed"


@pytest.mark.asyncio
async def test_unreadable_outbound_payload_is_accepted(client: AsyncClient):
    schedule = await _schedule(await _person())
    response = await client.post(
        "/api/v1/webhooks/sarvam/outbound",
        params={"s": str(schedule.id), "t": "anything"},
        content=json.dumps({"unexpected": True}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert await Call.find_all().count() == 0


# --- appointment linking --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbound_links_appointment_booked_with_call_ref(client: AsyncClient):
    person = await _person()
    schedule = await _schedule(person)
    appointment = Appointment(
        person_id=str(person.id),
        appointment_datetime=datetime.now(UTC) + timedelta(days=3),
        status=AppointmentStatus.booked,
        booking_source=BookingSource.admin_scheduled_call,
        pending_call_ref=str(schedule.id),
    )
    await appointment.insert()
    await post_outbound_webhook(client, outbound_payload("attempt-link", str(schedule.id)))
    call = await Call.find_one(Call.provider_call_id == "attempt-link")
    assert (await Appointment.get(appointment.id)).created_by_call_id == str(call.id)


@pytest.mark.asyncio
async def test_inbound_links_appointments_by_interaction_id_even_when_calls_overlap(client: AsyncClient):
    """Two overlapping inbound calls from the same person, each booking its own appointment: the
    Interaction ID stored at booking time links each to its own call."""
    person = await _person()
    now = datetime.now(UTC)
    a = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source=BookingSource.inbound_call,
        pending_call_ref="20261215/in-a",
    )
    b = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(days=2),
        status=AppointmentStatus.booked,
        booking_source=BookingSource.inbound_call,
        pending_call_ref="20261215/in-b",
    )
    await a.insert()
    await b.insert()
    await post_inbound_webhook(client, inbound_payload("20261215/in-a", PHONE, duration=600))
    await post_inbound_webhook(client, inbound_payload("20261215/in-b", PHONE, duration=600))
    call_a = await Call.find_one(Call.provider_conversation_id == "20261215/in-a")
    call_b = await Call.find_one(Call.provider_conversation_id == "20261215/in-b")
    assert (await Appointment.get(a.id)).created_by_call_id == str(call_a.id)
    assert (await Appointment.get(b.id)).created_by_call_id == str(call_b.id)


# --- inbound ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inbound_rejects_missing_or_bad_signature(client: AsyncClient):
    payload = inbound_payload("20261215/in-x", PHONE)
    assert (await post_inbound_webhook(client, payload, sign=False)).status_code == 401
    body = json.dumps(payload).encode()
    bad = sign_inbound(body, secret="whsec_wrong")
    response = await client.post(
        "/api/v1/webhooks/sarvam/inbound", content=body, headers={"Content-Type": "application/json", **bad}
    )
    assert response.status_code == 401
    assert await Call.find_all().count() == 0


@pytest.mark.asyncio
async def test_inbound_rejects_stale_timestamp(client: AsyncClient):
    payload = inbound_payload("20261215/in-old", PHONE)
    body = json.dumps(payload).encode()
    old = sign_inbound(body, timestamp=int(datetime.now(UTC).timestamp()) - 600)
    response = await client.post(
        "/api/v1/webhooks/sarvam/inbound", content=body, headers={"Content-Type": "application/json", **old}
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_inbound_creates_person_and_call(client: AsyncClient, fake_sarvam):
    fake_sarvam.transcript_error = True  # use the webhook's own transcript (Indic text first)
    payload = inbound_payload("20261215/in-1", "07600181441", disposition="CALLBACK_SCHEDULED")
    response = await post_inbound_webhook(client, payload)
    assert response.status_code == 200

    call = await Call.find_one(Call.provider_conversation_id == "20261215/in-1")
    assert call.call_type == "inbound"
    assert call.direction == "inbound"
    assert call.call_status == "answered"
    assert call.outcome == "callback_requested"
    assert call.provider == "sarvam"
    assert call.transcript == "agent: નમસ્તે!\nuser: Hello"
    assert call.transcript_summary.startswith("outcome: info_only")
    assert call.start_time == datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
    assert call.end_time == datetime(2026, 12, 15, 6, 1, tzinfo=UTC)

    # Sarvam's 0-prefixed number is stored in the usual +91 form.
    person = await Person.find_one(Person.phone_number == "+917600181441")
    assert str(person.id) == call.person_id


@pytest.mark.asyncio
async def test_inbound_repeated_delivery_updates_in_place(client: AsyncClient):
    payload = inbound_payload("20261215/in-dup", PHONE)
    await post_inbound_webhook(client, payload)
    await post_inbound_webhook(client, payload)
    assert await Call.find(Call.provider_conversation_id == "20261215/in-dup").count() == 1
