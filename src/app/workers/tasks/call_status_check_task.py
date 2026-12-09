"""The 1-minute status check — settles scheduled calls that Edesy's webhook alone can't:

1. Calls that never connected (cut, declined, not picked up — Edesy status `not_connected` /
   `failed`). Edesy sends NO webhook for these at all (confirmed 2026-12-09), so without this check
   they'd sit `in_progress` until the 45-minute stuck sweep (missed_call_retry_task.py).
2. Connected calls whose webhook had no Outcome. When the person stays silent or hangs up, the
   webhook carries only {"status": "completed"}; Edesy fills its Outcome (`endDisposition`, e.g.
   NO_DECISION) in afterwards. call_service.handle_call_ended leaves those rows in_progress, and
   this check reads the Outcome + turnCount from Edesy and decides with the same rules
   (services/call_outcome_rules.py). If Edesy still has no Outcome OUTCOME_WAIT_MINUTES after the
   call ended, it decides by silence: the person never spoke -> retried like a silent No Decision;
   they spoke -> completed. The same applies when the webhook never arrived at all.

Every CALL_STATUS_CHECK_INTERVAL_SECONDS, each call_schedules row still in_progress more than
CALL_STATUS_CHECK_AFTER_MINUTES after dispatch is looked up on Edesy. Still dialing, unknown, not
found or an Edesy error -> left alone for the next tick; the stuck sweep stays as the backup.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from beanie.operators import Set

from app.core.config import settings
from app.core.constants import CallScheduleStatus, CallStatus
from app.core.exceptions import EdesyIntegrationError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.edesy.client import edesy_client
from app.integrations.edesy.schemas import EdesyCallDetail
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.repositories.call_schedule_repository import call_schedule_repository
from app.services.call_outcome_rules import (
    is_patient_speaker,
    map_outcome,
    norm,
    not_reached_status,
    schedule_result,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

# Edesy call statuses meaning the call never connected (Edesy's Calls API documents
# dialing / completed / not_connected / failed).
NOT_CONNECTED_STATUSES = {"not_connected", "failed"}

# How long after a connected call ended to wait for Edesy's Outcome before deciding by silence.
OUTCOME_WAIT_MINUTES = 10


async def _lookup(schedule: CallSchedule, recent_calls: dict[str, str] | None) -> EdesyCallDetail | None:
    """The call as Edesy sees it now, or None if it can't be found."""
    if schedule.edesy_conversation_id:
        return await edesy_client.get_call(schedule.edesy_conversation_id)
    # Placed before edesy_conversation_id was saved: the recent-calls list only gives the status.
    status = (recent_calls or {}).get(schedule.edesy_call_id or "")
    return EdesyCallDetail(status=status) if status else None


def _as_utc(value: datetime) -> datetime:
    """Normalise to aware UTC. Stored/Edesy timestamps are UTC; a naive value is treated as UTC (not IST)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _patient_silent(detail: EdesyCallDetail, call: Call | None) -> bool:
    """Edesy's turnCount (0 = the person never spoke); else our saved transcript; if neither is
    known, assume they spoke — never re-call someone on a guess.
    """
    if detail.turnCount is not None:
        return detail.turnCount == 0
    if call is not None and call.transcript:
        return not any(
            text.strip() and is_patient_speaker(speaker)
            for speaker, _, text in (line.partition(":") for line in call.transcript.splitlines())
        )
    return False


async def _settle_connected(schedule: CallSchedule, detail: EdesyCallDetail, now: datetime):
    """A call Edesy reports as completed. Returns the new schedule status, None if nothing
    changed (yet).
    """
    call = await Call.find_one(Call.edesy_call_id == schedule.edesy_call_id)
    silent = _patient_silent(detail, call)
    disposition = detail.endDisposition

    if norm(disposition):
        not_reached = not_reached_status(disposition, silent)
        if call is not None:
            if not_reached is not None:
                call_status = not_reached
            elif norm(disposition) == "CALLBACK_SCHEDULED":
                call_status = CallStatus.busy
            else:
                call_status = CallStatus.answered
            await call.update(Set({Call.outcome: map_outcome(disposition), Call.call_status: call_status}))
    else:
        ended_at = _parse_time(detail.endTime) or (call.end_time if call else None) or schedule.dispatched_at
        if ended_at and now - _as_utc(ended_at) < timedelta(minutes=OUTCOME_WAIT_MINUTES):
            return None  # Edesy's Outcome may still come — check again next minute.
        not_reached = CallStatus.no_answer if silent else None
        logger.info(
            "call_status_check_outcome_timeout",
            schedule_id=str(schedule.id),
            patient_silent=silent,
        )

    if schedule_result(schedule.call_purpose, not_reached is not None) == "retry":
        return await call_schedule_repository.retry_or_finalize(schedule, CallScheduleStatus.no_response)
    if await call_schedule_repository.mark_completed_if_in_progress(schedule):
        return CallScheduleStatus.completed
    return None


async def check_in_progress_calls_once() -> int:
    """Core check logic — assumes the DB is already connected. Shared by the standalone Celery
    task below and by workers/inprocess_scheduler.py. Returns how many attempts it settled.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=settings.call_status_check_after_minutes)
    in_progress = [
        s for s in await call_schedule_repository.list_stuck_in_progress(cutoff) if s.edesy_call_id
    ]
    if not in_progress:
        return 0

    # Only fetched when some row has no conversationId, and only once per tick.
    recent_calls: dict[str, str] | None = None
    if any(not s.edesy_conversation_id for s in in_progress):
        try:
            recent_calls = {c.callSid: c.status or "" for c in await edesy_client.list_calls(limit=100)}
        except EdesyIntegrationError:
            logger.warning("call_status_check_list_failed")

    settled = 0
    for schedule in in_progress:
        try:
            detail = await _lookup(schedule, recent_calls)
        except EdesyIntegrationError:
            logger.warning("call_status_check_lookup_failed", schedule_id=str(schedule.id))
            continue
        edesy_status = ((detail.status if detail else None) or "").strip().lower()

        if edesy_status in NOT_CONNECTED_STATUSES:
            new_status = await call_schedule_repository.retry_or_finalize(schedule)
        elif edesy_status == "completed":
            new_status = await _settle_connected(schedule, detail, now)
        else:
            continue

        if new_status is not None:
            settled += 1
            logger.info(
                "call_status_check_settled",
                schedule_id=str(schedule.id),
                edesy_call_id=schedule.edesy_call_id,
                edesy_status=edesy_status,
                edesy_outcome=detail.endDisposition if detail else None,
                attempt=schedule.attempt_number,
                new_status=new_status,
            )
    return settled


async def _check_in_progress_calls() -> int:
    await connect_db()
    try:
        return await check_in_progress_calls_once()
    finally:
        await close_db()


@celery_app.task(name="app.workers.tasks.call_status_check_task.check_in_progress_calls")
def check_in_progress_calls() -> int:
    return asyncio.run(_check_in_progress_calls())
