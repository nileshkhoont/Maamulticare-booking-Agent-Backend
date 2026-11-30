import asyncio
from datetime import UTC, date, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.core.constants import (
    CallPurpose,
    CallScheduleStatus,
    RequestedBy,
)
from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.models.appointment import Appointment
from app.models.call_schedule import CallSchedule
from app.repositories.appointment_repository import ACTIVE_STATUSES
from app.utils.datetime_utils import (
    BUSINESS_TIMEZONE,
    ensure_utc,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _ist_dt(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, 0, tzinfo=BUSINESS_TIMEZONE)


async def plan_reminders_once() -> int:
    """Idempotently plans appointment confirmation calls for tomorrow night and today morning,
    and runs the sweep for cancelled/expired reminder schedules.
    """
    if not settings.reminders_enabled:
        return 0

    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()
    tomorrow_ist = today_ist + timedelta(days=1)

    created_count = 0

    # -------------------------------------------------------------------------
    # 1. NIGHT-BEFORE (DAY-BEFORE) PLANNING
    # -------------------------------------------------------------------------
    day_before_start_today = _ist_dt(today_ist, settings.reminder_day_before_start)
    day_before_end_today = _ist_dt(today_ist, settings.reminder_day_before_end)
    day_before_plan_start = day_before_start_today - timedelta(minutes=60)

    if day_before_plan_start <= now_ist <= day_before_end_today:
        start_tomorrow_ist = datetime(
            tomorrow_ist.year, tomorrow_ist.month, tomorrow_ist.day, 0, 0, 0, tzinfo=BUSINESS_TIMEZONE
        )
        end_tomorrow_ist = start_tomorrow_ist + timedelta(days=1)
        start_tomorrow_utc = start_tomorrow_ist.astimezone(UTC)
        end_tomorrow_utc = end_tomorrow_ist.astimezone(UTC)

        appointments_tomorrow = await Appointment.find(
            {"status": {"$in": [s.value for s in ACTIVE_STATUSES]}},
            Appointment.appointment_datetime >= start_tomorrow_utc,
            Appointment.appointment_datetime < end_tomorrow_utc,
            Appointment.is_deleted == False,  # noqa: E712
        ).to_list()

        cutoff_created_at_utc = day_before_start_today.astimezone(UTC)

        for apt in appointments_tomorrow:
            # Skip if booked too late
            if ensure_utc(apt.created_at) >= cutoff_created_at_utc:
                continue
            # Skip if day_before_response is already set
            if apt.day_before_response is not None:
                continue

            existing_schedules = (
                await CallSchedule.find(
                    CallSchedule.appointment_id == str(apt.id),
                    CallSchedule.call_purpose == CallPurpose.appointment_reminder_day_before,
                    CallSchedule.is_deleted == False,  # noqa: E712
                )
                .sort(+CallSchedule.attempt_number)
                .to_list()
            )

            if not existing_schedules:
                # Attempt 1: scheduled_at = DAY_BEFORE_START today IST
                scheduled_at = day_before_start_today.astimezone(UTC)
                schedule = CallSchedule(
                    person_id=str(apt.person_id),
                    appointment_id=str(apt.id),
                    appointment_datetime=apt.appointment_datetime,
                    scheduled_at=scheduled_at,
                    call_purpose=CallPurpose.appointment_reminder_day_before,
                    requested_by=RequestedBy.system,
                    status=CallScheduleStatus.pending,
                    attempt_number=1,
                )
                try:
                    await schedule.insert()
                    created_count += 1
                except DuplicateKeyError:
                    pass
            else:
                last_sched = existing_schedules[-1]
                n = last_sched.attempt_number
                # Attempt N+1: only if attempt N is terminal (completed or missed),
                # day_before_response is empty, N < MAX_ATTEMPTS, and
                # (attempt N dispatched_at + RETRY_GAP) < DAY_BEFORE_END
                if (
                    last_sched.status in (CallScheduleStatus.completed, CallScheduleStatus.missed)
                    and last_sched.dispatched_at is not None
                    and n < settings.reminder_max_attempts
                ):
                    next_scheduled_ist = last_sched.dispatched_at.astimezone(BUSINESS_TIMEZONE) + timedelta(
                        minutes=settings.reminder_retry_gap_minutes
                    )
                    if next_scheduled_ist < day_before_end_today:
                        next_schedule = CallSchedule(
                            person_id=str(apt.person_id),
                            appointment_id=str(apt.id),
                            appointment_datetime=apt.appointment_datetime,
                            scheduled_at=next_scheduled_ist.astimezone(UTC),
                            call_purpose=CallPurpose.appointment_reminder_day_before,
                            requested_by=RequestedBy.system,
                            status=CallScheduleStatus.pending,
                            attempt_number=n + 1,
                        )
                        try:
                            await next_schedule.insert()
                            created_count += 1
                        except DuplicateKeyError:
                            pass

    # -------------------------------------------------------------------------
    # 2. MORNING-OF PLANNING
    # -------------------------------------------------------------------------
    morning_start_today = _ist_dt(today_ist, settings.reminder_morning_start)
    morning_end_today = _ist_dt(today_ist, settings.reminder_morning_end)
    morning_plan_start = morning_start_today - timedelta(minutes=30)

    if morning_plan_start <= now_ist <= morning_end_today:
        start_today_ist = datetime(
            today_ist.year, today_ist.month, today_ist.day, 0, 0, 0, tzinfo=BUSINESS_TIMEZONE
        )
        end_today_ist = start_today_ist + timedelta(days=1)
        start_today_utc = start_today_ist.astimezone(UTC)
        end_today_utc = end_today_ist.astimezone(UTC)

        appointments_today = await Appointment.find(
            {"status": {"$in": [s.value for s in ACTIVE_STATUSES]}},
            Appointment.appointment_datetime >= start_today_utc,
            Appointment.appointment_datetime < end_today_utc,
            Appointment.is_deleted == False,  # noqa: E712
        ).to_list()

        cutoff_created_at_utc = morning_start_today.astimezone(UTC)

        for apt in appointments_today:
            # Skip if booked today, no need to confirm
            if ensure_utc(apt.created_at) >= cutoff_created_at_utc:
                continue
            # Skip if already confirmed, morning_response already set, or day_before_response == "wants_cancel"
            if (
                apt.status == "confirmed"
                or apt.morning_response is not None
                or apt.day_before_response == "wants_cancel"
            ):
                continue

            existing_schedules = (
                await CallSchedule.find(
                    CallSchedule.appointment_id == str(apt.id),
                    CallSchedule.call_purpose == CallPurpose.appointment_reminder_morning,
                    CallSchedule.is_deleted == False,  # noqa: E712
                )
                .sort(+CallSchedule.attempt_number)
                .to_list()
            )

            morning_start_utc = morning_start_today.astimezone(UTC)
            morning_end_utc = morning_end_today.astimezone(UTC)
            apt_cutoff_utc = apt.appointment_datetime - timedelta(
                minutes=settings.reminder_morning_cutoff_minutes
            )

            if not existing_schedules:
                # Attempt 1: scheduled_at = max(now, MORNING_START today IST)
                scheduled_at = max(now_utc, morning_start_utc)
                if scheduled_at <= apt_cutoff_utc:
                    schedule = CallSchedule(
                        person_id=str(apt.person_id),
                        appointment_id=str(apt.id),
                        appointment_datetime=apt.appointment_datetime,
                        scheduled_at=scheduled_at,
                        call_purpose=CallPurpose.appointment_reminder_morning,
                        requested_by=RequestedBy.system,
                        status=CallScheduleStatus.pending,
                        attempt_number=1,
                    )
                    try:
                        await schedule.insert()
                        created_count += 1
                    except DuplicateKeyError:
                        pass
            else:
                last_sched = existing_schedules[-1]
                n = last_sched.attempt_number
                # Attempt N+1: only if attempt N is terminal, morning_response is empty,
                # N < MAX_ATTEMPTS, and new scheduled_at (dispatched_at + RETRY_GAP)
                # <= appointment_datetime - MORNING_CUTOFF and < MORNING_END
                if (
                    last_sched.status in (CallScheduleStatus.completed, CallScheduleStatus.missed)
                    and last_sched.dispatched_at is not None
                    and n < settings.reminder_max_attempts
                ):
                    next_scheduled_utc = last_sched.dispatched_at + timedelta(
                        minutes=settings.reminder_retry_gap_minutes
                    )
                    if next_scheduled_utc <= apt_cutoff_utc and next_scheduled_utc < morning_end_utc:
                        next_schedule = CallSchedule(
                            person_id=str(apt.person_id),
                            appointment_id=str(apt.id),
                            appointment_datetime=apt.appointment_datetime,
                            scheduled_at=next_scheduled_utc,
                            call_purpose=CallPurpose.appointment_reminder_morning,
                            requested_by=RequestedBy.system,
                            status=CallScheduleStatus.pending,
                            attempt_number=n + 1,
                        )
                        try:
                            await next_schedule.insert()
                            created_count += 1
                        except DuplicateKeyError:
                            pass

    # -------------------------------------------------------------------------
    # 3. SWEEP: Cancel orphaned schedules, mark ended-window schedules missed
    # -------------------------------------------------------------------------
    pending_reminders = await CallSchedule.find(
        CallSchedule.status == CallScheduleStatus.pending,
        CallSchedule.is_deleted == False,  # noqa: E712
        {
            "call_purpose": {
                "$in": [
                    CallPurpose.appointment_reminder_day_before.value,
                    CallPurpose.appointment_reminder_morning.value,
                ]
            }
        },
    ).to_list()

    for sched in pending_reminders:
        if not sched.appointment_id:
            sched.status = CallScheduleStatus.cancelled
            await sched.save()
            continue

        apt = await Appointment.get(sched.appointment_id)
        if apt is None or apt.is_deleted or apt.status not in ACTIVE_STATUSES:
            sched.status = CallScheduleStatus.cancelled
            await sched.save()
            continue

        sched_ist = sched.scheduled_at.astimezone(BUSINESS_TIMEZONE)
        sched_date = sched_ist.date()

        if sched.call_purpose == CallPurpose.appointment_reminder_day_before:
            day_before_end = _ist_dt(sched_date, settings.reminder_day_before_end)
            if now_ist > day_before_end:
                sched.status = CallScheduleStatus.missed
                await sched.save()
        elif sched.call_purpose == CallPurpose.appointment_reminder_morning:
            morning_end = _ist_dt(sched_date, settings.reminder_morning_end)
            cutoff_utc = (sched.appointment_datetime or apt.appointment_datetime) - timedelta(
                minutes=settings.reminder_morning_cutoff_minutes
            )
            if now_ist > morning_end or now_utc > cutoff_utc:
                sched.status = CallScheduleStatus.missed
                await sched.save()

    return created_count


@celery_app.task(name="app.workers.tasks.reminder_planner_task.plan_reminders")
def plan_reminders() -> None:
    async def _run() -> None:
        await connect_db()
        try:
            planned = await plan_reminders_once()
            if planned:
                logger.info("reminder_planner_planned_schedules", count=planned)
        finally:
            await close_db()

    asyncio.run(_run())
