"""Per-call template variables sent alongside `context` on outbound `place_call` requests, for
Vani's dashboard-level prompt substitution (Agent editor -> Agent Instructions -> Variables). The
`variables` field name is confirmed correct against Edesy's own API docs
(edesy.in/docs/voice-agent/api/trigger-call).

CONFIRMED LIVE 2026-10-16 (real call, schedule 6ad2089bcf8e52bc755d6926): the AGENT PROMPT TEXT
must reference these with SINGLE curly braces (e.g. "{person_name}"), not double
("{{person_name}}") — Edesy's docs example uses single braces, and a real call sent
variables={"person_name": "Harsh", "previous_appointment_status": "upcoming", ...} correctly, but
the agent greeted with a nameless, Step-1-style generic opener instead of using the name or
routing into the "has an upcoming appointment" branch — i.e. the substitution silently failed
because the prompt's placeholders were double-braced. This Python dict's own key names are
unaffected (they're plain dict keys, read by Edesy regardless of brace style) — only the Agent
Instructions prompt TEXT in Edesy's dashboard needed the brace fix.

The upcoming/expired decision is computed here, in UTC-aware Python, rather than left to the LLM —
language models have no reliable notion of "today's date" mid-conversation, so doing date math in
the prompt would be guesswork. This mirrors render_admin_instructions_context's approach of
pre-rendering call-specific text server-side instead of asking the agent to derive it.

Since 2026-12-10 the main agent also gets the same identify_person-equivalent fields the web-enquiry
agent already had (has_active_appointment, appointment_id, upcoming_appointments with real
appointment_ids, ...). The agent prompt's Step 0 uses them on outbound calls instead of calling
identify_person at the start, so the caller is greeted by name with no tool wait; inbound calls
(no variables) still call identify_person. They're computed right before the call is placed, so
they're seconds old when the call is answered — and reschedule/cancel tools re-check the real
appointment on the backend anyway.
"""

import json
import re

from app.models.appointment import Appointment
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.utils.datetime_utils import format_ist_human


def build_call_variables(
    person: Person,
    upcoming_appointments: list[Appointment],
    last_expired_appointment: Appointment | None = None,
) -> dict[str, str]:
    """upcoming_appointments: every active appointment still in the future (see
    appointment_repository.list_upcoming_for_person) — pass [] if there are none.
    last_expired_appointment: only consulted when upcoming_appointments is empty; the caller's
    most recent past appointment, if any (e.g. from appointment_repository.get_active_for_person,
    which — precisely because nothing upcoming exists — can only return a past one here).
    """
    if upcoming_appointments:
        previous_status = "upcoming"
        # "Most recently booked" = latest created_at, NOT the furthest-away appointment_datetime
        # — a caller who books Sept 26 and then, in a later call, books Sept 24 as well, should
        # hear about the Sept 24 one in Step 0, since that's the one they actually booked last.
        most_recently_booked = max(upcoming_appointments, key=lambda a: a.created_at)
        previous_datetime_ist = format_ist_human(most_recently_booked.appointment_datetime)
    elif last_expired_appointment is not None:
        previous_status = "expired"
        previous_datetime_ist = format_ist_human(last_expired_appointment.appointment_datetime)
    else:
        previous_status = "none"
        previous_datetime_ist = ""

    variables = {
        "person_name": person.full_name or "",
        "person_city": (person.address.city if person.address and person.address.city else ""),
        "phone_number": person.phone_number,
        "previous_appointment_status": previous_status,
        "previous_appointment_datetime_ist": previous_datetime_ist,
    }
    variables.update(_identify_person_variables(upcoming_appointments, last_expired_appointment))
    return variables


def _identify_person_variables(
    upcoming_appointments: list[Appointment],
    last_expired_appointment: Appointment | None,
) -> dict[str, str]:
    """The same fields the identify_person tool returns, as plain strings, so the agent can skip
    that tool call at the start of an outbound call (both the main and the web-enquiry agent).
    """
    most_recently_booked = (
        max(upcoming_appointments, key=lambda a: a.created_at) if upcoming_appointments else None
    )
    sorted_upcoming = sorted(upcoming_appointments, key=lambda a: a.appointment_datetime)
    return {
        "has_active_appointment": "true" if upcoming_appointments else "false",
        "appointment_id": str(most_recently_booked.id) if most_recently_booked else "",
        "appointment_datetime": (
            most_recently_booked.appointment_datetime.isoformat() if most_recently_booked else ""
        ),
        "appointment_datetime_ist": (
            format_ist_human(most_recently_booked.appointment_datetime) if most_recently_booked else ""
        ),
        "last_past_appointment_datetime_ist": (
            format_ist_human(last_expired_appointment.appointment_datetime)
            if not upcoming_appointments and last_expired_appointment is not None
            else ""
        ),
        "upcoming_appointments_count": str(len(sorted_upcoming)),
        "upcoming_appointments": json.dumps(
            [
                {
                    "appointment_id": str(a.id),
                    "appointment_datetime": a.appointment_datetime.isoformat(),
                    "appointment_datetime_ist": format_ist_human(a.appointment_datetime),
                }
                for a in sorted_upcoming
            ]
        ),
    }


_WEB_FORM_LABELS = {
    "contact": "appointment request",
    "international_enquiry": "international enquiry",
    "teleconsult_booking": "teleconsultation request",
    "report_upload": "report sharing request",
}

_CENTRE_LABELS = {
    "ahmedabad": "Ahmedabad — Maa MultiCare Hospital",
    "surat": "Surat — Maa Wellness Center",
    "online": "Online consultation",
    "no-preference": "",
}

_RED_FLAG_LABELS = {
    "weakness": "New or worsening weakness in an arm or leg",
    "bladder-bowel": "Loss of bladder or bowel control",
    "saddle": "Numbness in the groin or saddle area",
    "fever": "Fever with back or neck pain",
    "trauma": "A recent major fall, accident or injury",
}


def _clean_text(value: str | None, max_len: int = 300) -> str:
    """Normalizes free-text form fields into a single clean line, or "" when null/blank."""
    if not value:
        return ""
    cleaned = re.sub(r"\s+", " ", value).replace('"', "").strip()
    return cleaned[:max_len].strip()


def _clean_topic(value: str | None) -> str:
    """One line, no quotes or trailing punctuation — dropped into the middle of a spoken sentence."""
    return _clean_text(value, max_len=120).strip(" .,;:!?").strip()


def _empty_web_enquiry_variables() -> dict[str, str]:
    return {
        "web_enquiry_reference": "",
        "web_enquiry_form_type": "",
        "web_enquiry_form": "",
        "web_enquiry_intro": web_enquiry_intro(""),
        "web_enquiry_email": "",
        "web_enquiry_location": "",
        "web_enquiry_country": "",
        "web_enquiry_centre": "",
        "web_enquiry_patient_type": "",
        "web_enquiry_consult_type": "",
        "web_enquiry_topic": "",
        "web_enquiry_message": "",
        "web_enquiry_age": "",
        "web_enquiry_duration": "",
        "web_enquiry_pain_location": "",
        "web_enquiry_neuro": "",
        "web_enquiry_function_limit": "",
        "web_enquiry_previous_treatment": "",
        "web_enquiry_previous_surgery": "",
        "web_enquiry_previous_surgery_details": "",
        "web_enquiry_medical_conditions": "",
        "web_enquiry_reports_available": "",
        "web_enquiry_red_flags": "",
        "web_enquiry_preferred_date1": "",
        "web_enquiry_preferred_date2": "",
        "web_enquiry_time_window": "",
        "web_enquiry_contact_time": "",
        "web_enquiry_timezone": "",
        "web_enquiry_report_reference": "",
        "web_enquiry_notes": "",
        "web_enquiry_files_expected": "0",
        "web_enquiry_files_uploaded_count": "0",
        "web_enquiry_reports_submitted": "false",
    }


def build_web_enquiry_variables(enquiry: WebEnquiry | None) -> dict[str, str]:
    """Variables for the dedicated web-enquiry agent (call_purpose web_enquiry).

    Every key is always present (empty "" / "0" / "false" when null in MongoDB) so Edesy never
    falls back to a dashboard default or leaves an unrendered {token} in the prompt.
    """
    variables = _empty_web_enquiry_variables()
    if enquiry is None:
        return variables

    raw_topic = ""
    if enquiry.form_type.value == "contact":
        if enquiry.topic and enquiry.topic.strip().lower() != "general enquiry":
            raw_topic = enquiry.topic
    elif enquiry.form_type.value in ("international_enquiry", "teleconsult_booking"):
        raw_topic = enquiry.problem or ""
    topic = _clean_topic(raw_topic)

    uploaded_count = len(enquiry.files or [])
    variables.update(
        {
            "web_enquiry_reference": _clean_text(enquiry.reference, 40),
            "web_enquiry_form_type": enquiry.form_type.value,
            "web_enquiry_form": _WEB_FORM_LABELS.get(enquiry.form_type.value, ""),
            "web_enquiry_intro": web_enquiry_intro(topic),
            "web_enquiry_email": _clean_text(enquiry.email, 254),
            "web_enquiry_location": _clean_text(enquiry.location, 120),
            "web_enquiry_country": _clean_text(enquiry.country, 80),
            "web_enquiry_centre": _CENTRE_LABELS.get(enquiry.centre, "") if enquiry.centre else "",
            "web_enquiry_patient_type": enquiry.patient_type or "",
            "web_enquiry_consult_type": enquiry.consult_type or "",
            "web_enquiry_topic": topic,
            "web_enquiry_message": _clean_text(enquiry.message, 300),
            "web_enquiry_age": str(enquiry.age) if enquiry.age is not None else "",
            "web_enquiry_duration": _clean_text(enquiry.duration, 120),
            "web_enquiry_pain_location": _clean_text(enquiry.pain_location, 200),
            "web_enquiry_neuro": enquiry.neuro or "",
            "web_enquiry_function_limit": _clean_text(enquiry.function_limit, 300),
            "web_enquiry_previous_treatment": _clean_text(enquiry.previous_treatment, 300),
            "web_enquiry_previous_surgery": enquiry.previous_surgery or "",
            "web_enquiry_previous_surgery_details": _clean_text(enquiry.previous_surgery_details, 300),
            "web_enquiry_medical_conditions": _clean_text(enquiry.medical_conditions, 300),
            "web_enquiry_reports_available": enquiry.reports_available or "",
            "web_enquiry_red_flags": (
                ", ".join(_RED_FLAG_LABELS.get(f, f) for f in enquiry.red_flags) if enquiry.red_flags else ""
            ),
            "web_enquiry_preferred_date1": enquiry.preferred_date1 or "",
            "web_enquiry_preferred_date2": enquiry.preferred_date2 or "",
            "web_enquiry_time_window": enquiry.time_window or "",
            "web_enquiry_contact_time": _clean_text(enquiry.contact_time, 120),
            "web_enquiry_timezone": _clean_text(enquiry.timezone, 80),
            "web_enquiry_report_reference": _clean_text(enquiry.report_reference, 60),
            "web_enquiry_notes": _clean_text(enquiry.notes, 300),
            "web_enquiry_files_expected": str(enquiry.files_expected),
            "web_enquiry_files_uploaded_count": str(uploaded_count),
            "web_enquiry_reports_submitted": "true" if uploaded_count > 0 else "false",
        }
    )
    return variables


def build_web_enquiry_call_variables(
    person: Person,
    upcoming_appointments: list[Appointment],
    last_expired_appointment: Appointment | None = None,
    enquiry: WebEnquiry | None = None,
) -> dict[str, str]:
    """Full variable payload for the dedicated web-enquiry agent (no identify_person call needed).

    Base call variables (which include the identify_person-equivalent appointment fields) plus all
    web_enquiry_* form fields. Uses enquiry.full_name as person_name when available.
    """
    variables = build_call_variables(person, upcoming_appointments, last_expired_appointment)
    if enquiry is not None and enquiry.full_name:
        variables["person_name"] = _clean_text(enquiry.full_name, 100)

    variables.update(build_web_enquiry_variables(enquiry))
    return variables


def web_enquiry_intro(topic: str) -> str:
    """The ready-made Gujarati sentence the agent's Step 0 Turn 1 speaks via {web_enquiry_intro}
    (Turn 1 is always in Gujarati). Only website calls send it."""
    if topic:
        return f"Tame amaari website par {topic} mate request mokli hati."
    return "Tame amaari website par request mokli hati."


__all__ = [
    "build_call_variables",
    "build_web_enquiry_call_variables",
    "build_web_enquiry_variables",
    "web_enquiry_intro",
]
