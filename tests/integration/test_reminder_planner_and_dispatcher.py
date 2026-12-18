from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.core.constants import (
    AppointmentStatus,
    CallPurpose,
    CallScheduleStatus,
    RequestedBy,
)
from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.utils.datetime_utils import BUSINESS_TIMEZONE
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once
from app.workers.tasks.reminder_dispatch_task import dispatch_reminder_calls_once
from app.workers.tasks.reminder_planner_task import plan_reminders_once


def _ist_dt(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, 0, tzinfo=BUSINESS_TIMEZONE)


@pytest.fixture(autouse=True)
def enable_reminders(monkeypatch):
    monkeypatch.setattr(settings, "reminders_enabled", True)
    monkeypatch.setattr(settings, "reminder_batch_size", 3)
    monkeypatch.setattr(settings, "reminder_max_concurrent_calls", 3)
    monkeypatch.setattr(settings, "reminder_batch_gap_minutes", 5)
    monkeypatch.setattr(settings, "reminder_day_before_start", "20:00")
    monkeypatch.setattr(settings, "reminder_day_before_end", "21:00")
    monkeypatch.setattr(settings, "reminder_morning_start", "09:00")
    monkeypatch.setattr(settings, "reminder_morning_end", "13:00")
    monkeypatch.setattr(settings, "reminder_morning_cutoff_minutes", 20)
    monkeypatch.setattr(settings, "reminder_retry_gap_minutes", 30)
    monkeypatch.setattr(settings, "reminder_max_attempts", 2)


@pytest.mark.asyncio
async def test_planner_creates_schedules_and_is_idempotent(business_config: BusinessConfig):
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()
    tomorrow_ist = today_ist + timedelta(days=1)

    person = Person(full_name="Planner Test", phone_number="+919876543201")
    await person.insert()

    # Tomorrow 11am IST appointment
    apt_tomorrow_dt = datetime(
        tomorrow_ist.year, tomorrow_ist.month, tomorrow_ist.day, 11, 0, 0, tzinfo=BUSINESS_TIMEZONE
    ).astimezone(UTC)
    apt_tomorrow = Appointment(
        person_id=str(person.id),
        appointment_datetime=apt_tomorrow_dt,
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
        created_at=now_utc - timedelta(hours=5),
    )
    await apt_tomorrow.insert()

    # Freeze time inside day-before planning window (e.g. 19:30 IST)
    fake_now_ist = _ist_dt(today_ist, "19:30")
    fake_now_utc = fake_now_ist.astimezone(UTC)

    with patch("app.workers.tasks.reminder_planner_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        created = await plan_reminders_once()
        assert created == 1

        # Check schedule
        schedules = await CallSchedule.find(
            CallSchedule.appointment_id == str(apt_tomorrow.id)
        ).to_list()
        assert len(schedules) == 1
        sched = schedules[0]
        assert sched.call_purpose == CallPurpose.appointment_reminder_day_before
        assert sched.attempt_number == 1
        assert sched.status == CallScheduleStatus.pending
        assert sched.requested_by == RequestedBy.system

        # Idempotency: run again, 0 created
        created_again = await plan_reminders_once()
        assert created_again == 0
        schedules_again = await CallSchedule.find(
            CallSchedule.appointment_id == str(apt_tomorrow.id)
        ).to_list()
        assert len(schedules_again) == 1


@pytest.mark.asyncio
async def test_planner_skips_late_booking_and_cancelled():
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()
    tomorrow_ist = today_ist + timedelta(days=1)

    person = Person(full_name="Late Person", phone_number="+919876543202")
    await person.insert()

    # Booked today after 20:00 IST (late booking)
    late_created_utc = _ist_dt(today_ist, "20:15").astimezone(UTC)
    apt_late = Appointment(
        person_id=str(person.id),
        appointment_datetime=datetime(
            tomorrow_ist.year, tomorrow_ist.month, tomorrow_ist.day, 10, 0, 0, tzinfo=BUSINESS_TIMEZONE
        ).astimezone(UTC),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
        created_at=late_created_utc,
    )
    await apt_late.insert()

    # Morning appointment where patient wants_cancel from day before
    apt_today_cancel = Appointment(
        person_id=str(person.id),
        appointment_datetime=datetime(
            today_ist.year, today_ist.month, today_ist.day, 12, 0, 0, tzinfo=BUSINESS_TIMEZONE
        ).astimezone(UTC),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
        created_at=_ist_dt(today_ist - timedelta(days=1), "12:00").astimezone(UTC),
        day_before_response="wants_cancel",
    )
    await apt_today_cancel.insert()

    fake_now_ist = _ist_dt(today_ist, "20:30")
    with patch("app.workers.tasks.reminder_planner_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_ist.astimezone(UTC)
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        created = await plan_reminders_once()
        # Late booking must be skipped
        late_scheds = await CallSchedule.find(CallSchedule.appointment_id == str(apt_late.id)).to_list()
        assert len(late_scheds) == 0

    fake_morning_ist = _ist_dt(today_ist, "09:30")
    with patch("app.workers.tasks.reminder_planner_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_morning_ist.astimezone(UTC)
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        created = await plan_reminders_once()
        # wants_cancel must be skipped for morning call
        cancel_scheds = await CallSchedule.find(
            CallSchedule.appointment_id == str(apt_today_cancel.id)
        ).to_list()
        assert len(cancel_scheds) == 0


@pytest.mark.asyncio
async def test_planner_creates_retries_correctly():
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()
    tomorrow_ist = today_ist + timedelta(days=1)

    person = Person(full_name="Retry Person", phone_number="+919876543203")
    await person.insert()

    apt_dt = datetime(
        tomorrow_ist.year, tomorrow_ist.month, tomorrow_ist.day, 10, 0, 0, tzinfo=BUSINESS_TIMEZONE
    ).astimezone(UTC)
    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=apt_dt,
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
        created_at=_ist_dt(today_ist - timedelta(days=1), "12:00").astimezone(UTC),
    )
    await apt.insert()

    # Attempt 1 was dispatched at 20:05 IST and was missed
    disp_time_ist = _ist_dt(today_ist, "20:05")
    disp_time_utc = disp_time_ist.astimezone(UTC)
    sched_1 = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        appointment_datetime=apt_dt,
        scheduled_at=_ist_dt(today_ist, "20:00").astimezone(UTC),
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.missed,
        attempt_number=1,
        dispatched_at=disp_time_utc,
    )
    await sched_1.insert()

    # Now is 20:10 IST (inside day_before window 20:00-21:00)
    fake_now_ist = _ist_dt(today_ist, "20:10")
    with patch("app.workers.tasks.reminder_planner_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_ist.astimezone(UTC)
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        created = await plan_reminders_once()
        assert created == 1

        sched_2 = await CallSchedule.find_one(
            CallSchedule.appointment_id == str(apt.id),
            CallSchedule.attempt_number == 2,
        )
        assert sched_2 is not None
        # Scheduled at 20:05 + 30 min = 20:35 IST
        expected_sched_utc = (disp_time_ist + timedelta(minutes=30)).astimezone(UTC)
        assert sched_2.scheduled_at == expected_sched_utc
        assert sched_2.status == CallScheduleStatus.pending


@pytest.mark.asyncio
async def test_sweep_cancels_and_marks_missed():
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()

    person = Person(full_name="Sweep Person", phone_number="+919876543204")
    await person.insert()

    # 1. Appointment that became cancelled
    apt_cancelled = Appointment(
        person_id=str(person.id),
        appointment_datetime=now_utc + timedelta(days=1),
        status=AppointmentStatus.cancelled,
        booking_source="inbound_call",
    )
    await apt_cancelled.insert()

    sched_cancelled = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_cancelled.id),
        scheduled_at=now_utc,
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )
    await sched_cancelled.insert()

    # 2. Schedule whose night window ended yesterday
    sched_expired = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_cancelled.id),  # will check apt status first, but let's make apt active
        scheduled_at=_ist_dt(today_ist - timedelta(days=1), "20:00").astimezone(UTC),
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )

    apt_active_past = Appointment(
        person_id=str(person.id),
        appointment_datetime=now_utc + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt_active_past.insert()
    sched_expired.appointment_id = str(apt_active_past.id)
    await sched_expired.insert()

    await plan_reminders_once()

    s1 = await CallSchedule.get(sched_cancelled.id)
    assert s1.status == CallScheduleStatus.cancelled

    s2 = await CallSchedule.get(sched_expired.id)
    assert s2.status == CallScheduleStatus.missed


@pytest.mark.asyncio
async def test_dispatcher_batch_size_concurrency_and_ordering(fake_sarvam):
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()

    person = Person(full_name="Batch Person", phone_number="+919876543205")
    await person.insert()

    # Inside night window (20:15 IST)
    fake_now_ist = _ist_dt(today_ist, "20:15")
    fake_now_utc = fake_now_ist.astimezone(UTC)

    # Create 5 pending schedules with different appointment datetimes and attempts
    schedules = []
    for i in range(5):
        apt_dt = datetime(
            today_ist.year, today_ist.month, today_ist.day, 10 + i, 0, 0, tzinfo=BUSINESS_TIMEZONE
        ).astimezone(UTC)
        apt = Appointment(
            person_id=str(person.id),
            appointment_datetime=apt_dt,
            status=AppointmentStatus.booked,
            booking_source="inbound_call",
        )
        await apt.insert()

        sched = CallSchedule(
            person_id=str(person.id),
            appointment_id=str(apt.id),
            appointment_datetime=apt_dt,
            scheduled_at=fake_now_utc - timedelta(minutes=5),
            call_purpose=CallPurpose.appointment_reminder_day_before,
            requested_by=RequestedBy.system,
            status=CallScheduleStatus.pending,
            # Schedule 0 is attempt 2, Schedules 1-4 are attempt 1
            attempt_number=2 if i == 0 else 1,
        )
        await sched.insert()
        schedules.append((sched, apt))

    # settings.reminder_batch_size = 3, settings.reminder_max_concurrent_calls = 3
    with patch("app.workers.tasks.reminder_dispatch_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        dispatched = await dispatch_reminder_calls_once()
        # Exactly 3 dispatched (batch cap of 3)
        assert dispatched == 3
        assert len(fake_sarvam.placed) == 3

        # Verify ordering:
        # Schedule 0 had attempt_number=2, so Schedules 1, 2, 3 (attempt_number=1) MUST be dispatched first!
        # Schedule 1 had apt 11am, Schedule 2 had apt 12pm, Schedule 3 had apt 1pm
        called_schedule_ids = [p.webhook_metadata["call_schedule_id"] for p in fake_sarvam.placed]
        assert str(schedules[1][0].id) in called_schedule_ids
        assert str(schedules[2][0].id) in called_schedule_ids
        assert str(schedules[3][0].id) in called_schedule_ids
        assert str(schedules[0][0].id) not in called_schedule_ids  # attempt 2 waited for attempt 1s

        # In the same 5-minute slot, another dispatch tick dispatches 0 (batch slot full)
        dispatched_same_slot = await dispatch_reminder_calls_once()
        assert dispatched_same_slot == 0

        # Move to next 5-minute slot (20:20 IST)
        next_slot_ist = _ist_dt(today_ist, "20:20")
        mock_dt.now.return_value = next_slot_ist.astimezone(UTC)

        # Mark the 3 in-progress schedules completed so concurrency opens up
        for sched_id in called_schedule_ids:
            s = await CallSchedule.get(sched_id)
            s.status = CallScheduleStatus.completed
            await s.save()

        dispatched_next_slot = await dispatch_reminder_calls_once()
        # Releases remaining 2 schedules (Schedule 4 [attempt 1] and Schedule 0 [attempt 2])
        assert dispatched_next_slot == 2


@pytest.mark.asyncio
async def test_old_dispatcher_ignores_reminder_schedules(fake_sarvam):
    now_utc = datetime.now(UTC)

    person = Person(full_name="Normal Person", phone_number="+919876543206")
    await person.insert()

    # Normal admin scheduled call
    normal_sched = CallSchedule(
        person_id=str(person.id),
        scheduled_at=now_utc - timedelta(minutes=1),
        call_purpose=CallPurpose.admin_scheduled,
        requested_by=RequestedBy.admin,
        status=CallScheduleStatus.pending,
    )
    await normal_sched.insert()

    # Reminder schedule
    reminder_sched = CallSchedule(
        person_id=str(person.id),
        scheduled_at=now_utc - timedelta(minutes=1),
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )
    await reminder_sched.insert()

    dispatched = await dispatch_due_calls_once()
    assert dispatched == 1
    assert len(fake_sarvam.placed) == 1
    assert fake_sarvam.placed[0].webhook_metadata["call_schedule_id"] == str(normal_sched.id)
    assert fake_sarvam.placed[0].app_id == "main-app"

    # Verify reminder schedule was untouched and remains pending
    rem = await CallSchedule.get(reminder_sched.id)
    assert rem.status == CallScheduleStatus.pending


def test_reminder_app_selection(monkeypatch):
    from app.integrations.sarvam.apps import SarvamApp, app_for_purpose

    monkeypatch.setattr(settings, "sarvam_day_before_app_id", "day-app-111")
    monkeypatch.setattr(settings, "sarvam_day_before_app_version", 4)
    monkeypatch.setattr(settings, "sarvam_morning_app_id", "morning-app-222")
    monkeypatch.setattr(settings, "sarvam_morning_app_version", 5)
    monkeypatch.setattr(settings, "sarvam_main_app_id", "main-app-999")
    monkeypatch.setattr(settings, "sarvam_main_app_version", 6)

    assert app_for_purpose(CallPurpose.appointment_reminder_day_before) == SarvamApp("day-app-111", 4)
    assert app_for_purpose(CallPurpose.appointment_reminder_morning) == SarvamApp("morning-app-222", 5)
    # Every non-reminder, non-web-enquiry call uses the main agent.
    assert app_for_purpose(CallPurpose.admin_scheduled) == SarvamApp("main-app-999", 6)
    assert app_for_purpose(CallPurpose.person_requested_callback) == SarvamApp("main-app-999", 6)

    # A reminder agent that isn't configured (id or version missing) is never replaced by the main agent.
    monkeypatch.setattr(settings, "sarvam_day_before_app_id", None)
    monkeypatch.setattr(settings, "sarvam_morning_app_version", None)
    assert app_for_purpose(CallPurpose.appointment_reminder_day_before) is None
    assert app_for_purpose(CallPurpose.appointment_reminder_morning) is None


@pytest.mark.asyncio
async def test_dispatcher_skips_reminders_whose_agent_is_not_configured(fake_sarvam, monkeypatch):
    monkeypatch.setattr(settings, "sarvam_day_before_app_id", None)

    now_utc = datetime.now(UTC)
    today_ist = now_utc.astimezone(BUSINESS_TIMEZONE).date()
    fake_now_utc = _ist_dt(today_ist, "20:15").astimezone(UTC)

    person = Person(full_name="No Agent Person", phone_number="+919876543298")
    await person.insert()
    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=fake_now_utc + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt.insert()
    sched = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt.id),
        appointment_datetime=apt.appointment_datetime,
        scheduled_at=fake_now_utc - timedelta(minutes=5),
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )
    await sched.insert()

    with patch("app.workers.tasks.reminder_dispatch_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        assert await dispatch_reminder_calls_once() == 0

    assert fake_sarvam.placed == []
    assert (await CallSchedule.get(sched.id)).status == CallScheduleStatus.pending


@pytest.mark.asyncio
async def test_dispatcher_uses_dedicated_reminder_agents(fake_sarvam):
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(BUSINESS_TIMEZONE)
    today_ist = now_ist.date()

    person = Person(full_name="Agent Selection Person", phone_number="+919876543299")
    await person.insert()

    # Create a day-before schedule (within night window 20:15)
    fake_now_ist = _ist_dt(today_ist, "20:15")
    fake_now_utc = fake_now_ist.astimezone(UTC)
    apt_tomorrow = Appointment(
        person_id=str(person.id),
        appointment_datetime=fake_now_utc + timedelta(days=1),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt_tomorrow.insert()

    sched_day = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_tomorrow.id),
        appointment_datetime=apt_tomorrow.appointment_datetime,
        scheduled_at=fake_now_utc - timedelta(minutes=5),
        call_purpose=CallPurpose.appointment_reminder_day_before,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )
    await sched_day.insert()

    with patch("app.workers.tasks.reminder_dispatch_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        dispatched = await dispatch_reminder_calls_once()
        assert dispatched == 1
        assert len(fake_sarvam.placed) == 1
        placed_day = fake_sarvam.placed[0]
        # Confirms the day-before agent is used, not the main agent
        assert placed_day.app_id == "day-before-app"
        assert placed_day.app_version == 3
        # The agent receives the exact appointment_id + appointment_datetime it must pass to
        # reschedule_appointment / cancel_appointment, without needing identify_person.
        sent_vars = placed_day.agent_variables
        assert sent_vars["appointment_id"] == str(apt_tomorrow.id)
        assert sent_vars["appointment_datetime"] == apt_tomorrow.appointment_datetime.isoformat()
        assert sent_vars["call_ref"] == str(sched_day.id)
        assert placed_day.webhook_metadata == {"call_schedule_id": str(sched_day.id), "attempt_number": 1}

    # Sarvam's attempt id is saved — it is what the status check looks up.
    dispatched_day = await CallSchedule.get(sched_day.id)
    assert dispatched_day.provider == "sarvam"
    assert dispatched_day.provider_call_id == placed_day.attempt_id

    # Now test morning dispatch (within morning window 09:30)
    fake_morning_ist = _ist_dt(today_ist, "09:30")
    fake_morning_utc = fake_morning_ist.astimezone(UTC)
    apt_today = Appointment(
        person_id=str(person.id),
        appointment_datetime=fake_morning_utc + timedelta(hours=2),
        status=AppointmentStatus.booked,
        booking_source="inbound_call",
    )
    await apt_today.insert()

    sched_morning = CallSchedule(
        person_id=str(person.id),
        appointment_id=str(apt_today.id),
        appointment_datetime=apt_today.appointment_datetime,
        scheduled_at=fake_morning_utc - timedelta(minutes=5),
        call_purpose=CallPurpose.appointment_reminder_morning,
        requested_by=RequestedBy.system,
        status=CallScheduleStatus.pending,
    )
    await sched_morning.insert()

    with patch("app.workers.tasks.reminder_dispatch_task.datetime") as mock_dt:
        mock_dt.now.return_value = fake_morning_utc
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        dispatched_morning = await dispatch_reminder_calls_once()
        assert dispatched_morning == 1
        assert len(fake_sarvam.placed) == 2
        # Confirms the morning agent is used, not the main agent
        assert fake_sarvam.placed[1].app_id == "morning-app"
