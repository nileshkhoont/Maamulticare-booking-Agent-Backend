import re
from datetime import datetime, timedelta
from typing import Any

from beanie.operators import Set

from app.core.constants import (
    CallPurpose,
    CallScheduleStatus,
    CallStatus,
    CallType,
    Direction,
)
from app.core.exceptions import EdesyIntegrationError
from app.core.logging import get_logger
from app.integrations.edesy.client import edesy_client
from app.integrations.edesy.webhook_events import CallEndedEvent, OutcomeInfo
from app.models.appointment import Appointment
from app.models.call import Call
from app.repositories.call_repository import call_repository
from app.repositories.call_schedule_repository import call_schedule_repository
from app.repositories.person_repository import person_repository
from app.services.call_outcome_rules import (
    is_patient_speaker,
    map_outcome,
    norm,
    not_reached_status,
    schedule_result,
)
from app.utils.validators import clean_city_name

# Slack around the call's own start/end (from Edesy's reported duration) to absorb clock skew
# between Edesy and this server, and the second or two between the tool call and the webhook.
_LINK_WINDOW_SLACK = timedelta(minutes=2)

logger = get_logger(__name__)


_CITY_IN_SUMMARY_RE = re.compile(
    r"(?im)(?:^|[\n,|;])\s*(?:city|location|current_location)\s*:\s*([^\n,|;]+)"
)
_CITY_EXTRACTION_KEYS = ("city", "location", "current_location")


def extract_city_from_mapping(mapping: dict[str, Any] | None) -> str | None:
    """Return the first cleaned city name across Edesy's supported location field keys."""
    if not isinstance(mapping, dict):
        return None
    for key in _CITY_EXTRACTION_KEYS:
        raw = mapping.get(key)
        if isinstance(raw, str):
            cleaned = clean_city_name(raw)
            if cleaned:
                return cleaned
    return None


def extract_city_from_edesy_detail(detail: Any) -> str | None:
    """Extract city from an Edesy GET call detail response (checking `extraction` first)."""
    if detail is None:
        return None
    for mapping in (
        getattr(detail, "extraction", None),
        getattr(detail, "extractedData", None),
        getattr(detail, "data", None),
    ):
        city = extract_city_from_mapping(mapping)
        if city:
            return city
    return None


def _extract_structured_city_from_event(event: CallEndedEvent) -> str | None:
    """Extract city from structured Edesy extraction/data fields on `call.ended`."""
    nested_extraction = event.data.get("extraction") if isinstance(event.data, dict) else None
    for mapping in (
        event.extraction,
        event.extractedData,
        event.collectedData,
        event.data,
        nested_extraction,
    ):
        city = extract_city_from_mapping(mapping)
        if city:
            return city
    return None


def _extract_city_from_summary(call_summary: str | None) -> str | None:
    if call_summary:
        match = _CITY_IN_SUMMARY_RE.search(call_summary)
        if match:
            raw = match.group(1).strip().strip("\"'")
            cleaned = clean_city_name(raw)
            if cleaned:
                return cleaned
    return None


def _extract_city_from_event(event: CallEndedEvent, call_summary: str | None) -> str | None:
    """Best-effort extraction of caller city/location on call.ended (covers non-booking calls
    where no booking/callback tool ran): checks Edesy's `extraction` / `data` mappings first,
    then a structured `city: <value>` / `location: <value>` token inside `call_summary`.
    """
    return _extract_structured_city_from_event(event) or _extract_city_from_summary(call_summary)


def _patient_silent(event: CallEndedEvent) -> bool:
    """The person never said a word: no transcript line from them, and Edesy counted no turn."""
    spoke = any(turn.text.strip() and is_patient_speaker(turn.speaker) for turn in event.transcript)
    return not spoke and not (event.call.turnCount or 0) > 0


# Call status keywords — unconfirmed beyond "completed" (status), "USER_REQUEST" (endReason, a
# successful end) and "NOT_CONNECTED" (endReason of a call that never connected, seen once) —
# matched case-insensitively against both outcome.status and outcome.endReason. Anything
# that doesn't match falls back to CallStatus.failed with a logged warning rather than being
# silently assumed to be either success or a specific failure type.
_FAILURE_KEYWORDS: dict[str, CallStatus] = {
    "no_answer": CallStatus.no_answer,
    "no-answer": CallStatus.no_answer,
    "noanswer": CallStatus.no_answer,
    "voicemail": CallStatus.no_answer,
    # A "busy" status/end reason is the phone line being busy — not the person asking to be called
    # later, which is CallStatus.busy (disposition CALLBACK_SCHEDULED, handled first below).
    "busy": CallStatus.line_busy,
    "failed": CallStatus.failed,
    "error": CallStatus.failed,
    "rejected": CallStatus.failed,
    "declined": CallStatus.failed,
    "not_connected": CallStatus.failed,
}


def _map_call_status(outcome: OutcomeInfo | None, is_outbound: bool = False) -> CallStatus:
    if outcome is None:
        return CallStatus.answered
    # The person picked up an outbound call but couldn't talk ("I'm busy", "call me in 5 minutes",
    # in any language) — the agent then ends the call with disposition CALLBACK_SCHEDULED (confirmed
    # real value). That's a "busy" call, not an answered one. Inbound callback requests are not:
    # there the person themselves called in.
    if is_outbound and (outcome.disposition or "").strip().lower() == "callback_scheduled":
        return CallStatus.busy
    if (outcome.status or "").strip().lower() == "completed":
        return CallStatus.answered
    for candidate in (outcome.status, outcome.endReason):
        if not candidate:
            continue
        key = candidate.strip().lower().replace(" ", "_")
        if key in _FAILURE_KEYWORDS:
            return _FAILURE_KEYWORDS[key]
    logger.warning("edesy_unmapped_call_status", status=outcome.status, end_reason=outcome.endReason)
    return CallStatus.failed


class CallService:
    """Call lifecycle + outcome recording, driven by Vani's single call.ended webhook (see
    integrations/edesy/webhook_events.py for why call.started/call.failed are no longer assumed
    to exist as separate events). Creates the `calls` document AND finalizes it in one shot, since
    this is the only event we get for a call's entire lifecycle.

    Exception: when the person stays silent or hangs up, the webhook has no Outcome (Edesy sets it
    afterwards). The call is then saved as No Answer (silent) / Answered (spoke) with no Outcome,
    and the scheduled call is left in_progress for workers/tasks/call_status_check_task.py, which
    reads Edesy's Outcome and decides; recording_backfill_task.py fills any Outcome still missing.
    """

    async def handle_call_ended(self, event: CallEndedEvent) -> Call:
        call_sid = event.call.callSid
        call = await call_repository.get_by_edesy_call_id(call_sid)

        # Correlate back to the call_schedules row that dispatched this (outbound), if any —
        # edesy_call_id is set there at dispatch time, independently of this webhook ever arriving.
        schedule = await call_schedule_repository.get_by_edesy_call_id(call_sid)

        is_outbound = schedule is not None or (event.call.direction or "").lower() == "outbound"
        disposition = event.outcome.disposition if event.outcome else None
        connected = event.outcome is not None and norm(event.outcome.status) == "COMPLETED"
        patient_silent = _patient_silent(event)
        # A connected outbound call whose webhook has no Outcome (the person stayed silent or hung
        # up — Edesy only fills the Outcome in afterwards): the scheduled call is left in_progress
        # for workers/tasks/call_status_check_task.py, which reads Edesy's Outcome and decides.
        outcome_pending = is_outbound and connected and not norm(disposition)
        not_reached = (
            not_reached_status(disposition, patient_silent)
            if is_outbound and connected and not outcome_pending
            else None
        )
        if outcome_pending and patient_silent:
            # Shown as No Answer right away; the Outcome label follows from Edesy's API.
            call_status = CallStatus.no_answer
        else:
            call_status = not_reached or _map_call_status(event.outcome, is_outbound)
        end_time = event.timestamp
        duration = event.call.duration
        start_time = end_time - timedelta(seconds=duration) if end_time and duration is not None else None

        transcript_text = "\n".join(f"{t.speaker}: {t.text}" for t in event.transcript) or None
        # Prefer the real, human-readable summary the agent gave end_call (see
        # CallEndedEvent.resolved_call_summary()'s docstring) — only fall back to the synthesized
        # "DISPOSITION (end reason)" placeholder for calls that genuinely never got one (e.g. a
        # no-answer/voicemail call never reaches end_call with a summary at all).
        real_call_summary = event.resolved_call_summary()
        logger.info(
            "edesy_call_summary_resolved" if real_call_summary else "edesy_call_summary_missing",
            call_sid=call_sid,
        )
        transcript_summary = real_call_summary
        if (
            transcript_summary is None
            and event.outcome
            and (event.outcome.disposition or event.outcome.endReason)
        ):
            transcript_summary = (
                f"{event.outcome.disposition or 'Unknown outcome'} ({event.outcome.endReason or 'n/a'})"
            )
        outcome = map_outcome(disposition)
        recording_url = await self._fetch_recording_url(call_sid)
        structured_city = _extract_structured_city_from_event(event)
        extraction_synced = bool(structured_city)
        if structured_city is None and call_status == CallStatus.answered and event.call.id:
            detail_city = await self._fetch_city_from_edesy(event.call.id, call_sid)
            if detail_city:
                structured_city = detail_city
                extraction_synced = True
        extracted_city = structured_city or _extract_city_from_summary(real_call_summary)
        resolved_person = None

        if call is None:
            if schedule:
                person_id = schedule.person_id
                appointment_id = schedule.appointment_id
                if schedule.call_purpose in (
                    CallPurpose.appointment_reminder_day_before,
                    CallPurpose.appointment_reminder_morning,
                ):
                    call_type = CallType.outbound_reminder
                elif schedule.call_purpose == CallPurpose.web_enquiry:
                    call_type = CallType.outbound_web_enquiry
                else:
                    call_type = CallType.outbound_admin_scheduled
                direction = Direction.outbound
            else:
                # Inbound — no pre-existing call_schedules row. Identify (or create a placeholder)
                # person by caller phone number.
                phone = event.call.from_number
                if phone:
                    resolved_person = await person_repository.get_or_create_by_phone(phone)
                    person_id = str(resolved_person.id)
                else:
                    logger.error("edesy_webhook_no_person_identifiable", call_sid=call_sid)
                    person_id = "unknown"
                appointment_id = None
                call_type = CallType.inbound
                direction = Direction.inbound

            call = Call(
                call_schedule_id=str(schedule.id) if schedule else None,
                person_id=person_id,
                appointment_id=appointment_id,
                call_type=call_type,
                direction=direction,
                call_status=call_status,
                start_time=start_time,
                end_time=end_time,
                duration_seconds=duration,
                transcript=transcript_text,
                transcript_summary=transcript_summary,
                recording_url=recording_url,
                edesy_call_id=call_sid,
                edesy_conversation_id=event.call.id,
                outcome=outcome,
                city_extraction_synced=extraction_synced,
            )
            await call.insert()
            logger.info(
                "call_recorded",
                call_id=str(call.id),
                edesy_call_id=call_sid,
                call_type=call_type,
                call_status=call_status,
            )
        else:
            call.call_status = call_status
            call.end_time = end_time
            call.duration_seconds = duration
            if start_time:
                call.start_time = start_time
            call.transcript = transcript_text
            call.transcript_summary = transcript_summary
            if event.call.id:
                call.edesy_conversation_id = event.call.id
            # Never wipe an Outcome already filled in from Edesy's API with a webhook that has none.
            if outcome is not None:
                call.outcome = outcome
            if recording_url:
                call.recording_url = recording_url
            if extraction_synced:
                call.city_extraction_synced = True
            await call.save()
            logger.info("call_updated", call_id=str(call.id), edesy_call_id=call_sid, call_status=call_status)

        if extracted_city and call.person_id != "unknown":
            target_person = resolved_person or await person_repository.get_by_id(call.person_id)
            if target_person is not None:
                await person_repository.apply_city_if_given(target_person, city=extracted_city)

        if schedule:
            if outcome_pending:
                # Decided by the 1-minute status check once Edesy's Outcome is in (see above).
                logger.info(
                    "call_schedule_outcome_pending",
                    schedule_id=str(schedule.id),
                    attempt=schedule.attempt_number,
                    patient_silent=patient_silent,
                )
            # "busy" means the person DID pick up (and asked for a callback, which is logged as its
            # own person_requested_callback schedule) — the scheduled call itself was completed.
            elif call_status in (CallStatus.answered, CallStatus.busy):
                schedule.status = CallScheduleStatus.completed
                await schedule.save()
            elif not_reached is not None and schedule_result(schedule.call_purpose, True) == "completed":
                # Reminder calls: Edesy connected the call, so — exactly as before — the reminder
                # counts as completed; the reminder planner decides on its own follow-up attempt.
                schedule.status = CallScheduleStatus.completed
                await schedule.save()
            else:
                # Nobody reached: retried after a short gap while attempts are left
                # (admin-scheduled, callback and web-enquiry calls only). After the last attempt
                # it becomes no_response if the call connected but nobody was reached, otherwise
                # missed — both get the Re-schedule button. See retry_or_finalize.
                final_status = (
                    CallScheduleStatus.no_response if not_reached is not None else CallScheduleStatus.missed
                )
                new_status = await call_schedule_repository.retry_or_finalize(schedule, final_status)
                logger.info(
                    "call_schedule_not_connected",
                    schedule_id=str(schedule.id),
                    attempt=schedule.attempt_number,
                    call_status=call_status,
                    disposition=event.outcome.disposition if event.outcome else None,
                    new_status=new_status,
                )

        await self._link_appointment_created_during_call(call, start_time, end_time)

        return call

    async def _fetch_recording_url(self, call_sid: str) -> str | None:
        """call.ended's own webhook payload never includes a recording — confirmed against every
        real payload captured so far. The only place one has actually been observed is
        GET /api/v1/calls (list), matched here by callSid client-side since the endpoint's own
        callSid filter appears to be silently ignored. Best-effort: any failure here (Edesy
        outage, rate limit, unexpected shape) must not break webhook processing, so it's caught
        and logged rather than raised — the call/transcript/outcome still get saved either way.
        """
        try:
            calls = await edesy_client.list_calls()
        except EdesyIntegrationError:
            logger.warning("edesy_recording_lookup_failed", call_sid=call_sid)
            return None

        match = next((c for c in calls if c.callSid == call_sid), None)
        if match is None:
            logger.info("edesy_recording_not_found_in_list", call_sid=call_sid)
            return None
        return match.recordingUrl

    async def _fetch_city_from_edesy(self, conversation_id: str, call_sid: str) -> str | None:
        """Best-effort fallback when Edesy's `call.ended` webhook omitted `extraction` (e.g.
        extraction is only returned by GET /api/v1/calls/{conversationId}). Never breaks webhook
        processing if Edesy is unreachable or returns 404.
        """
        try:
            detail = await edesy_client.get_call(conversation_id)
        except EdesyIntegrationError:
            logger.warning("edesy_city_lookup_failed", call_sid=call_sid, conversation_id=conversation_id)
            return None
        city = extract_city_from_edesy_detail(detail)
        if city:
            logger.info("edesy_city_fetched_from_detail", call_sid=call_sid, conversation_id=conversation_id)
        return city

    async def _link_appointment_created_during_call(
        self, call: Call, start_time: datetime | None, end_time: datetime | None
    ) -> None:
        """book_appointment/reschedule_appointment (agent_tools.py) run *during* the live call,
        before this Call document exists — there is no real calls._id an agent could ever supply
        at that point (observed: "none", made-up placeholders, or Edesy's own call id instead of
        ours). Appointment.created_by_call_id is deliberately left unset there and backfilled
        here instead, in two steps:

        1. Exact match on pending_edesy_call_id (Edesy's own callSid, captured at booking time
           from the call-context variable {{call.sid}} — not LLM-supplied, so it's unique per
           call even when the same person has two calls running at once). Tried first because
           it's unambiguous.
        2. Falls back to a person + created-within-this-call's-time-window heuristic, only for
           appointments booked before a dashboard config carries edesy_call_id, or a prompt that
           doesn't send it. That heuristic is safe across *different* people's concurrent calls
           (it's scoped by person_id) but could misattribute if the same person genuinely has two
           overlapping calls — step 1 is what actually closes that gap.
        """
        appointment = None
        if call.edesy_call_id:
            appointment = await Appointment.find_one(
                Appointment.pending_edesy_call_id == call.edesy_call_id,
                Appointment.created_by_call_id == None,  # noqa: E711
                Appointment.is_deleted == False,  # noqa: E712
            )

        if appointment is None and start_time and end_time:
            appointment = (
                await Appointment.find(
                    Appointment.person_id == call.person_id,
                    Appointment.created_by_call_id == None,  # noqa: E711
                    Appointment.created_at >= start_time - _LINK_WINDOW_SLACK,
                    Appointment.created_at <= end_time + _LINK_WINDOW_SLACK,
                    Appointment.is_deleted == False,  # noqa: E712
                )
                .sort(-Appointment.created_at)
                .first_or_none()
            )

        if appointment:
            # $set-only update (not .save()) — this backfill runs moments after booking, the
            # exact window a concurrent push-task sweep (Google Calendar or WhatsApp) may be
            # mid-write on this same row; .save() would silently clobber those fields back to
            # this process's stale snapshot. See whatsapp_notification_service.py's module
            # docstring for the race this avoids.
            await appointment.update(Set({Appointment.created_by_call_id: str(call.id)}))
            logger.info(
                "appointment_linked_to_call", appointment_id=str(appointment.id), call_id=str(call.id)
            )


call_service = CallService()
