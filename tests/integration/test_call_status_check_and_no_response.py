"""Handling of calls that never connect, and retries for connected calls where nobody was reached
(the same rules as before the Sarvam switch, now fed by Sarvam's data):

- Webhook: a call that never connected (no_answer / busy / failed) is retried, or missed after the
  last attempt. A connected call whose disposition shows nobody was reached (silent NO_DECISION /
  NO_RESPONSE, NO_ANSWER, VOICEMAIL, BUSY, FAILED) is retried; after the last attempt the scheduled
  call becomes `no_response`. The Calls page shows No Answer / Line Busy / Failed and the outcome.
- call_status_check_task (backup for a lost webhook): each call in progress > 2 minutes is looked up
  by attempt_id in Sarvam's attempts list and settled with the same rules.
"""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from tests.sarvam_helpers import outbound_payload, post_outbound_webhook

from app.core.config import settings
from app.core.exceptions import SarvamIntegrationError
from app.integrations.sarvam.schemas import Attempt
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.workers.tasks.call_status_check_task import check_in_progress_calls_once
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once
from app.workers.tasks.recording_backfill_task import backfill_missing_recordings_once

PHONE = "+919510211376"
SILENT = [("agent", "Namaste! ... Are you there?")]
SPOKE = [("agent", "Namaste!"), ("user", "Not now, thanks.")]

_attempt_counter = iter(range(1, 10_000))


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    monkeypatch.setattr(settings, "scheduled_call_retry_max_attempts", 3)
    monkeypatch.setattr(settings, "scheduled_call_retry_gap_minutes", 5)
    monkeypatch.setattr(settings, "call_status_check_after_minutes", 2)


async def _person() -> Person:
    person = Person(phone_number=PHONE, full_name="Status Test")
    await person.insert()
    return person


async def _in_progress(person: Person, **overrides) -> CallSchedule:
    fields = dict(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=10),
        call_purpose="admin_scheduled",
        requested_by="admin",
        status="in_progress",
        provider="sarvam",
        provider_call_id=f"attempt-status-{next(_attempt_counter)}",
        dispatched_at=datetime.now(UTC) - timedelta(minutes=3),
    )
    fields.update(overrides)
    schedule = CallSchedule(**fields)
    await schedule.insert()
    return schedule


async def _webhook(client: AsyncClient, schedule: CallSchedule, disposition, transcript, status="connected"):
    payload = outbound_payload(
        schedule.provider_call_id,
        str(schedule.id),
        attempt_number=schedule.attempt_number,
        status=status,
        disposition=disposition,
        transcript=transcript,
    )
    response = await post_outbound_webhook(client, payload)
    assert response.status_code == 200


def _attempt(
    schedule: CallSchedule,
    status: str,
    disposition: str | None = None,
    ended_minutes_ago: float | None = 6,
    interaction_id: str | None = "20261215/status-check",
) -> Attempt:
    end = (datetime.now(UTC) - timedelta(minutes=ended_minutes_ago)).replace(tzinfo=None) if ended_minutes_ago is not None else None
    return Attempt(
        attempt_id=schedule.provider_call_id,
        interaction_id=interaction_id if status == "connected" else None,
        connectivity_status=status,
        end_datetime=end,
        agent_variables={"disposition": disposition} if disposition else {},
    )


# --- Webhook: connected, nobody reached ----------------------------------------------------------


@pytest.mark.asyncio
async def test_silent_no_decision_is_retried_and_shown_as_no_answer(client: AsyncClient, business_config):
    schedule = await _in_progress(await _person())

    await _webhook(client, schedule, "NO_DECISION", SILENT)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == "no_answer"
    assert call.outcome == "no_decision"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_no_decision_where_the_person_spoke_is_a_real_conversation(client: AsyncClient, business_config):
    schedule = await _in_progress(await _person())

    await _webhook(client, schedule, "NO_DECISION", SPOKE)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == "answered"
    assert call.outcome == "no_decision"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.parametrize("disposition", ["NO_DECISION", "NO_RESPONSE"])
@pytest.mark.asyncio
async def test_silent_call_on_last_attempt_becomes_no_response(client: AsyncClient, business_config, disposition):
    schedule = await _in_progress(await _person(), attempt_number=3)

    await _webhook(client, schedule, disposition, SILENT)

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "no_response"
    assert refreshed.attempt_number == 3


@pytest.mark.parametrize(
    ("disposition", "call_status", "outcome"),
    [
        ("NO_ANSWER", "no_answer", "no_answer"),
        ("VOICEMAIL", "no_answer", "voicemail"),
        ("BUSY", "line_busy", "busy"),
        ("FAILED", "failed", "failed"),
    ],
)
@pytest.mark.asyncio
async def test_not_reached_outcomes_are_retried(
    client: AsyncClient, business_config, disposition: str, call_status: str, outcome: str
):
    schedule = await _in_progress(await _person())

    # Even if the person said something (e.g. a voicemail greeting transcribed as the user).
    await _webhook(client, schedule, disposition, SPOKE)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == call_status
    assert call.outcome == outcome
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize("disposition", ["NO_ANSWER", "VOICEMAIL", "BUSY", "FAILED"])
@pytest.mark.asyncio
async def test_not_reached_outcome_on_last_attempt_becomes_no_response(client: AsyncClient, business_config, disposition):
    schedule = await _in_progress(await _person(), attempt_number=3)

    await _webhook(client, schedule, disposition, SILENT)

    assert (await CallSchedule.get(schedule.id)).status == "no_response"


@pytest.mark.asyncio
async def test_never_connected_webhook_on_last_attempt_is_missed_not_no_response(client: AsyncClient, business_config):
    schedule = await _in_progress(await _person(), attempt_number=3)

    await _webhook(client, schedule, None, [], status="failed")

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == "failed"
    assert (await CallSchedule.get(schedule.id)).status == "missed"


@pytest.mark.asyncio
async def test_reminder_silent_call_is_still_completed(client: AsyncClient, business_config):
    """Reminders are unchanged: a connected reminder call completes; the planner handles follow-up."""
    schedule = await _in_progress(
        await _person(), call_purpose="appointment_reminder_day_before", requested_by="system", appointment_id="apt-x"
    )

    await _webhook(client, schedule, "NO_ACTION", SILENT)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == "answered"  # NO_ACTION is not a "nobody reached" value
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_unknown_disposition_is_stored_as_other(client: AsyncClient, business_config):
    schedule = await _in_progress(await _person())

    await _webhook(client, schedule, "SOMETHING_NEW", SPOKE)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.outcome == "other"
    assert call.call_status == "answered"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.parametrize(
    ("disposition", "outcome"),
    [
        ("SUCCESS", "success"),
        ("NOT_INTERESTED", "not_interested"),
        ("WRONG_NUMBER", "wrong_number"),
        ("DO_NOT_CALL", "do_not_call"),
        ("APPOINTMENT_RESCHEDULED", "success"),
        ("CONFIRMATION_DECLINED", "not_interested"),
    ],
)
@pytest.mark.asyncio
async def test_other_outcomes_complete_without_retry(client: AsyncClient, business_config, disposition, outcome):
    schedule = await _in_progress(await _person())

    await _webhook(client, schedule, disposition, SILENT)

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.outcome == outcome
    assert call.call_status == "answered"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


# --- Fallback status check (attempts list) --------------------------------------------------------


@pytest.mark.parametrize("sarvam_status", ["no_answer", "busy", "failed"])
@pytest.mark.asyncio
async def test_check_requeues_a_call_that_never_connected(business_config, fake_sarvam, sarvam_status):
    schedule = await _in_progress(await _person())
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, sarvam_status)

    assert await check_in_progress_calls_once() == 1

    assert fake_sarvam.attempt_lookups == [schedule.provider_call_id]
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert refreshed.scheduled_at > datetime.now(UTC) + timedelta(minutes=4)


@pytest.mark.asyncio
async def test_check_marks_last_attempt_missed(business_config, fake_sarvam):
    schedule = await _in_progress(await _person(), attempt_number=3)
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "no_answer")

    assert await check_in_progress_calls_once() == 1

    assert (await CallSchedule.get(schedule.id)).status == "missed"


@pytest.mark.asyncio
async def test_check_marks_a_cut_reminder_missed_without_requeue(business_config, fake_sarvam):
    schedule = await _in_progress(
        await _person(), call_purpose="appointment_reminder_morning", requested_by="system", appointment_id="apt-y"
    )
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "failed")

    assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "missed"
    assert refreshed.attempt_number == 1


@pytest.mark.parametrize(
    ("status", "ended_minutes_ago"),
    [("connected", None), ("connected", 2), ("something_new", 6), (None, 6)],
)
@pytest.mark.asyncio
async def test_check_leaves_ongoing_recent_or_unknown_calls_alone(business_config, fake_sarvam, status, ended_minutes_ago):
    """Still talking (no end time), ended so recently its webhook may still arrive, or a status we
    don't know: left for the next tick."""
    schedule = await _in_progress(await _person())
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, status, "SUCCESS", ended_minutes_ago)

    assert await check_in_progress_calls_once() == 0

    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_waits_until_the_call_is_old_enough(business_config, fake_sarvam):
    schedule = await _in_progress(await _person(), dispatched_at=datetime.now(UTC) - timedelta(seconds=30))
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "no_answer")

    assert await check_in_progress_calls_once() == 0

    assert fake_sarvam.attempt_lookups == []
    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_skips_rows_without_an_attempt_id(business_config, fake_sarvam):
    """An uncertain placement (no attempt_id known) is left to its webhook / the stuck sweep."""
    schedule = await _in_progress(await _person(), provider_call_id=None)

    assert await check_in_progress_calls_once() == 0

    assert fake_sarvam.attempt_lookups == []
    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_skips_a_call_it_cannot_look_up(business_config, fake_sarvam, monkeypatch):
    schedule = await _in_progress(await _person())

    # Not in the attempts list (yet) ...
    assert await check_in_progress_calls_once() == 0
    # ... or Sarvam is down.
    from app.integrations.sarvam.client import sarvam_client

    async def _down(*args, **kwargs):
        raise SarvamIntegrationError("down")

    monkeypatch.setattr(sarvam_client, "get_attempt", _down)
    assert await check_in_progress_calls_once() == 0

    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.parametrize(
    ("disposition", "transcript", "schedule_status", "attempt"),
    [
        ("NO_DECISION", SILENT, "pending", 2),
        ("NO_DECISION", SPOKE, "completed", 1),
        ("SUCCESS", SPOKE, "completed", 1),
        ("CALLBACK_SCHEDULED", SPOKE, "completed", 1),
        ("VOICEMAIL", SPOKE, "pending", 2),
        (None, SILENT, "pending", 2),
        (None, SPOKE, "completed", 1),
    ],
)
@pytest.mark.asyncio
async def test_check_settles_a_connected_call_whose_webhook_never_arrived(
    business_config, fake_sarvam, disposition, transcript, schedule_status, attempt
):
    schedule = await _in_progress(await _person())
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "connected", disposition)
    fake_sarvam.add_transcript(
        "20261215/status-check", [("assistant" if r == "agent" else r, t) for r, t in transcript]
    )

    assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == schedule_status
    assert refreshed.attempt_number == attempt
    # The call record is only ever written by the webhook.
    assert await Call.find_one(Call.provider_call_id == schedule.provider_call_id) is None


@pytest.mark.asyncio
async def test_check_assumes_the_person_spoke_when_no_transcript_is_known(business_config, fake_sarvam):
    schedule = await _in_progress(await _person())
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "connected", "NO_DECISION")
    fake_sarvam.transcript_error = True

    assert await check_in_progress_calls_once() == 1

    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.asyncio
async def test_check_completes_a_silent_reminder(business_config, fake_sarvam):
    schedule = await _in_progress(
        await _person(), call_purpose="appointment_reminder_morning", requested_by="system", appointment_id="apt-z"
    )
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "connected", "NO_RESPONSE")
    fake_sarvam.add_transcript("20261215/status-check", [("assistant", "Hello?")])

    assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_late_webhook_after_the_check_does_not_count_the_attempt_twice(
    client: AsyncClient, business_config, fake_sarvam
):
    schedule = await _in_progress(await _person())
    fake_sarvam.attempts[schedule.provider_call_id] = _attempt(schedule, "no_answer")
    await check_in_progress_calls_once()

    await _webhook(client, schedule, None, [], status="no_answer")

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    # The late webhook still records the call itself.
    assert await Call.find_one(Call.provider_call_id == schedule.provider_call_id) is not None


# --- Dispatch / API / backfill --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_saves_the_attempt_id(business_config, fake_sarvam):
    person = await _person()
    schedule = CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        call_purpose="admin_scheduled",
        requested_by="admin",
    )
    await schedule.insert()

    assert await dispatch_due_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "in_progress"
    assert refreshed.provider == "sarvam"
    assert refreshed.provider_call_id.startswith("attempt-")
    assert refreshed.provider_conversation_id is None


@pytest.mark.asyncio
async def test_queue_api_filters_by_several_statuses(client: AsyncClient, auth_headers: dict, business_config):
    person = await _person()
    ids = {}
    for status in ("missed", "no_response", "completed", "pending"):
        s = CallSchedule(
            person_id=str(person.id),
            scheduled_at=datetime.now(UTC),
            call_purpose="admin_scheduled",
            requested_by="admin",
            status=status,
        )
        await s.insert()
        ids[status] = str(s.id)

    response = await client.get("/api/v1/call-schedules?status=missed,no_response", headers=auth_headers)
    assert response.status_code == 200
    got = {item["id"]: item["status"] for item in response.json()["items"]}
    assert got == {ids["missed"]: "missed", ids["no_response"]: "no_response"}

    single = await client.get("/api/v1/call-schedules?status=no_response", headers=auth_headers)
    assert [i["id"] for i in single.json()["items"]] == [ids["no_response"]]

    bad = await client.get("/api/v1/call-schedules?status=missed,nonsense", headers=auth_headers)
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_dashboard_counts_no_response_calls(client: AsyncClient, auth_headers: dict, business_config):
    person = await _person()
    for status in ("no_response", "no_response", "missed"):
        await CallSchedule(
            person_id=str(person.id),
            scheduled_at=datetime.now(UTC),
            call_purpose="admin_scheduled",
            requested_by="admin",
            status=status,
        ).insert()

    response = await client.get("/api/v1/dashboard/stats", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["no_response_calls"] == 2
    assert response.json()["missed_calls"] == 1


@pytest.mark.asyncio
async def test_backfill_fills_a_missing_outcome_from_the_attempts_list(business_config, fake_sarvam):
    person = await _person()
    waiting = Call(
        person_id=str(person.id),
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="no_answer",
        provider="sarvam",
        provider_call_id="attempt-bf-1",
        provider_conversation_id="20261215/bf-1",
        transcript="agent: Hello?",
    )
    still_empty = Call(
        person_id=str(person.id),
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="answered",
        provider="sarvam",
        provider_call_id="attempt-bf-2",
        provider_conversation_id="20261215/bf-2",
        transcript="agent: Hello\nuser: Hi",
    )
    await waiting.insert()
    await still_empty.insert()
    fake_sarvam.attempts["attempt-bf-1"] = Attempt(
        attempt_id="attempt-bf-1", connectivity_status="connected", agent_variables={"disposition": "NO_DECISION"}
    )
    fake_sarvam.attempts["attempt-bf-2"] = Attempt(
        attempt_id="attempt-bf-2", connectivity_status="connected", agent_variables={}
    )

    await backfill_missing_recordings_once()

    filled = await Call.get(waiting.id)
    assert filled.outcome == "no_decision"
    assert filled.call_status == "no_answer"  # status is left as it was
    assert (await Call.get(still_empty.id)).outcome is None
