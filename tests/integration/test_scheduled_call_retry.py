"""Auto-retry for scheduled calls that don't connect: admin-scheduled, callback-request and
website-enquiry calls are retried on the SAME call_schedules row (attempt_number 2, then 3), each
retry 5 minutes after the earlier attempt failed. Only after the last attempt fails does the row
become `missed` (the admin's Re-schedule button). Reminder calls keep their own retry logic and are
never re-queued here. Calls are placed through Sarvam (faked) and settled by its webhook.
"""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from beanie.operators import Set
from httpx import AsyncClient
from tests.sarvam_helpers import outbound_payload, post_outbound_webhook, webhook_for_placed

from app.core.config import settings
from app.core.exceptions import SarvamIntegrationError, SarvamPlacementUncertainError
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.workers.tasks.missed_call_retry_task import sweep_stuck_schedules_once
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once

PHONE = "+919510211376"


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    monkeypatch.setattr(settings, "scheduled_call_retry_max_attempts", 3)
    monkeypatch.setattr(settings, "scheduled_call_retry_gap_minutes", 5)


async def _person(phone: str = PHONE) -> Person:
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


async def _make_due_now(schedule_id) -> None:
    """Skip the 5-minute wait in tests."""
    await CallSchedule.find_one(CallSchedule.id == schedule_id).update(
        Set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})
    )


# --- Webhook: not connected -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_answer_on_first_attempt_requeues_same_row_5_minutes_later(
    client: AsyncClient, fake_sarvam, business_config
):
    person = await _person()
    schedule = await _schedule(person)
    await dispatch_due_calls_once()

    before = datetime.now(UTC)
    await webhook_for_placed(client, fake_sarvam.placed[-1], status="no_answer")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert (
        before + timedelta(minutes=5) - timedelta(seconds=5)
        <= refreshed.scheduled_at
        <= datetime.now(UTC) + timedelta(minutes=5)
    )
    # Still one row for the admin — no new schedule rows are created for a retry.
    assert await CallSchedule.find(CallSchedule.person_id == str(person.id)).count() == 1


@pytest.mark.asyncio
async def test_full_chain_three_calls_then_missed(client: AsyncClient, fake_sarvam, business_config):
    person = await _person()
    schedule = await _schedule(person)

    for attempt in (1, 2, 3):
        assert await dispatch_due_calls_once() == 1
        placed = fake_sarvam.placed[-1]
        assert placed.webhook_metadata == {"call_schedule_id": str(schedule.id), "attempt_number": attempt}
        assert placed.agent_variables["call_ref"] == str(schedule.id)
        assert placed.agent_variables["phone_number"] == PHONE

        await webhook_for_placed(client, placed, status="no_answer")
        if attempt < 3:
            refreshed = await CallSchedule.get(schedule.id)
            assert refreshed.status == "pending"
            assert refreshed.attempt_number == attempt + 1
            await _make_due_now(schedule.id)

    # Each attempt gets its own webhook token (a token is only valid for its attempt).
    tokens = [parse_qs(urlsplit(p.webhook_url).query)["t"][0] for p in fake_sarvam.placed]
    assert len(set(tokens)) == 3

    final = await CallSchedule.get(schedule.id)
    assert final.status == "missed"
    assert final.attempt_number == 3

    # No 4th call.
    assert await dispatch_due_calls_once() == 0
    assert len(fake_sarvam.placed) == 3

    # Each attempt keeps its own call record, all linked to the one schedule.
    calls = await Call.find(Call.call_schedule_id == str(schedule.id)).to_list()
    assert sorted(c.provider_call_id for c in calls) == sorted(p.attempt_id for p in fake_sarvam.placed)


@pytest.mark.asyncio
async def test_answered_on_retry_completes_and_stops_retrying(client: AsyncClient, fake_sarvam, business_config):
    schedule = await _schedule(await _person())
    await dispatch_due_calls_once()
    await webhook_for_placed(client, fake_sarvam.placed[-1], status="no_answer")
    await _make_due_now(schedule.id)

    await dispatch_due_calls_once()
    await webhook_for_placed(client, fake_sarvam.placed[-1], disposition="SUCCESS")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_busy_callback_request_is_not_retried(client: AsyncClient, fake_sarvam, business_config):
    """The person picked up and asked to be called back — that call connected."""
    schedule = await _schedule(await _person())
    await dispatch_due_calls_once()
    await webhook_for_placed(client, fake_sarvam.placed[-1], disposition="CALLBACK_SCHEDULED")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_duplicate_webhook_counts_the_failed_attempt_only_once(client: AsyncClient, fake_sarvam, business_config):
    schedule = await _schedule(await _person())
    await dispatch_due_calls_once()

    await webhook_for_placed(client, fake_sarvam.placed[-1], status="no_answer")
    await webhook_for_placed(client, fake_sarvam.placed[-1], status="no_answer")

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
    schedule = await _schedule(
        await _person(),
        call_purpose=purpose,
        requested_by=requested_by,
        status="in_progress",
        provider="sarvam",
        provider_call_id=f"attempt-r6-{purpose}",
    )

    await post_outbound_webhook(client, outbound_payload(f"attempt-r6-{purpose}", str(schedule.id), status="failed"))

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize("purpose", ["appointment_reminder_day_before", "appointment_reminder_morning"])
@pytest.mark.asyncio
async def test_reminder_calls_are_not_requeued(client: AsyncClient, business_config, purpose: str):
    """Reminders keep their own retry (reminder_planner_task creates attempt 2 as a new row)."""
    schedule = await _schedule(
        await _person(),
        call_purpose=purpose,
        requested_by="system",
        appointment_id=f"apt-{purpose}",
        status="in_progress",
        provider="sarvam",
        provider_call_id=f"attempt-r7-{purpose}",
    )

    await post_outbound_webhook(client, outbound_payload(f"attempt-r7-{purpose}", str(schedule.id), status="no_answer"))

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "missed"
    assert refreshed.attempt_number == 1


# --- Dispatch error / no webhook ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_refused_by_sarvam_is_retried(fake_sarvam, business_config):
    schedule = await _schedule(await _person())
    fake_sarvam.place_error = SarvamIntegrationError("Voice agent API returned 422")

    assert await dispatch_due_calls_once() == 0

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert refreshed.scheduled_at > datetime.now(UTC) + timedelta(minutes=4)


@pytest.mark.asyncio
async def test_timed_out_placement_is_never_retried_automatically(fake_sarvam, business_config):
    """Plan D11: Sarvam may have placed the call anyway, so the row stays in_progress — no second
    call — for its webhook or the stuck sweep to settle."""
    schedule = await _schedule(await _person())
    fake_sarvam.place_error = SarvamPlacementUncertainError("timed out")

    assert await dispatch_due_calls_once() == 0
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "in_progress"
    assert refreshed.attempt_number == 1
    assert refreshed.provider_call_id is None

    fake_sarvam.place_error = None
    assert await dispatch_due_calls_once() == 0
    assert fake_sarvam.placed == []


@pytest.mark.asyncio
async def test_webhook_settles_a_timed_out_placement_that_did_ring(client: AsyncClient, fake_sarvam, business_config):
    schedule = await _schedule(await _person())
    fake_sarvam.place_error = SarvamPlacementUncertainError("timed out")
    await dispatch_due_calls_once()

    # Sarvam did place it: its webhook comes back to our URL with the schedule id.
    await post_outbound_webhook(client, outbound_payload("attempt-late-known", str(schedule.id)))

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.provider_call_id == "attempt-late-known"


@pytest.mark.asyncio
async def test_stuck_without_webhook_is_retried_by_the_sweep(business_config):
    schedule = await _schedule(
        await _person(),
        status="in_progress",
        provider="sarvam",
        provider_call_id="attempt-r9",
        dispatched_at=datetime.now(UTC) - timedelta(hours=2),
    )

    assert await sweep_stuck_schedules_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_row_stored_without_attempt_number_is_treated_as_attempt_1(business_config):
    """Rows written before attempt_number existed on every row must still be retried."""
    schedule = await _schedule(
        await _person(),
        status="in_progress",
        provider="sarvam",
        provider_call_id="attempt-r10",
        dispatched_at=datetime.now(UTC) - timedelta(hours=2),
    )
    await CallSchedule.get_motor_collection().update_one({"_id": schedule.id}, {"$unset": {"attempt_number": ""}})

    assert await sweep_stuck_schedules_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


# --- Admin ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_cancel_during_retry_wait_stops_further_calls(
    client: AsyncClient, auth_headers: dict, fake_sarvam, business_config
):
    schedule = await _schedule(await _person())
    await dispatch_due_calls_once()
    await webhook_for_placed(client, fake_sarvam.placed[-1], status="no_answer")

    response = await client.post(f"/api/v1/call-schedules/{schedule.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    await _make_due_now(schedule.id)
    await dispatch_due_calls_once()
    assert len(fake_sarvam.placed) == 1
    assert (await CallSchedule.get(schedule.id)).status == "cancelled"


@pytest.mark.asyncio
async def test_queue_api_returns_attempt_number(client: AsyncClient, auth_headers: dict, business_config):
    schedule = await _schedule(await _person(), attempt_number=2)

    response = await client.get(f"/api/v1/call-schedules/{schedule.id}", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["attempt_number"] == 2
    assert response.json()["provider_call_id"] is None
