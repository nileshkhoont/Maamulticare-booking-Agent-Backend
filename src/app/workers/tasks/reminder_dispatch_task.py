import asyncio
from datetime import UTC, date, datetime, timedelta

from beanie.operators import Set

from app.core.config import settings
from app.core.constants import (
    CallPurpose,
    CallScheduleStatus,
    VoiceProvider,
)
from app.core.exceptions import SarvamIntegrationError, SarvamPlacementUncertainError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.sarvam.apps import app_for_purpose
from app.integrations.sarvam.client import sarvam_client
from app.integrations.sarvam.variables import build_reminder_variables
from app.integrations.sarvam.webhook_security import outbound_webhook_url
from app.models.appointment import Appointment
from app.models.call_schedule import CallSchedule
from app.repositories.appointment_repository import ACTIVE_STATUSES
from app.repositories.call_schedule_repository import call_schedule_repository
from app.repositories.person_repository import person_repository
from app.utils.datetime_utils import (
    BUSINESS_TIMEZONE,
    ensure_utc,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

REMINDER_PURPOSES = [
    CallPurpose.appointment_reminder_day_before,
    CallPurpose.appointment_reminder_morning,
]


def _ist_dt(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, 0, tzinfo=BUSINESS_TIMEZONE)


async def dispatch_reminder_calls_once() -> int:
    """Core reminder dispatch tick: enforces wall-clock batch slotting, concurrency limits,
    window guards, and places the calls through Sarvam (day-before and morning reminders each use
    their own agent; the booking agent is never used for reminders).
    """
    if not settings.reminders_enabled:
        return 0

    if not (
        app_for_purpose(CallPurpose.appointment_reminder_day_before)
        or app_for_purpose(CallPurpose.appointment_reminder_morning)
    ):
        logger.warning(
            "reminder_dispatch_skipped",
            reason="SARVAM_DAY_BEFORE_APP_ID/_VERSION and SARVAM_MORNING_APP_ID/_VERSION not configured",
        )
        return 0
    if not settings.sarvam_outbound_webhook_token_secret:
        logger.warning(
            "reminder_dispatch_skipped", reason="SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET is not configured"
        )
        return 0

    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)

    # a. Compute the current 5-minute slot in IST, aligned to wall-clock multiples of REMINDER_BATCH_GAP_MINUTES
    gap_minutes = max(1, settings.reminder_batch_gap_minutes)
    minute_bucket = (now_ist.minute // gap_minutes) * gap_minutes
    slot_start_ist = now_ist.replace(minute=minute_bucket, second=0, microsecond=0)
    slot_end_ist = slot_start_ist + timedelta(minutes=gap_minutes)
    slot_start_utc = slot_start_ist.astimezone(UTC)
    slot_end_utc = slot_end_ist.astimezone(UTC)

    # b. already_in_slot = count of reminder schedules with dispatched_at inside this slot
    already_in_slot = await call_schedule_repository.count_dispatched_in_range(
        slot_start_utc, slot_end_utc, REMINDER_PURPOSES
    )
    slots_left = settings.reminder_batch_size - already_in_slot
    if slots_left <= 0:
        logger.debug(
            "reminder_dispatch_slot_full",
            slot=slot_start_ist.strftime("%H:%M"),
            already_in_slot=already_in_slot,
            batch_size=settings.reminder_batch_size,
        )
        return 0

    # c. active_now = count of reminder schedules with status in_progress and dispatched_at within MAX_DURATION
    stuck_cutoff_utc = now_utc - timedelta(minutes=settings.reminder_call_max_duration_minutes)
    active_now = await call_schedule_repository.count_active_in_progress(
        stuck_cutoff_utc, REMINDER_PURPOSES
    )
    capacity = min(slots_left, settings.reminder_max_concurrent_calls - active_now)
    if capacity <= 0:
        logger.debug(
            "reminder_dispatch_concurrency_capped",
            active_now=active_now,
            max_concurrent=settings.reminder_max_concurrent_calls,
        )
        return 0

    # d. Take up to `capacity` rows from list_due_reminders
    candidates = await call_schedule_repository.list_due_reminders(now_utc, limit=capacity)
    if not candidates:
        return 0

    dispatched_count = 0
    skipped_count = 0

    for candidate in candidates:
        if not candidate.appointment_id:
            candidate.status = CallScheduleStatus.cancelled
            await candidate.save()
            skipped_count += 1
            continue

        apt = await Appointment.get(candidate.appointment_id)
        if apt is None or apt.is_deleted or apt.status not in ACTIVE_STATUSES:
            candidate.status = CallScheduleStatus.cancelled
            await candidate.save()
            skipped_count += 1
            continue

        # Check if response already recorded
        if (
            candidate.call_purpose == CallPurpose.appointment_reminder_day_before
            and apt.day_before_response is not None
        ):
            candidate.status = CallScheduleStatus.cancelled
            await candidate.save()
            skipped_count += 1
            continue

        if (
            candidate.call_purpose == CallPurpose.appointment_reminder_morning
            and (apt.morning_response is not None or apt.status == "confirmed")
        ):
            candidate.status = CallScheduleStatus.cancelled
            await candidate.save()
            skipped_count += 1
            continue

        # Validate calling window in IST
        cand_date = now_ist.date()
        if candidate.call_purpose == CallPurpose.appointment_reminder_day_before:
            window_start = _ist_dt(cand_date, settings.reminder_day_before_start)
            window_end = _ist_dt(cand_date, settings.reminder_day_before_end)
            if now_ist > window_end:
                candidate.status = CallScheduleStatus.missed
                await candidate.save()
                skipped_count += 1
                continue
            if now_ist < window_start:
                skipped_count += 1
                continue
        elif candidate.call_purpose == CallPurpose.appointment_reminder_morning:
            window_start = _ist_dt(cand_date, settings.reminder_morning_start)
            window_end = _ist_dt(cand_date, settings.reminder_morning_end)
            cutoff_utc = (candidate.appointment_datetime or apt.appointment_datetime) - timedelta(
                minutes=settings.reminder_morning_cutoff_minutes
            )
            if now_ist > window_end or now_utc > cutoff_utc:
                candidate.status = CallScheduleStatus.missed
                await candidate.save()
                skipped_count += 1
                continue
            if now_ist < window_start:
                skipped_count += 1
                continue

        app = app_for_purpose(candidate.call_purpose)
        if app is None:
            logger.warning(
                "reminder_dispatch_skipped",
                reason=f"No agent ID configured for {candidate.call_purpose.value}",
                schedule_id=str(candidate.id),
            )
            skipped_count += 1
            continue

        # e. Otherwise claim_for_dispatch and place call
        schedule = await call_schedule_repository.claim_for_dispatch(candidate.id, dispatched_at=now_utc)
        if schedule is None:
            skipped_count += 1
            continue

        person = await person_repository.get_by_id(schedule.person_id)
        if person is None or not person.phone_number:
            logger.error("reminder_dispatch_person_not_found", schedule_id=str(schedule.id))
            await schedule.update(Set({CallSchedule.status: CallScheduleStatus.missed}))
            skipped_count += 1
            continue

        reminder_type = (
            "day_before"
            if schedule.call_purpose == CallPurpose.appointment_reminder_day_before
            else "morning"
        )
        variables = build_reminder_variables(
            person=person,
            reminder_type=reminder_type,
            appointment_datetime=schedule.appointment_datetime or apt.appointment_datetime,
            appointment_id=str(apt.id),
            appointment_datetime_utc=apt.appointment_datetime,
            call_ref=str(schedule.id),
        )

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
                webhook_metadata={
                    "call_schedule_id": str(schedule.id),
                    "attempt_number": schedule.attempt_number,
                },
            )
        except SarvamPlacementUncertainError as exc:
            # Maybe ringing: left in_progress for its webhook / the stuck-call sweep, never placed
            # twice (see outbound_call_task's module docstring).
            logger.error("reminder_dispatch_uncertain", schedule_id=str(schedule.id), error=str(exc))
            continue
        except SarvamIntegrationError as exc:
            logger.error(
                "reminder_dispatch_sarvam_error",
                schedule_id=str(schedule.id),
                error=str(exc),
            )
            await schedule.update(Set({CallSchedule.status: CallScheduleStatus.missed}))
            continue

        await schedule.update(Set({CallSchedule.provider_call_id: attempt_id}))
        dispatched_count += 1
        logger.info(
            "reminder_call_dispatched",
            schedule_id=str(schedule.id),
            attempt_id=attempt_id,
            purpose=schedule.call_purpose,
            attempt=schedule.attempt_number,
        )

    # f. Log one line per tick
    remaining_due = len(await call_schedule_repository.list_due_reminders(now_utc, limit=100))
    logger.info(
        "reminder_dispatch_tick",
        slot=slot_start_ist.strftime("%H:%M"),
        dispatched=dispatched_count,
        skipped=skipped_count,
        queue_remaining=remaining_due,
    )

    # Overflow warning if window ended and schedules remain unreached
    day_before_end = _ist_dt(now_ist.date(), settings.reminder_day_before_end)
    morning_end = _ist_dt(now_ist.date(), settings.reminder_morning_end)
    if (now_ist > day_before_end or now_ist > morning_end) and remaining_due > 0:
        logger.warning(
            "reminder_dispatch_window_overflow",
            queue_remaining=remaining_due,
            note="Window end passed with reminder schedules still unreached",
        )

    return dispatched_count


@celery_app.task(name="app.workers.tasks.reminder_dispatch_task.dispatch_reminder_calls")
def dispatch_reminder_calls() -> None:
    async def _run() -> None:
        await connect_db()
        try:
            dispatched = await dispatch_reminder_calls_once()
            if dispatched:
                logger.info("reminder_dispatched_calls", count=dispatched)
        finally:
            await close_db()

    asyncio.run(_run())
