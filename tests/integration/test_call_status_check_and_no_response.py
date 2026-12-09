"""Faster handling of calls that never connect, and retries for connected calls where nobody was
reached:

- call_status_check_task: Edesy sends no webhook for a call that never connected, so every minute
  each call in progress > 2 minutes is looked up on Edesy; not_connected / failed settles it at
  once (retry, or missed after the last attempt; reminders straight to missed).
- Webhook WITHOUT an outcome (silent / hung-up calls — Edesy fills its Outcome in later): the call
  shows No Answer (silent) / Answered (spoke), Outcome empty, and the scheduled call stays
  in_progress; the 1-minute check then reads Edesy's Outcome + turnCount and decides with the same
  rules (or by silence once 10 minutes have passed with no Outcome).
- Webhook: a connected call whose Edesy outcome shows nobody was reached (silent NO_DECISION /
  NO_RESPONSE, NO_ANSWER, VOICEMAIL, BUSY, FAILED) is retried; after the last attempt the scheduled
  call becomes `no_response`. The Calls page shows No Answer / Line Busy / Failed and the outcome.
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.exceptions import EdesyIntegrationError
from app.integrations.edesy.schemas import EdesyCallDetail, EdesyCallSummary, EdesyPlaceCallResponse
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.workers.tasks.call_status_check_task import check_in_progress_calls_once
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once
from app.workers.tasks.recording_backfill_task import backfill_missing_recordings_once

GET_CALL = "app.workers.tasks.call_status_check_task.edesy_client.get_call"
LIST_CALLS = "app.workers.tasks.call_status_check_task.edesy_client.list_calls"
PLACE_CALL = "app.workers.tasks.outbound_call_task.edesy_client.place_call"

SILENT = [{"speaker": "agent", "text": "Namaste! ... Are you there?"}]
SPOKE = [
    {"speaker": "agent", "text": "Namaste!"},
    {"speaker": "user", "text": "Not now, thanks."},
]


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    monkeypatch.setattr(settings, "scheduled_call_retry_max_attempts", 3)
    monkeypatch.setattr(settings, "scheduled_call_retry_gap_minutes", 5)
    monkeypatch.setattr(settings, "call_status_check_after_minutes", 2)


_phone_counter = iter(range(100, 1000))


async def _person() -> Person:
    person = Person(phone_number=f"+91983300{next(_phone_counter):04d}", full_name="Status Test")
    await person.insert()
    return person


async def _in_progress(person: Person, **overrides) -> CallSchedule:
    fields = dict(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=10),
        call_purpose="admin_scheduled",
        requested_by="admin",
        status="in_progress",
        edesy_call_id=f"sid-{person.phone_number}",
        edesy_conversation_id=f"conv-{person.phone_number}",
        dispatched_at=datetime.now(UTC) - timedelta(minutes=3),
    )
    fields.update(overrides)
    schedule = CallSchedule(**fields)
    await schedule.insert()
    return schedule


async def _post_call_ended(
    client: AsyncClient,
    call_sid: str,
    phone: str,
    disposition: str | None,
    transcript: list[dict],
    status: str = "completed",
    end_reason: str = "USER_HANGUP",
    conversation_id: str | None = None,
    turn_count: int | None = None,
):
    call = {"callSid": call_sid, "direction": "outbound", "from": phone, "duration": 30}
    if conversation_id is not None:
        call["id"] = conversation_id
    if turn_count is not None:
        call["turnCount"] = turn_count
    # Like Edesy: a silent / hung-up call's webhook carries only the status, no disposition at all.
    outcome = {"status": status, "endReason": end_reason}
    if disposition is not None:
        outcome["disposition"] = disposition
    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": call,
        "outcome": outcome,
        "transcript": transcript,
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


# --- Webhook: connected, nobody reached ----------------------------------------------------------


@pytest.mark.asyncio
async def test_silent_no_decision_is_retried_and_shown_as_no_answer(client: AsyncClient, business_config):
    person = await _person()
    schedule = await _in_progress(person)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, "NO_DECISION", SILENT)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "no_answer"
    assert call.outcome == "no_decision"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_no_decision_where_the_person_spoke_is_a_real_conversation(
    client: AsyncClient, business_config
):
    person = await _person()
    schedule = await _in_progress(person)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, "NO_DECISION", SPOKE)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "answered"
    assert call.outcome == "no_decision"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.parametrize("disposition", ["NO_DECISION", "NO_RESPONSE"])
@pytest.mark.asyncio
async def test_silent_call_on_last_attempt_becomes_no_response(
    client: AsyncClient, business_config, disposition: str
):
    person = await _person()
    schedule = await _in_progress(person, attempt_number=3)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, disposition, SILENT)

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
    person = await _person()
    schedule = await _in_progress(person)

    # Even if the person said something (e.g. a voicemail greeting transcribed as the user).
    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, disposition, SPOKE)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == call_status
    assert call.outcome == outcome
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize("disposition", ["NO_ANSWER", "VOICEMAIL", "BUSY", "FAILED"])
@pytest.mark.asyncio
async def test_not_reached_outcome_on_last_attempt_becomes_no_response(
    client: AsyncClient, business_config, disposition: str
):
    person = await _person()
    schedule = await _in_progress(person, attempt_number=3)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, disposition, SILENT)

    assert (await CallSchedule.get(schedule.id)).status == "no_response"


@pytest.mark.asyncio
async def test_never_connected_webhook_on_last_attempt_is_missed_not_no_response(
    client: AsyncClient, business_config
):
    person = await _person()
    schedule = await _in_progress(person, attempt_number=3)

    await _post_call_ended(
        client,
        schedule.edesy_call_id,
        person.phone_number,
        "FAILED",
        [],
        status="failed",
        end_reason="NOT_CONNECTED",
    )

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "failed"
    assert (await CallSchedule.get(schedule.id)).status == "missed"


@pytest.mark.asyncio
async def test_reminder_silent_call_is_still_completed(client: AsyncClient, business_config):
    """Reminders are unchanged: a connected reminder call completes; the planner handles follow-up."""
    person = await _person()
    schedule = await _in_progress(
        person, call_purpose="appointment_reminder_day_before", requested_by="system", appointment_id="apt-x"
    )

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, "NO_DECISION", SILENT)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "no_answer"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_unknown_edesy_outcome_is_stored_as_other(client: AsyncClient, business_config):
    person = await _person()
    schedule = await _in_progress(person)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, "SOMETHING_NEW", SPOKE)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.outcome == "other"
    assert call.call_status == "answered"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


@pytest.mark.parametrize(
    ("disposition", "outcome"),
    [
        ("SUCCESS", "success"),
        ("NOT_INTERESTED", "not_interested"),
        ("PARTIAL", "call_time_limit"),
        ("MAX_DURATION", "call_time_limit"),
        ("CUSTOM", "other"),
        ("APPOINTMENT_CONFIRMED", "success"),
        ("APPOINTMENT_RESCHEDULED", "success"),
        ("CONFIRMATION_DECLINED", "not_interested"),
    ],
)
@pytest.mark.asyncio
async def test_other_outcomes_complete_without_retry(
    client: AsyncClient, business_config, disposition: str, outcome: str
):
    person = await _person()
    schedule = await _in_progress(person)

    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, disposition, SILENT)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.outcome == outcome
    assert call.call_status == "answered"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


# --- 1-minute status check -----------------------------------------------------------------------


@pytest.mark.parametrize("edesy_status", ["not_connected", "failed"])
@pytest.mark.asyncio
async def test_check_requeues_a_call_that_never_connected(business_config, edesy_status: str):
    person = await _person()
    schedule = await _in_progress(person)

    get_call = AsyncMock(return_value=EdesyCallDetail(status=edesy_status))
    with patch(GET_CALL, get_call):
        assert await check_in_progress_calls_once() == 1

    get_call.assert_awaited_once_with(schedule.edesy_conversation_id)
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert refreshed.scheduled_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(minutes=4)


@pytest.mark.asyncio
async def test_check_marks_last_attempt_missed(business_config):
    person = await _person()
    schedule = await _in_progress(person, attempt_number=3)

    with patch(GET_CALL, AsyncMock(return_value=EdesyCallDetail(status="not_connected"))):
        assert await check_in_progress_calls_once() == 1

    assert (await CallSchedule.get(schedule.id)).status == "missed"


@pytest.mark.asyncio
async def test_check_marks_a_cut_reminder_missed_without_requeue(business_config):
    person = await _person()
    schedule = await _in_progress(
        person, call_purpose="appointment_reminder_morning", requested_by="system", appointment_id="apt-y"
    )

    with patch(GET_CALL, AsyncMock(return_value=EdesyCallDetail(status="not_connected"))):
        assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "missed"
    assert refreshed.attempt_number == 1


@pytest.mark.parametrize("edesy_status", ["dialing", "completed", "something_new", None])
@pytest.mark.asyncio
async def test_check_leaves_ringing_connected_or_unknown_calls_alone(business_config, edesy_status):
    person = await _person()
    schedule = await _in_progress(person)

    with patch(GET_CALL, AsyncMock(return_value=EdesyCallDetail(status=edesy_status))):
        assert await check_in_progress_calls_once() == 0

    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_waits_until_the_call_is_old_enough(business_config):
    person = await _person()
    schedule = await _in_progress(person, dispatched_at=datetime.now(UTC) - timedelta(seconds=30))

    get_call = AsyncMock(return_value=EdesyCallDetail(status="not_connected"))
    with patch(GET_CALL, get_call):
        assert await check_in_progress_calls_once() == 0

    get_call.assert_not_awaited()
    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_does_not_call_edesy_when_nothing_is_in_progress(business_config):
    get_call = AsyncMock()
    list_calls = AsyncMock()
    with patch(GET_CALL, get_call), patch(LIST_CALLS, list_calls):
        assert await check_in_progress_calls_once() == 0
    get_call.assert_not_awaited()
    list_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_falls_back_to_the_call_list_without_conversation_id(business_config):
    """Rows dispatched before edesy_conversation_id was saved."""
    person = await _person()
    schedule = await _in_progress(person, edesy_conversation_id=None)

    list_calls = AsyncMock(
        return_value=[
            EdesyCallSummary(conversationId="c-other", callSid="sid-other", status="completed"),
            EdesyCallSummary(conversationId="c-this", callSid=schedule.edesy_call_id, status="not_connected"),
        ]
    )
    get_call = AsyncMock()
    with patch(LIST_CALLS, list_calls), patch(GET_CALL, get_call):
        assert await check_in_progress_calls_once() == 1

    get_call.assert_not_awaited()
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.parametrize(
    "lookup", [AsyncMock(side_effect=EdesyIntegrationError("down")), AsyncMock(return_value=None)]
)
@pytest.mark.asyncio
async def test_check_skips_a_call_it_cannot_look_up(business_config, lookup):
    person = await _person()
    schedule = await _in_progress(person)

    with patch(GET_CALL, lookup):
        assert await check_in_progress_calls_once() == 0

    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_late_webhook_after_the_check_does_not_count_the_attempt_twice(
    client: AsyncClient, business_config
):
    person = await _person()
    schedule = await _in_progress(person)
    with patch(GET_CALL, AsyncMock(return_value=EdesyCallDetail(status="not_connected"))):
        await check_in_progress_calls_once()

    await _post_call_ended(
        client,
        schedule.edesy_call_id,
        person.phone_number,
        "FAILED",
        [],
        status="failed",
        end_reason="NOT_CONNECTED",
    )

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


# --- Dispatch / API / recordings ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_saves_the_conversation_id(monkeypatch, business_config):
    monkeypatch.setattr(settings, "edesy_agent_id", "agent-test")
    person = await _person()
    schedule = CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        call_purpose="admin_scheduled",
        requested_by="admin",
    )
    await schedule.insert()

    response = EdesyPlaceCallResponse(call_id="sid-dispatch", conversation_id="conv-dispatch")
    with patch(PLACE_CALL, AsyncMock(return_value=response)):
        assert await dispatch_due_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.edesy_call_id == "sid-dispatch"
    assert refreshed.edesy_conversation_id == "conv-dispatch"


@pytest.mark.asyncio
async def test_queue_api_filters_by_several_statuses(
    client: AsyncClient, auth_headers: dict, business_config
):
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
async def test_recording_is_backfilled_for_a_no_answer_call(business_config):
    person = await _person()
    call = Call(
        person_id=str(person.id),
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="no_answer",
        edesy_call_id="sid-rec",
    )
    await call.insert()

    summaries = [EdesyCallSummary(conversationId="c-rec", callSid="sid-rec", recordingUrl="https://rec/1")]
    with patch(
        "app.workers.tasks.recording_backfill_task.edesy_client.list_calls", AsyncMock(return_value=summaries)
    ):
        assert await backfill_missing_recordings_once() == 1

    assert (await Call.get(call.id)).recording_url == "https://rec/1"


# --- Webhook without an Outcome, settled by the 1-minute check ------------------------------------

BACKFILL_GET_CALL = "app.workers.tasks.recording_backfill_task.edesy_client.get_call"
BACKFILL_LIST_CALLS = "app.workers.tasks.recording_backfill_task.edesy_client.list_calls"


def _completed(
    end_disposition: str | None = None, turn_count: int | None = None, ended_minutes_ago: float = 1
) -> EdesyCallDetail:
    end_time = (datetime.now(UTC) - timedelta(minutes=ended_minutes_ago)).isoformat().replace("+00:00", "Z")
    return EdesyCallDetail(
        status="completed", endDisposition=end_disposition, turnCount=turn_count, endTime=end_time
    )


async def _post_no_outcome(client: AsyncClient, schedule: CallSchedule, phone: str, transcript: list[dict]):
    await _post_call_ended(
        client,
        schedule.edesy_call_id,
        phone,
        None,
        transcript,
        end_reason="USER_HANGUP",
        conversation_id=schedule.edesy_conversation_id,
        turn_count=0 if transcript is SILENT else 1,
    )


@pytest.mark.asyncio
async def test_webhook_without_outcome_silent_shows_no_answer_and_waits(client: AsyncClient, business_config):
    person = await _person()
    schedule = await _in_progress(person)

    await _post_no_outcome(client, schedule, person.phone_number, SILENT)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "no_answer"
    assert call.outcome is None
    assert call.edesy_conversation_id == schedule.edesy_conversation_id
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "in_progress"
    assert refreshed.attempt_number == 1


@pytest.mark.parametrize(
    ("purpose", "extra"),
    [
        ("admin_scheduled", {}),
        ("appointment_reminder_day_before", {"requested_by": "system", "appointment_id": "apt-w"}),
    ],
)
@pytest.mark.asyncio
async def test_webhook_without_outcome_leaves_the_schedule_in_progress(
    client: AsyncClient, business_config, purpose: str, extra: dict
):
    person = await _person()
    schedule = await _in_progress(person, call_purpose=purpose, **extra)

    await _post_no_outcome(client, schedule, person.phone_number, SPOKE)

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "answered"
    assert call.outcome is None
    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.asyncio
async def test_check_retries_a_silent_no_decision_after_a_webhook_without_outcome(
    client: AsyncClient, business_config
):
    """The real case from 9 Dec: silent pick-up, webhook with no Outcome, Edesy says No Decision."""
    person = await _person()
    schedule = await _in_progress(person)
    await _post_no_outcome(client, schedule, person.phone_number, SILENT)

    with patch(GET_CALL, AsyncMock(return_value=_completed("NO_DECISION", turn_count=0))):
        assert await check_in_progress_calls_once() == 1

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == "no_answer"
    assert call.outcome == "no_decision"
    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2


@pytest.mark.asyncio
async def test_check_marks_a_silent_no_decision_on_the_last_attempt_no_response(business_config):
    person = await _person()
    schedule = await _in_progress(person, attempt_number=3)

    with patch(GET_CALL, AsyncMock(return_value=_completed("NO_DECISION", turn_count=0))):
        assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "no_response"
    assert refreshed.attempt_number == 3


@pytest.mark.parametrize(
    ("disposition", "turn_count", "schedule_status", "call_status", "outcome"),
    [
        ("NO_DECISION", 1, "completed", "answered", "no_decision"),
        ("SUCCESS", 4, "completed", "answered", "success"),
        ("CALLBACK_SCHEDULED", 2, "completed", "busy", "callback_requested"),
        ("VOICEMAIL", 1, "pending", "no_answer", "voicemail"),
        ("BUSY", 0, "pending", "line_busy", "busy"),
    ],
)
@pytest.mark.asyncio
async def test_check_applies_edesy_outcome_to_schedule_and_call(
    client: AsyncClient,
    business_config,
    disposition: str,
    turn_count: int,
    schedule_status: str,
    call_status: str,
    outcome: str,
):
    person = await _person()
    schedule = await _in_progress(person)
    await _post_no_outcome(client, schedule, person.phone_number, SPOKE if turn_count else SILENT)

    with patch(GET_CALL, AsyncMock(return_value=_completed(disposition, turn_count=turn_count))):
        assert await check_in_progress_calls_once() == 1

    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.call_status == call_status
    assert call.outcome == outcome
    assert (await CallSchedule.get(schedule.id)).status == schedule_status


@pytest.mark.asyncio
async def test_check_completes_a_silent_reminder(business_config):
    person = await _person()
    schedule = await _in_progress(
        person, call_purpose="appointment_reminder_morning", requested_by="system", appointment_id="apt-z"
    )

    with patch(GET_CALL, AsyncMock(return_value=_completed("NO_DECISION", turn_count=0))):
        assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "completed"
    assert refreshed.attempt_number == 1


@pytest.mark.asyncio
async def test_check_waits_for_edesy_outcome_for_up_to_10_minutes(client: AsyncClient, business_config):
    person = await _person()
    schedule = await _in_progress(person)
    await _post_no_outcome(client, schedule, person.phone_number, SILENT)

    with patch(GET_CALL, AsyncMock(return_value=_completed(None, turn_count=0, ended_minutes_ago=9))):
        assert await check_in_progress_calls_once() == 0

    assert (await CallSchedule.get(schedule.id)).status == "in_progress"


@pytest.mark.parametrize(
    ("turn_count", "schedule_status", "attempt"),
    [(0, "pending", 2), (3, "completed", 1), (None, "pending", 2)],
)
@pytest.mark.asyncio
async def test_check_decides_by_silence_when_edesy_has_no_outcome_after_10_minutes(
    client: AsyncClient, business_config, turn_count, schedule_status: str, attempt: int
):
    """turnCount None -> falls back to our saved transcript (silent here)."""
    person = await _person()
    schedule = await _in_progress(person)
    await _post_no_outcome(client, schedule, person.phone_number, SPOKE if turn_count else SILENT)

    with patch(
        GET_CALL, AsyncMock(return_value=_completed(None, turn_count=turn_count, ended_minutes_ago=11))
    ):
        assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == schedule_status
    assert refreshed.attempt_number == attempt
    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    assert call.outcome is None
    assert call.call_status == ("answered" if turn_count else "no_answer")


@pytest.mark.asyncio
async def test_check_applies_the_rules_when_no_webhook_ever_arrived(business_config):
    person = await _person()
    schedule = await _in_progress(person)

    with patch(GET_CALL, AsyncMock(return_value=_completed("NO_DECISION", turn_count=0))):
        assert await check_in_progress_calls_once() == 1

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id) is None


@pytest.mark.asyncio
async def test_late_webhook_after_the_check_settled_a_silent_call_does_not_count_twice(
    client: AsyncClient, business_config
):
    person = await _person()
    schedule = await _in_progress(person)
    with patch(GET_CALL, AsyncMock(return_value=_completed("NO_DECISION", turn_count=0))):
        assert await check_in_progress_calls_once() == 1

    # Late webhook — with or without an Outcome, the attempt was already counted.
    await _post_no_outcome(client, schedule, person.phone_number, SILENT)
    await _post_call_ended(client, schedule.edesy_call_id, person.phone_number, "NO_DECISION", SILENT)

    refreshed = await CallSchedule.get(schedule.id)
    assert refreshed.status == "pending"
    assert refreshed.attempt_number == 2
    assert (await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)).call_status == "no_answer"


@pytest.mark.asyncio
async def test_backfill_fills_a_missing_outcome_from_edesy(business_config):
    person = await _person()
    waiting = Call(
        person_id=str(person.id),
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="no_answer",
        edesy_call_id="sid-out-1",
        edesy_conversation_id="conv-out-1",
        recording_url="https://rec/x",
    )
    still_empty = Call(
        person_id=str(person.id),
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="answered",
        edesy_call_id="sid-out-2",
        edesy_conversation_id="conv-out-2",
        recording_url="https://rec/y",
    )
    await waiting.insert()
    await still_empty.insert()

    details = {"conv-out-1": _completed("NO_DECISION", turn_count=0), "conv-out-2": _completed(None)}
    get_call = AsyncMock(side_effect=lambda conv: details[conv])
    with patch(BACKFILL_GET_CALL, get_call), patch(BACKFILL_LIST_CALLS, AsyncMock(return_value=[])):
        await backfill_missing_recordings_once()

    filled = await Call.get(waiting.id)
    assert filled.outcome == "no_decision"
    assert filled.call_status == "no_answer"  # status is left as it was
    assert (await Call.get(still_empty.id)).outcome is None
