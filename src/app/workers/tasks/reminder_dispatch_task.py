import asyncio
from datetime import UTC, date, datetime, timedelta

from beanie.operators import Set

from app.core.config import settings
from app.core.constants import (
    CallPurpose,
    CallScheduleStatus,
)
from app.core.exceptions import EdesyIntegrationError
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.integrations.edesy.client import edesy_client
from app.integrations.edesy.prompts.reminder_variables import build_reminder_variables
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


def get_reminder_agent_id(purpose: CallPurpose | str) -> str | None:
    """Returns the Edesy agent ID configured for the given reminder call purpose.

    - appointment_reminder_day_before -> EDESY_DAY_BEFORE_AGENT_ID (fallback: EDESY_REMINDER_AGENT_ID)
    - appointment_reminder_morning    -> EDESY_MORNING_AGENT_ID    (fallback: EDESY_REMINDER_AGENT_ID)
    - other purposes                  -> None (booking agent ID is NEVER used for reminders)
    """
    purpose_val = purpose.value if isinstance(purpose, CallPurpose) else str(purpose)
    if purpose_val == CallPurpose.appointment_reminder_day_before.value:
        return (
            (settings.edesy_day_before_agent_id or "").strip()
            or (settings.edesy_reminder_agent_id or "").strip()
            or None
        )
    if purpose_val == CallPurpose.appointment_reminder_morning.value:
        return (
            (settings.edesy_morning_agent_id or "").strip()
            or (settings.edesy_reminder_agent_id or "").strip()
            or None
        )
    return None


async def dispatch_reminder_calls_once() -> int:
    """Core reminder dispatch tick: enforces wall-clock batch slotting, concurrency limits,
    window guards, and triggers Edesy calls.
    """
    if not settings.reminders_enabled:
        return 0

    if not (
        settings.edesy_reminder_agent_id
        or settings.edesy_day_before_agent_id
        or settings.edesy_morning_agent_id
    ):
        logger.warning("reminder_dispatch_skipped", reason="EDESY_REMINDER_AGENT_ID not configured")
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

        agent_id = get_reminder_agent_id(candidate.call_purpose)
        if not agent_id:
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
        )
        context = {
            "call_schedule_id": str(schedule.id),
            "person_id": str(person.id),
            "appointment_id": str(apt.id),
            "reminder_type": reminder_type,
        }

        try:
            place_call_resp = await edesy_client.place_call(
                agent_id=agent_id,
                phone_number=person.phone_number,
                from_number=settings.edesy_from_number,
                idempotency_key=str(schedule.id),
                context=context,
                variables=variables,
            )
            await schedule.update(
                Set(
                    {
                        CallSchedule.edesy_call_id: place_call_resp.call_id,
                        CallSchedule.edesy_conversation_id: place_call_resp.conversation_id,
                    }
                )
            )
            dispatched_count += 1
            logger.info(
                "reminder_call_dispatched",
                schedule_id=str(schedule.id),
                edesy_call_id=place_call_resp.call_id,
                purpose=schedule.call_purpose,
                attempt=schedule.attempt_number,
            )
        except EdesyIntegrationError as exc:
            logger.error(
                "reminder_dispatch_edesy_error",
                schedule_id=str(schedule.id),
                error=str(exc),
            )
            await schedule.update(Set({CallSchedule.status: CallScheduleStatus.missed}))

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
