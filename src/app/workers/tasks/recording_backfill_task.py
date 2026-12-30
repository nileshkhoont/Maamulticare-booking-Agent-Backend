"""Safety-net sweep that fills in what a Sarvam call's webhook couldn't — for a bounded window:

- transcript: the webhook handler fetches it from Sarvam's transcripts API (original language);
  when that failed or wasn't ready yet, it is fetched again here (plan D8).
- outcome: an outbound call saved without one (its webhook had no `disposition` output variable)
  gets it from the attempt's agent variables in Sarvam's attempts list, once present. Only
  `outcome` is written — the call status and the scheduled call are left as they are.

Recordings are no longer copied anywhere: Sarvam calls are streamed on demand by
GET /calls/{id}/recording. (The module and task keep their old name so the beat schedule and the
in-process scheduler stay unchanged.)
"""

import asyncio
from datetime import UTC, datetime, timedelta

from beanie.operators import Set

from app.core.constants import Direction, VoiceProvider
from app.core.exceptions import SarvamIntegrationError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.sarvam.apps import app_id_for_call
from app.integrations.sarvam.client import sarvam_client
from app.models.call import Call
from app.repositories.call_schedule_repository import call_schedule_repository
from app.services.call_outcome_rules import map_outcome, norm
from app.services.sarvam_call_service import (
    as_utc,
    fetch_transcript_text,
    output_variable,
    parse_is_emergency,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

# Stop retrying after this long — whatever is still missing by then isn't coming.
GIVE_UP_AFTER_HOURS = 6


async def _app_id(call: Call) -> str | None:
    schedule = await call_schedule_repository.get_by_id(call.call_schedule_id) if call.call_schedule_id else None
    return app_id_for_call(call.call_type, schedule.call_purpose if schedule else None)


async def fill_missing_transcripts(cutoff: datetime) -> int:
    pending = await Call.find(
        Call.provider == VoiceProvider.sarvam,
        Call.transcript == None,  # noqa: E711
        Call.provider_conversation_id != None,  # noqa: E711
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= cutoff,
    ).to_list()
    filled = 0
    for call in pending:
        transcript = await fetch_transcript_text(await _app_id(call), call.provider_conversation_id)
        if not transcript:
            continue
        await Call.find_one(Call.id == call.id, Call.transcript == None).update(  # noqa: E711
            Set({Call.transcript: transcript})
        )
        filled += 1
        logger.info("transcript_backfilled", call_id=str(call.id))
    return filled


async def _lookup_attempt(call: Call, now: datetime, cache: dict | None = None):
    call_id = str(call.id)
    if cache is not None and call_id in cache:
        return cache[call_id]
    app_id = await _app_id(call)
    if not app_id:
        if cache is not None:
            cache[call_id] = None
        return None
    since = as_utc(call.start_time or call.created_at) - timedelta(minutes=30)
    try:
        attempt = await sarvam_client.get_attempt(app_id, call.provider_call_id, since, now)
    except SarvamIntegrationError:
        logger.warning("outcome_backfill_lookup_failed", call_id=call_id)
        if cache is not None:
            cache[call_id] = None
        return None
    if cache is not None:
        cache[call_id] = attempt
    return attempt


async def fill_missing_outcomes(cutoff: datetime, attempt_cache: dict | None = None) -> int:
    """Outbound Sarvam calls saved without an Outcome: copy the agent's disposition in once the
    attempts list has it."""
    pending = await Call.find(
        Call.provider == VoiceProvider.sarvam,
        Call.direction == Direction.outbound,
        Call.outcome == None,  # noqa: E711
        Call.provider_call_id != None,  # noqa: E711
        Call.provider_conversation_id != None,  # noqa: E711
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= cutoff,
    ).to_list()
    filled = 0
    now = datetime.now(UTC)
    for call in pending:
        attempt = await _lookup_attempt(call, now, attempt_cache)
        disposition = output_variable("disposition", attempt.agent_variables) if attempt else None
        if not norm(disposition):
            continue
        outcome = map_outcome(disposition)
        # Outcome only, and only if nothing filled it meanwhile.
        await Call.find_one(Call.id == call.id, Call.outcome == None).update(  # noqa: E711
            Set({Call.outcome: outcome})
        )
        filled += 1
        logger.info("outcome_backfilled", call_id=str(call.id), outcome=outcome)
    return filled


async def fill_missing_emergencies(cutoff: datetime, attempt_cache: dict | None = None) -> int:
    """Outbound Sarvam calls not yet flagged as emergency: check Sarvam's post-call
    `is_emergency` variable once available. Never flips True back to False."""
    pending = await Call.find(
        Call.provider == VoiceProvider.sarvam,
        Call.direction == Direction.outbound,
        {"is_emergency": {"$ne": True}},
        Call.provider_call_id != None,  # noqa: E711
        Call.provider_conversation_id != None,  # noqa: E711
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= cutoff,
    ).to_list()
    filled = 0
    now = datetime.now(UTC)
    for call in pending:
        attempt = await _lookup_attempt(call, now, attempt_cache)
        if not attempt:
            continue
        if not parse_is_emergency(output_variable("is_emergency", attempt.agent_variables)):
            continue
        result = await Call.find_one(Call.id == call.id, {"is_emergency": {"$ne": True}}).update(
            Set({Call.is_emergency: True})
        )
        if result.modified_count == 1:
            filled += 1
            logger.info("emergency_backfilled", call_id=str(call.id))
    return filled


async def backfill_missing_recordings_once() -> int:
    """Core sweep logic — assumes the DB is already connected. Shared by the standalone Celery
    task below and by workers/inprocess_scheduler.py. Returns how many calls it filled in.
    """
    cutoff = datetime.now(UTC) - timedelta(hours=GIVE_UP_AFTER_HOURS)
    attempt_cache: dict = {}
    return (
        await fill_missing_transcripts(cutoff)
        + await fill_missing_outcomes(cutoff, attempt_cache)
        + await fill_missing_emergencies(cutoff, attempt_cache)
    )


async def _backfill_missing_recordings() -> int:
    await connect_db()
    try:
        return await backfill_missing_recordings_once()
    finally:
        await close_db()


@celery_app.task(name="app.workers.tasks.recording_backfill_task.backfill_missing_recordings")
def backfill_missing_recordings() -> int:
    return asyncio.run(_backfill_missing_recordings())
