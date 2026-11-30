from datetime import datetime

from app.models.person import Person
from app.utils.datetime_utils import (
    BUSINESS_TIMEZONE,
    ensure_utc,
    format_ist_human,
    format_ist_time,
)


def build_reminder_variables(
    person: Person,
    reminder_type: str,  # "day_before" | "morning"
    appointment_datetime: datetime,
    appointment_id: str,
    appointment_datetime_utc: datetime,
) -> dict[str, str]:
    ist = ensure_utc(appointment_datetime).astimezone(BUSINESS_TIMEZONE)
    appointment_date_ist = ist.strftime("%d %B %Y").lstrip("0")
    return {
        "person_name": person.full_name or "",
        "phone_number": person.phone_number or "",
        "reminder_type": reminder_type,
        "appointment_datetime_ist": format_ist_human(appointment_datetime),
        "appointment_date_ist": appointment_date_ist,
        "appointment_time_ist": format_ist_time(appointment_datetime),
        # Exact values the reminder agent passes to reschedule_appointment / cancel_appointment as
        # appointment_id and expected_appointment_datetime, so it never has to look the appointment
        # up via identify_person. appointment_datetime uses the same ISO format identify_person's
        # upcoming_appointments returns, and comes from the appointment itself (the source of truth
        # the backend's id/datetime match check compares against), not the schedule's copy.
        "appointment_id": appointment_id,
        "appointment_datetime": ensure_utc(appointment_datetime_utc).isoformat(),
    }
