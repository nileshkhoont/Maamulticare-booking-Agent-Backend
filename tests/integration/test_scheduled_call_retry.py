"""Auto-retry for scheduled calls that don't connect: admin-scheduled, callback-request and
website-enquiry calls are retried on the SAME call_schedules row (attempt_number 2, then 3), each
retry 5 minutes after the earlier attempt failed. Only after the last attempt fails does the row
become `missed` (the admin's Re-schedule button). Reminder calls keep their own retry logic and are
never re-queued here.
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from beanie.operators import Set
from httpx import AsyncClient

from app.core.config import settings
from app.core.exceptions import EdesyIntegrationError
from app.integrations.edesy.schemas import EdesyPlaceCallResponse
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.workers.tasks.missed_call_retry_task import sweep_stuck_schedules_once
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once

PLACE_CALL = "app.workers.tasks.outbound_call_task.edesy_client.place_call"


@pytest.fixture
def edesy_agent(monkeypatch):
    monkeypatch.setattr(settings, "edesy_agent_id", "agent-test")


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    monkeypatch.setattr(settings, "scheduled_call_retry_max_attempts", 3)
    monkeypatch.setattr(settings, "scheduled_call_retry_gap_minutes", 5)


async def _person(phone: str) -> Person:
    person = Person(phone_number=phone, full_name="Retry Test")
    await person.insert()
    return person


async def _schedule(person: Person, **overrides) -> CallSchedule:
    fields = dict(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        call_purpose="admin_scheduled",
        requested_by="admin",
        status="pending",
    )
    fields.update(overrides)
    schedule = CallSchedule(**fields)
    await schedule.insert()
    return schedule


async def _post_call_ended(client: AsyncClient, call_sid: str, phone: str, status: str, disposition=None):
    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {"callSid": call_sid, "direction": "outbound", "from": phone, "duration": 0},
        "outcome": {"status": status, "disposition": disposition, "endReason": status.upper()},
        "transcript": [],
    }
    response = await client.post(
        "/api/v1/webhooks/edesy",
        content=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.edesy_webhook_secret}",
        },
    )
    assert response.status_code == 200


async def _make_due_now(schedule_id) -> None:
    """Skip the 5-minute wait in tests."""
    await CallSchedule.find_one(CallSchedule.id == schedule_id).update(
        Set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})
    )


# --- Webhook: not connected -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_answer_on_first_attempt_requeues_same_row_5_minutes_later(
    client: AsyncClient, edesy_agent, business_config
):
    person = await _person("+919822000001")
    schedule = await _schedule(person)
    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r1-a1"))):
        await dispatch_due_calls_once()

    before = datetime.now(UTC)
    await _post_call_ended(client, "sid-r1-a1", person.phone_number, "no_answer")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    next_at = refreshed.scheduled_at.replace(tzinfo=UTC)
    assert (
        before + timedelta(minutes=5) - timedelta(seconds=5)
        <= next_at
        <= datetime.now(UTC) + timedelta(minutes=5)
    )
    # Still one row for the admin — no new schedule rows are created for a retry.
    assert await CallSchedule.find(CallSchedule.person_id == str(person.id)).count() == 1


@pytest.mark.asyncio
async def test_full_chain_three_calls_then_missed(client: AsyncClient, edesy_agent, business_config):
    person = await _person("+919822000002")
    schedule = await _schedule(person)
    keys: list[str] = []

    for attempt in (1, 2, 3):
        sid = f"sid-r2-a{attempt}"
        place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id=sid))
        with patch(PLACE_CALL, place_call):
            assert await dispatch_due_calls_once() == 1
        keys.append(place_call.call_args.kwargs["idempotency_key"])
        assert place_call.call_args.kwargs["context"]["call_schedule_id"] == str(schedule.id)

        await _post_call_ended(client, sid, person.phone_number, "no_answer")
        if attempt < 3:
            refreshed = await CallSchedule.get(schedule.id)
            assert refreshed.status == "pending"
            assert refreshed.attempt_number == attempt + 1
            await _make_due_now(schedule.id)

    # Every attempt is a distinct call for Edesy (a repeated key could be dropped as a duplicate).
    assert keys == [str(schedule.id), f"{schedule.id}-2", f"{schedule.id}-3"]

    final = await CallSchedule.get(schedule.id)
    assert final.status == "missed"
    assert final.attempt_number == 3

    # No 4th call.
    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-never"))
    with patch(PLACE_CALL, place_call):
        assert await dispatch_due_calls_once() == 0
    place_call.assert_not_awaited()

    # Each attempt keeps its own call record, all linked to the one schedule.
    calls = await Call.find(Call.call_schedule_id == str(schedule.id)).to_list()
    assert sorted(c.edesy_call_id for c in calls) == ["sid-r2-a1", "sid-r2-a2", "sid-r2-a3"]


@pytest.mark.asyncio
async def test_answered_on_retry_completes_and_stops_retrying(
    client: AsyncClient, edesy_agent, business_config
):
    person = await _person("+919822000003")
    schedule = await _schedule(person)
    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r3-a1"))):
        await dispatch_due_calls_once()
    await _post_call_ended(client, "sid-r3-a1", person.phone_number, "no_answer")
    await _make_due_now(schedule.id)

    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r3-a2"))):
        await dispatch_due_calls_once()
    await _post_call_ended(client, "sid-r3-a2", person.phone_number, "completed", "APPOINTMENT_BOOKED")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_busy_callback_request_is_not_retried(client: AsyncClient, edesy_agent, business_config):
    """The person picked up and asked to be called back — that call connected."""
    person = await _person("+919822000004")
    schedule = await _schedule(person)
    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r4-a1"))):
        await dispatch_due_calls_once()
    await _post_call_ended(client, "sid-r4-a1", person.phone_number, "completed", "CALLBACK_SCHEDULED")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_duplicate_webhook_counts_the_failed_attempt_only_once(
    client: AsyncClient, edesy_agent, business_config
):
    person = await _person("+919822000005")
    schedule = await _schedule(person)
    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r5-a1"))):
        await dispatch_due_calls_once()

    await _post_call_ended(client, "sid-r5-a1", person.phone_number, "no_answer")
    await _post_call_ended(client, "sid-r5-a1", person.phone_number, "no_answer")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize(
    ("purpose", "requested_by"),
    [("person_requested_callback", "person"), ("web_enquiry", "system")],
)
@pytest.mark.asyncio
async def test_callback_and_web_enquiry_calls_are_retried_too(
    client: AsyncClient, business_config, purpose: str, requested_by: str
):
    person = await _person(f"+91982200001{0 if purpose == 'web_enquiry' else 1}")
    schedule = await _schedule(
        person,
        call_purpose=purpose,
        requested_by=requested_by,
        status="in_progress",
        edesy_call_id=f"sid-r6-{purpose}",
    )

    await _post_call_ended(client, f"sid-r6-{purpose}", person.phone_number, "failed")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize("purpose", ["appointment_reminder_day_before", "appointment_reminder_morning"])
@pytest.mark.asyncio
async def test_reminder_calls_are_not_requeued(client: AsyncClient, business_config, purpose: str):
    """Reminders keep their own retry (reminder_planner_task creates attempt 2 as a new row)."""
    person = await _person(f"+91982200002{0 if purpose.endswith('before') else 1}")
    schedule = await _schedule(
        person,
        call_purpose=purpose,
        requested_by="system",
        appointment_id=f"apt-{purpose}",
        status="in_progress",
        edesy_call_id=f"sid-r7-{purpose}",
    )

    await _post_call_ended(client, f"sid-r7-{purpose}", person.phone_number, "no_answer")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "missed"
    assert refreshed.attempt_number == 1


# --- Dispatch error / no webhook ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_error_is_retried(edesy_agent, business_config):
    person = await _person("+919822000030")
    schedule = await _schedule(person)

    with patch(PLACE_CALL, AsyncMock(side_effect=EdesyIntegrationError("boom"))):
        assert await dispatch_due_calls_once() == 0

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert refreshed.scheduled_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(minutes=4)


@pytest.mark.asyncio
async def test_stuck_without_webhook_is_retried_by_the_sweep(business_config):
    person = await _person("+919822000031")
    schedule = await _schedule(
        person,
        status="in_progress",
        edesy_call_id="sid-r9",
        dispatched_at=datetime.now(UTC) - timedelta(hours=2),
    )

    assert await sweep_stuck_schedules_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_row_stored_without_attempt_number_is_treated_as_attempt_1(business_config):
    """Rows written before attempt_number existed on every row must still be retried."""
    person = await _person("+919822000032")
    schedule = await _schedule(
        person,
        status="in_progress",
        edesy_call_id="sid-r10",
        dispatched_at=datetime.now(UTC) - timedelta(hours=2),
    )
    await CallSchedule.get_motor_collection().update_one(
        {"_id": schedule.id}, {"$unset": {"attempt_number": ""}}
    )

    assert await sweep_stuck_schedules_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


# --- Admin ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_cancel_during_retry_wait_stops_further_calls(
    client: AsyncClient, auth_headers: dict, edesy_agent, business_config
):
    person = await _person("+919822000040")
    schedule = await _schedule(person)
    with patch(PLACE_CALL, AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-r11-a1"))):
        await dispatch_due_calls_once()
    await _post_call_ended(client, "sid-r11-a1", person.phone_number, "no_answer")

    response = await client.post(f"/api/v1/call-schedules/{schedule.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    await _make_due_now(schedule.id)
    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-never"))
    with patch(PLACE_CALL, place_call):
        await dispatch_due_calls_once()
    place_call.assert_not_awaited()
    assert (await CallSchedule.get(schedule.id)).status == "cancelled"


@pytest.mark.asyncio
async def test_queue_api_returns_attempt_number(client: AsyncClient, auth_headers: dict, business_config):
    person = await _person("+919822000041")
    schedule = await _schedule(person, attempt_number=2)

    response = await client.get(f"/api/v1/call-schedules/{schedule.id}", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["attempt_number"] == 2
