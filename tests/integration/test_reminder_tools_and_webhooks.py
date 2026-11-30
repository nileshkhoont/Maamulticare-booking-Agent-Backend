from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.constants import (
    AppointmentStatus,
    CallOutcome,
    CallPurpose,
    CallScheduleStatus,
    CallStatus,
    CallType,
    RequestedBy,
)
from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person

TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}
WEBHOOK_HEADERS = {"X-Webhook-Secret": settings.edesy_webhook_secret}


@pytest.mark.asyncio
async def test_record_confirmation_night_response_no_status_change(
    client: AsyncClient, business_config: BusinessConfig
):
    now = datetime.now(UTC)
    person = Person(full_name="Night Person", phone_number="+919876543301")
    await person.insert()

    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt.insert()

    sched = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        appointment_datetime=apt.appointment_datetime,
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-night-123",
        attempt_number=1,
    )
    await sched.insert()

    resp = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543301",
            "edesy_call_id": "call-night-123",
            "response": "confirmed",
        },
        headers=TOOL_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["appointment_id"] == str(apt.id)
    assert body["data"]["status"] == "booked"  # Night call does NOT change status!
    assert body["data"]["response_recorded"] == "confirmed"

    updated_apt = await Appointment.get(apt.id)
    assert updated_apt.day_before_response == "confirmed"
    assert updated_apt.day_before_responded_at is not None
    assert updated_apt.status == AppointmentStatus.booked
    assert updated_apt.confirmed_at is None


@pytest.mark.asyncio
async def test_record_confirmation_morning_booked_and_rescheduled_to_confirmed(
    client: AsyncClient, business_config: BusinessConfig
):
    now = datetime.now(UTC)
    person = Person(full_name="Morning Person", phone_number="+919876543302")
    await person.insert()

    # 1. Booked -> Confirmed
    apt_booked = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(hours=3),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt_booked.insert()

    sched_1 = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_booked.id),
        appointment_datetime=apt_booked.appointment_datetime,
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-morning-booked-1",
        attempt_number=1,
    )
    await sched_1.insert()

    resp1 = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543302",
            "edesy_call_id": "call-morning-booked-1",
            "response": "confirmed",
        },
        headers=TOOL_HEADERS,
    )
    assert resp1.status_code == 200
    assert resp1.json()["data"]["status"] == "confirmed"

    apt_after_1 = await Appointment.get(apt_booked.id)
    assert apt_after_1.status == AppointmentStatus.confirmed
    assert apt_after_1.confirmed_at is not None
    assert apt_after_1.confirmed_by_call_id == "call-morning-booked-1"
    assert apt_after_1.morning_response == "confirmed"

    # Idempotency check: sending confirmation again remains confirmed and succeeds
    resp1_again = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543302",
            "edesy_call_id": "call-morning-booked-1",
            "response": "confirmed",
        },
        headers=TOOL_HEADERS,
    )
    assert resp1_again.status_code == 200
    assert resp1_again.json()["success"] is True
    assert resp1_again.json()["data"]["status"] == "confirmed"

    # 2. Rescheduled -> Confirmed
    apt_rescheduled = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(hours=4),
        status=AppointmentStatus.rescheduled,
        booking_source="inbound_call",
    )
    await apt_rescheduled.insert()

    sched_2 = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_rescheduled.id),
        appointment_datetime=apt_rescheduled.appointment_datetime,
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-morning-resched-2",
        attempt_number=1,
    )
    await sched_2.insert()

    resp2 = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543302",
            "edesy_call_id": "call-morning-resched-2",
            "response": "confirmed",
        },
        headers=TOOL_HEADERS,
    )
    assert resp2.status_code == 200
    assert resp2.json()["data"]["status"] == "confirmed"

    apt_after_2 = await Appointment.get(apt_rescheduled.id)
    assert apt_after_2.status == AppointmentStatus.confirmed


@pytest.mark.asyncio
async def test_record_confirmation_wants_cancel_and_cancels_siblings(
    client: AsyncClient, business_config: BusinessConfig
):
    now = datetime.now(UTC)
    person = Person(full_name="Cancel Person", phone_number="+919876543303")
    await person.insert()

    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(hours=5),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt.insert()

    # Attempt 1 (in-progress call)
    sched_1 = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-morning-cancel-1",
        attempt_number=1,
    )
    await sched_1.insert()

    # Attempt 2 (pre-created or future retry attempt that is pending)
    sched_2 = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        scheduled_at=now + timedelta(minutes=30),
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
        attempt_number=2,
    )
    await sched_2.insert()

    resp = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543303",
            "edesy_call_id": "call-morning-cancel-1",
            "response": "wants_cancel",
        },
        headers=TOOL_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["status"] == "booked"  # status unchanged

    updated_apt = await Appointment.get(apt.id)
    assert updated_apt.morning_response == "wants_cancel"
    assert updated_apt.needs_followup is True
    assert updated_apt.status == AppointmentStatus.booked

    # Sibling pending schedule (attempt 2) MUST be cancelled
    updated_sched_2 = await CallSchedule.get(sched_2.id)
    assert updated_sched_2.status == CallScheduleStatus.cancelled


@pytest.mark.asyncio
async def test_record_confirmation_refused_on_cancelled_or_missing_appointment(
    client: AsyncClient, business_config: BusinessConfig
):
    now = datetime.now(UTC)
    person = Person(full_name="Refused Person", phone_number="+919876543304")
    await person.insert()

    apt_cancelled = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(hours=2),
        status=AppointmentStatus.cancelled,
        booking_source="inbound_call",
    )
    await apt_cancelled.insert()

    sched = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_cancelled.id),
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-refused-123",
        attempt_number=1,
    )
    await sched.insert()

    resp = await client.post(
        "/api/v1/agent-tools/record-confirmation",
        json={
            "phone_number": "+919876543304",
            "edesy_call_id": "call-refused-123",
            "response": "confirmed",
        },
        headers=TOOL_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is False
    assert "no longer active" in resp.json()["message"]


@pytest.mark.asyncio
async def test_webhook_links_reminder_call_and_sets_schedule_completed(
    client: AsyncClient, business_config: BusinessConfig
):
    now = datetime.now(UTC)
    person = Person(full_name="Webhook Person", phone_number="+919876543305")
    await person.insert()

    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=now + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt.insert()

    sched = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        appointment_datetime=apt.appointment_datetime,
        scheduled_at=now,
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="call-webhook-sid-999",
        attempt_number=1,
    )
    await sched.insert()

    webhook_payload = {
        "event": "call.ended",
        "timestamp": now.isoformat(),
        "call": {
            "callSid": "call-webhook-sid-999",
            "from": settings.edesy_from_number or "+911122334455",
            "to": "+919876543305",
            "status": "completed",
            "duration": 45,
            "direction": "outbound",
        },
        "agent": {"id": 12345},
        "outcome": {
            "status": "completed",
            "disposition": "appointment_confirmed",
            "endReason": "USER_REQUEST",
        },
        "transcript": [
            {"speaker": "agent", "text": "Please confirm.", "timestamp": now.isoformat()},
            {"speaker": "user", "text": "Yes I confirm.", "timestamp": now.isoformat()},
        ],
    }

    resp = await client.post(
        "/api/v1/webhooks/edesy",
        json=webhook_payload,
        headers={"Authorization": f"Bearer {settings.edesy_webhook_secret}"},
    )
    assert resp.status_code == 200

    # Verify Call document
    call = await Call.find_one(Call.edesy_call_id == "call-webhook-sid-999")
    assert call is not None
    assert call.call_type == CallType.outbound_reminder
    assert call.appointment_id == str(apt.id)
    assert call.call_schedule_id == str(sched.id)
    assert call.outcome == CallOutcome.appointment_confirmed
    assert call.call_status == CallStatus.answered

    # Verify Schedule status updated to completed
    updated_sched = await CallSchedule.get(sched.id)
    assert updated_sched.status == CallScheduleStatus.completed
