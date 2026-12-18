"""The 5-minute backfill: Sarvam transcripts (and outcomes) a call's webhook couldn't get."""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.constants import CallStatus, CallType, Direction
from app.integrations.sarvam.schemas import Attempt
from app.models.call import Call
from app.models.person import Person
from app.workers.tasks import recording_backfill_task
from app.workers.tasks.recording_backfill_task import backfill_missing_recordings_once


@pytest.mark.asyncio
async def test_no_candidates_never_calls_sarvam(fake_sarvam):
    assert await backfill_missing_recordings_once() == 0
    assert fake_sarvam.attempt_lookups == []


@pytest.mark.asyncio
async def test_fills_only_the_matching_sarvam_call_transcript(fake_sarvam):
    person = Person(phone_number="+919510211376")
    await person.insert()

    def _call(**fields) -> Call:
        base = dict(
            person_id=str(person.id),
            call_type=CallType.inbound,
            direction=Direction.inbound,
            call_status=CallStatus.answered,
            provider="sarvam",
            outcome="success",
        )
        base.update(fields)
        return Call(**base)

    target = _call(provider_conversation_id="20261215/fill-me")
    already_has_one = _call(provider_conversation_id="20261215/has-one", transcript="agent: kept")
    old_edesy_call = _call(provider="edesy", provider_conversation_id="conv-old")
    too_old = _call(provider_conversation_id="20261215/too-old")
    for call in (target, already_has_one, old_edesy_call, too_old):
        await call.insert()
    too_old.created_at = datetime.now(UTC) - timedelta(hours=recording_backfill_task.GIVE_UP_AFTER_HOURS + 1)
    await too_old.save()

    for interaction_id in ("20261215/fill-me", "20261215/has-one", "conv-old", "20261215/too-old"):
        fake_sarvam.add_transcript(interaction_id, [("assistant", "નમસ્તે!"), ("user", "Hello")])

    assert await backfill_missing_recordings_once() == 1

    assert (await Call.get(target.id)).transcript == "agent: નમસ્તે!\nuser: Hello"
    assert (await Call.get(already_has_one.id)).transcript == "agent: kept"
    assert (await Call.get(old_edesy_call.id)).transcript is None
    assert (await Call.get(too_old.id)).transcript is None


@pytest.mark.asyncio
async def test_outcome_is_filled_for_outbound_calls_only(fake_sarvam):
    person = Person(phone_number="+919510211376")
    await person.insert()
    outbound = Call(
        person_id=str(person.id),
        call_type=CallType.outbound_admin_scheduled,
        direction=Direction.outbound,
        call_status=CallStatus.answered,
        provider="sarvam",
        provider_call_id="attempt-outcome",
        provider_conversation_id="20261215/outcome",
        transcript="agent: Hello\nuser: Hi",
    )
    await outbound.insert()
    fake_sarvam.attempts["attempt-outcome"] = Attempt(
        attempt_id="attempt-outcome", agent_variables={"disposition": "SUCCESS"}
    )

    assert await backfill_missing_recordings_once() == 1
    assert (await Call.get(outbound.id)).outcome == "success"


@pytest.mark.asyncio
async def test_sarvam_failure_is_swallowed_not_raised(fake_sarvam):
    """Sarvam down — the sweep must degrade gracefully, never crash the Beat schedule or the
    in-process scheduler."""
    person = Person(phone_number="+919510211376")
    await person.insert()
    call = Call(
        person_id=str(person.id),
        call_type=CallType.outbound_admin_scheduled,
        direction=Direction.outbound,
        call_status=CallStatus.answered,
        provider="sarvam",
        provider_conversation_id="20261215/down",
    )
    await call.insert()
    fake_sarvam.transcript_error = True

    assert await backfill_missing_recordings_once() == 0
    assert (await Call.get(call.id)).transcript is None
