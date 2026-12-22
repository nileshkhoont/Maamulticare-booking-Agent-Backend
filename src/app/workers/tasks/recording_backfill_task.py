"""Safety-net sweep for calls missing a recording_url. call_service.py already tries to fetch it
synchronously the moment call.ended fires, but that isn't reliable on its own — confirmed live
2026-09-22: a real call's recording only appeared on Edesy's own list endpoint several minutes
after its call.ended webhook had already been processed (upload/transcoding lag on Edesy's side).
This periodically retries for any call still missing one, for a bounded window.

The same sweep also fills in a missing Outcome: when the person stays silent or hangs up, Edesy's
call.ended webhook carries no Outcome and Edesy only sets it (`endDisposition`) afterwards. The
1-minute check (call_status_check_task.py) normally copies it across while settling the scheduled
call; this catches the rest (e.g. Edesy's Outcome arrived after the 10-minute silence decision).
Only `outcome` is written here — the call status and the scheduled call are left as they are.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from beanie.operators import Set

from app.core.constants import CallStatus, Direction
from app.core.exceptions import EdesyIntegrationError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.edesy.client import edesy_client
from app.models.call import Call
from app.repositories.person_repository import person_repository
from app.services.call_outcome_rules import map_outcome, norm
from app.services.call_service import extract_city_from_edesy_detail
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

# Stop retrying after this long — a call still missing a recording after this either never had
# one (e.g. a very short or failed call) or Edesy's own copy isn't coming; no point polling
# forever on something that will never resolve.
GIVE_UP_AFTER_HOURS = 6
CITY_BACKFILL_WINDOW = timedelta(minutes=20)
_CITY_EXTRACTION_SETTLE_GRACE = timedelta(minutes=2)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def fill_missing_outcomes(cutoff: datetime) -> int:
    """Outbound calls saved without an Outcome: copy Edesy's Outcome in once it exists."""
    pending = await Call.find(
        Call.direction == Direction.outbound,
        Call.outcome == None,  # noqa: E711
        Call.edesy_conversation_id != None,  # noqa: E711
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= cutoff,
    ).to_list()
    filled = 0
    for call in pending:
        try:
            detail = await edesy_client.get_call(call.edesy_conversation_id)
        except EdesyIntegrationError:
            logger.warning("outcome_backfill_lookup_failed", call_id=str(call.id))
            continue
        if detail is None or not norm(detail.endDisposition):
            continue
        outcome = map_outcome(detail.endDisposition)
        # Outcome only, and only if nothing filled it meanwhile (webhook / 1-minute check).
        await Call.find_one(Call.id == call.id, Call.outcome == None).update(  # noqa: E711
            Set({Call.outcome: outcome})
        )
        filled += 1
        logger.info("outcome_backfilled", call_id=str(call.id), outcome=outcome)
    return filled


async def fill_missing_extracted_cities(now: datetime | None = None) -> int:
    """Short-window safety net for answered calls whose Edesy Post-Call Extraction arrived
    shortly after call.ended was processed. Checks each recent answered call at most once
    once extraction settles (even if the person already had an older/misheard city), and
    skips if a newer call exists for that person.
    """
    reference_now = _as_utc(now or datetime.now(UTC))
    city_cutoff = reference_now - CITY_BACKFILL_WINDOW
    settle_cutoff = reference_now - _CITY_EXTRACTION_SETTLE_GRACE
    recent_answered = await Call.find(
        Call.call_status == CallStatus.answered,
        Call.edesy_conversation_id != None,  # noqa: E711
        {"city_extraction_synced": {"$ne": True}},
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= city_cutoff,
    ).to_list()
    filled = 0
    for call in recent_answered:
        if not call.person_id or call.person_id == "unknown" or not call.edesy_conversation_id:
            continue
        newer_call = await Call.find_one(
            Call.person_id == call.person_id,
            Call.is_deleted == False,  # noqa: E712
            Call.created_at > call.created_at,
        )
        if newer_call is not None:
            await call.update(Set({Call.city_extraction_synced: True}))
            continue
        try:
            detail = await edesy_client.get_call(call.edesy_conversation_id)
        except EdesyIntegrationError:
            logger.warning("city_backfill_lookup_failed", call_id=str(call.id))
            continue
        city = extract_city_from_edesy_detail(detail)
        if not city:
            if detail is not None and _as_utc(call.created_at) <= settle_cutoff:
                await call.update(Set({Call.city_extraction_synced: True}))
            continue
        person = await person_repository.get_by_id(call.person_id)
        if person is not None:
            await person_repository.apply_city_if_given(person, city=city)
            filled += 1
            logger.info("city_backfilled", call_id=str(call.id), person_id=call.person_id, city=city)
        await call.update(Set({Call.city_extraction_synced: True}))
    return filled


async def backfill_missing_recordings_once() -> int:
    """Core sweep logic — assumes the DB is already connected. Shared by the standalone Celery
    task below and by workers/inprocess_scheduler.py. Returns how many recordings it filled.
    """
    cutoff = datetime.now(UTC) - timedelta(hours=GIVE_UP_AFTER_HOURS)
    await fill_missing_outcomes(cutoff)
    await fill_missing_extracted_cities()
    # Every call that connected can have a recording — incl. ones where nobody was reached
    # (silent pick-up, voicemail, line busy, failed mid-call).
    missing = await Call.find(
        {
            "call_status": {
                "$in": [
                    CallStatus.answered.value,
                    CallStatus.no_answer.value,
                    CallStatus.line_busy.value,
                    CallStatus.failed.value,
                ]
            }
        },
        Call.recording_url == None,  # noqa: E711
        Call.is_deleted == False,  # noqa: E712
        Call.created_at >= cutoff,
    ).to_list()
    if not missing:
        return 0

    try:
        edesy_calls = await edesy_client.list_calls()
    except EdesyIntegrationError:
        logger.warning("recording_backfill_list_calls_failed")
        return 0

    recordings_by_sid = {c.callSid: c.recordingUrl for c in edesy_calls if c.recordingUrl}

    filled = 0
    for call in missing:
        url = recordings_by_sid.get(call.edesy_call_id) if call.edesy_call_id else None
        if url:
            call.recording_url = url
            await call.save()
            filled += 1
            logger.info("recording_backfilled", call_id=str(call.id))
    return filled


async def _backfill_missing_recordings() -> int:
    await connect_db()
    try:
        return await backfill_missing_recordings_once()
    finally:
        await close_db()


@celery_app.task(name="app.workers.tasks.recording_backfill_task.backfill_missing_recordings")
def backfill_missing_recordings() -> int:
    return asyncio.run(_backfill_missing_recordings())
