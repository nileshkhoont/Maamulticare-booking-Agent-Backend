"""Which Sarvam agent ("app", and its committed version) handles which kind of call.

- admin-scheduled and callback calls -> the main agent (which also answers inbound calls)
- web enquiry calls                   -> the web-enquiry agent (never falls back to the main one)
- day-before / morning reminders      -> their own reminder agents
"""

from dataclasses import dataclass

from app.core.config import settings
from app.core.constants import CallPurpose, CallType


@dataclass(frozen=True)
class SarvamApp:
    app_id: str
    version: int


def _app(app_id: str | None, version: int | None) -> SarvamApp | None:
    app_id = (app_id or "").strip()
    if not app_id or version is None:
        return None
    return SarvamApp(app_id=app_id, version=version)


def main_app() -> SarvamApp | None:
    return _app(settings.sarvam_main_app_id, settings.sarvam_main_app_version)


def app_for_purpose(purpose: CallPurpose | str) -> SarvamApp | None:
    """The agent an outbound call of this purpose is placed with, or None when it isn't
    configured (that call is then skipped, never placed with a different agent)."""
    value = purpose.value if isinstance(purpose, CallPurpose) else str(purpose)
    if value == CallPurpose.web_enquiry.value:
        return _app(settings.sarvam_web_enquiry_app_id, settings.sarvam_web_enquiry_app_version)
    if value == CallPurpose.appointment_reminder_day_before.value:
        return _app(settings.sarvam_day_before_app_id, settings.sarvam_day_before_app_version)
    if value == CallPurpose.appointment_reminder_morning.value:
        return _app(settings.sarvam_morning_app_id, settings.sarvam_morning_app_version)
    return main_app()


def app_id_for_call(call_type: CallType, schedule_purpose: CallPurpose | None) -> str | None:
    """The agent a stored call ran on — needed for its transcript and recording, which Sarvam
    files under the agent. Inbound calls are always the main agent."""
    value = schedule_purpose.value if schedule_purpose is not None else None
    if call_type == CallType.inbound or value is None:
        app_id = settings.sarvam_main_app_id
    elif value == CallPurpose.web_enquiry.value:
        app_id = settings.sarvam_web_enquiry_app_id
    elif value == CallPurpose.appointment_reminder_day_before.value:
        app_id = settings.sarvam_day_before_app_id
    elif value == CallPurpose.appointment_reminder_morning.value:
        app_id = settings.sarvam_morning_app_id
    else:
        app_id = settings.sarvam_main_app_id
    return (app_id or "").strip() or None
