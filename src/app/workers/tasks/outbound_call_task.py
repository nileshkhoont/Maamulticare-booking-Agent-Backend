"""Picks up due call_schedules entries and places each call through Sarvam's Instant Outbound
API. A schedule is claimed out of "pending" with one atomic find_one_and_update before dispatch, so
the same due entry is never picked up twice by overlapping polls.

Sarvam has no idempotency key, so a placement is never retried blindly (plan D11):
- certainly not placed (Sarvam refused it, e.g. 422, or was unreachable) -> retry_or_finalize,
  exactly as before;
- maybe placed (timed out after sending, or a server error) -> left in_progress. If Sarvam did
  place it, the call's own webhook (its URL carries this schedule id) settles the row; otherwise the
  stuck-call sweep (missed_call_retry_task.py) does, after STUCK_THRESHOLD_MINUTES.
"""

import asyncio
from datetime import UTC, datetime

from beanie.operators import Set

from app.core.config import settings
from app.core.constants import CallPurpose, CallScheduleStatus, VoiceProvider
from app.core.exceptions import SarvamIntegrationError, SarvamPlacementUncertainError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.sarvam.apps import app_for_purpose
from app.integrations.sarvam.client import sarvam_client
from app.integrations.sarvam.variables import (
    build_call_variables,
    build_web_enquiry_call_variables,
)
from app.integrations.sarvam.webhook_security import outbound_webhook_url
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.repositories.appointment_repository import appointment_repository
from app.repositories.call_schedule_repository import call_schedule_repository
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def webhook_metadata(schedule: CallSchedule) -> dict:
    """Echoed back by Sarvam in the call's webhook — the attempt the URL token was issued for."""
    return {"call_schedule_id": str(schedule.id), "attempt_number": schedule.attempt_number}


async def dispatch_due_calls_once() -> int:
    """Core dispatch logic — assumes the DB is already connected. Shared by the standalone Celery
    task below and by workers/inprocess_scheduler.py (a Redis/Celery-free dev fallback that runs
    this same logic on a timer inside the API process itself).
    """
    if not (app_for_purpose(CallPurpose.admin_scheduled) or app_for_purpose(CallPurpose.web_enquiry)):
        logger.warning(
            "outbound_call_task_skipped",
            reason="Neither SARVAM_MAIN_APP_ID/_VERSION nor SARVAM_WEB_ENQUIRY_APP_ID/_VERSION is configured",
        )
        return 0
    if not settings.sarvam_outbound_webhook_token_secret:
        logger.warning(
            "outbound_call_task_skipped", reason="SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET is not configured"
        )
        return 0

    dispatched = 0
    due = await call_schedule_repository.list_due(
        datetime.now(UTC),
        exclude_purposes=[
            CallPurpose.appointment_reminder_day_before,
            CallPurpose.appointment_reminder_morning,
        ],
    )
    for candidate in due:
        app = app_for_purpose(candidate.call_purpose)
        if app is None:
            reason = (
                "SARVAM_WEB_ENQUIRY_APP_ID/_VERSION not configured"
                if candidate.call_purpose == CallPurpose.web_enquiry
                else "SARVAM_MAIN_APP_ID/_VERSION not configured"
            )
            logger.warning(
                "outbound_call_task_skipped",
                schedule_id=str(candidate.id),
                call_purpose=candidate.call_purpose,
                reason=reason,
            )
            continue

        # Atomic pending -> in_progress claim (also stamps dispatched_at). If it returns None,
        # another overlapping tick already claimed this row, or an admin cancelled it since
        # list_due read it — either way, it must not be placed by this tick.
        schedule = await call_schedule_repository.claim_for_dispatch(candidate.id)
        if schedule is None:
            logger.info("outbound_call_already_claimed", schedule_id=str(candidate.id))
            continue

        # Every write below is a $set of only the field it changes (never schedule.save()): the
        # call's webhook (services/sarvam_call_service.py) can finalize this same row at any
        # moment once the call is placed, and a full-document save would overwrite its result.
        person = await Person.get(schedule.person_id)
        if person is None or person.is_deleted:
            logger.error("outbound_call_person_missing", schedule_id=str(schedule.id))
            await schedule.update(Set({CallSchedule.status: CallScheduleStatus.cancelled}))
            continue

        upcoming_appointments = await appointment_repository.list_upcoming_for_person(schedule.person_id)
        # Only bother looking for a past ("expired") appointment when there's nothing upcoming —
        # it's only ever used for that branch (see build_call_variables).
        last_expired_appointment = (
            None
            if upcoming_appointments
            else await appointment_repository.get_active_for_person(schedule.person_id)
        )
        call_ref = str(schedule.id)
        if schedule.call_purpose == CallPurpose.web_enquiry:
            # Latest form linked to this call (several forms can share one pending call).
            enquiry = (
                await WebEnquiry.find(WebEnquiry.call_schedule_id == str(schedule.id))
                .sort(-WebEnquiry.created_at)
                .first_or_none()
            )
            variables = build_web_enquiry_call_variables(
                person, upcoming_appointments, last_expired_appointment, enquiry, call_ref=call_ref
            )
        else:
            variables = build_call_variables(
                person, upcoming_appointments, last_expired_appointment, call_ref=call_ref
            )

        # Forget the previous attempt's ids before this attempt is placed.
        await schedule.update(
            Set(
                {
                    CallSchedule.provider: VoiceProvider.sarvam,
                    CallSchedule.provider_call_id: None,
                    CallSchedule.provider_conversation_id: None,
                }
            )
        )
        try:
            attempt_id = await sarvam_client.place_outbound_call(
                app_id=app.app_id,
                app_version=app.version,
                phone_number=person.phone_number,
                agent_variables=variables,
                webhook_url=outbound_webhook_url(str(schedule.id), schedule.attempt_number),
                webhook_metadata=webhook_metadata(schedule),
            )
        except SarvamPlacementUncertainError as exc:
            # Maybe ringing: never placed a second time automatically (see module docstring).
            logger.error(
                "outbound_call_dispatch_uncertain",
                schedule_id=str(schedule.id),
                attempt=schedule.attempt_number,
                error=str(exc),
            )
            continue
        except SarvamIntegrationError as exc:
            # Not placed at all: retried after a short gap while attempts are left, otherwise
            # marked missed — see call_schedule_repository.retry_or_finalize.
            new_status = await call_schedule_repository.retry_or_finalize(schedule)
            logger.error(
                "outbound_call_dispatch_failed",
                schedule_id=str(schedule.id),
                attempt=schedule.attempt_number,
                new_status=new_status,
                error=str(exc),
            )
            continue

        # Only the attempt id: the webhook may already have stored this attempt's interaction id.
        await schedule.update(Set({CallSchedule.provider_call_id: attempt_id}))
        dispatched += 1
        logger.info(
            "outbound_call_dispatched",
            schedule_id=str(schedule.id),
            attempt_id=attempt_id,
            attempt=schedule.attempt_number,
        )
    return dispatched


async def _dispatch_due_calls() -> int:
    """Standalone entry point for the Celery task — owns its own DB connection since it runs in
    a separate worker process from the API.
    """
    await connect_db()
    try:
        return await dispatch_due_calls_once()
    finally:
        await close_db()


@celery_app.task(name="app.workers.tasks.outbound_call_task.dispatch_due_calls")
def dispatch_due_calls() -> int:
    return asyncio.run(_dispatch_due_calls())
