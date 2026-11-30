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
    }
