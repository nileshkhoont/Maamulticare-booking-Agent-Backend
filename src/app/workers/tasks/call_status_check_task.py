"""The fallback status check — settles scheduled calls whose Sarvam webhook never arrived.

Sarvam sends an outbound webhook for every attempt, connected or not
(services/sarvam_call_service.py), so this is only a backup for a lost or failed delivery. Every
CALL_STATUS_CHECK_INTERVAL_SECONDS, each call_schedules row still in_progress more than
CALL_STATUS_CHECK_AFTER_MINUTES after dispatch is looked up by its attempt_id in Sarvam's attempts
list (analytics API), and decided with the same rules as the webhook (services/call_outcome_rules.py):

- not connected (no_answer / busy / failed) -> retried, or missed after the last attempt;
- connected and ended at least WEBHOOK_WAIT_MINUTES ago (the webhook had its chance) -> the agent's
  `disposition` from the attempt's agent variables and whether the person spoke (Sarvam's
  transcript) decide: nobody reached -> retried / no_response; otherwise completed. If neither is
  known, the person is assumed to have spoken — never re-call someone on a guess.

Only the scheduled call is settled here (plus the caller's after-call `current_location`, saved on
the patient as the webhook would have); the call record itself is written by the webhook alone.
Not found yet (the attempts list is cached for 60 s), still ringing / talking, or a Sarvam error ->
left for the next tick. A row placed without a known attempt_id (an uncertain placement, see
outbound_call_task.py) is left to its webhook or the stuck sweep (missed_call_retry_task.py).
"""

import asyncio
from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.core.constants import CallScheduleStatus, CallStatus, VoiceProvider
from app.core.exceptions import SarvamIntegrationError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.sarvam.apps import app_id_for_call
from app.integrations.sarvam.client import sarvam_client
from app.integrations.sarvam.schemas import Attempt
from app.models.call_schedule import CallSchedule
from app.repositories.call_schedule_repository import call_schedule_repository
from app.services.call_outcome_rules import (
    CONNECTED,
    connectivity_call_status,
    norm,
    not_reached_status,
    schedule_result,
)
from app.services.sarvam_call_service import (
    as_utc,
    call_type_for_purpose,
    fetch_transcript_text,
    output_variable,
    patient_silent,
    save_caller_location,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

# How long after a connected call ended to keep waiting for its webhook before deciding here.
WEBHOOK_WAIT_MINUTES = 5
# Search window around the dispatch time when looking the attempt up.
LOOKUP_SLACK = timedelta(minutes=5)


async def _settle_connected(schedule: CallSchedule, attempt: Attempt, app_id: str) -> CallScheduleStatus | None:
    disposition = output_variable("disposition", attempt.agent_variables)
    transcript = await fetch_transcript_text(app_id, attempt.interaction_id)
    silent_known = transcript is not None
    silent = silent_known and patient_silent(transcript)

    if norm(disposition):
        not_reached = not_reached_status(disposition, silent)
    else:
        not_reached = CallStatus.no_answer if silent else None

    # The webhook would have saved this; without one, the attempt's variables carry it.
    await save_caller_location(schedule.person_id, attempt.agent_variables)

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
        s
        for s in await call_schedule_repository.list_stuck_in_progress(cutoff)
        if s.provider == VoiceProvider.sarvam and s.provider_call_id
    ]

    settled = 0
    for schedule in in_progress:
        app_id = app_id_for_call(call_type_for_purpose(schedule.call_purpose), schedule.call_purpose)
        if not app_id:
            continue
        since = as_utc(schedule.dispatched_at or schedule.created_at) - LOOKUP_SLACK
        try:
            attempt = await sarvam_client.get_attempt(app_id, schedule.provider_call_id, since, now)
        except SarvamIntegrationError:
            logger.warning("call_status_check_lookup_failed", schedule_id=str(schedule.id))
            continue
        if attempt is None:
            continue

        status = (attempt.connectivity_status or "").strip().lower()
        if connectivity_call_status(status) is not None:
            new_status = await call_schedule_repository.retry_or_finalize(schedule)
        elif status == CONNECTED:
            ended_at = as_utc(attempt.end_datetime)
            if ended_at is None or now - ended_at < timedelta(minutes=WEBHOOK_WAIT_MINUTES):
                continue  # still on the call, or its webhook may still arrive
            try:
                new_status = await _settle_connected(schedule, attempt, app_id)
            except SarvamIntegrationError:
                logger.warning("call_status_check_lookup_failed", schedule_id=str(schedule.id))
                continue
        else:
            continue

        if new_status is not None:
            settled += 1
            logger.info(
                "call_status_check_settled",
                schedule_id=str(schedule.id),
                attempt_id=schedule.provider_call_id,
                sarvam_status=status,
                disposition=output_variable("disposition", attempt.agent_variables),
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
