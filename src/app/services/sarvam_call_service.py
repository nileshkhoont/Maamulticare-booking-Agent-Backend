"""Turns Sarvam's after-call webhooks into Call records and settles the scheduled call (plan 7.3).

Outbound (Instant Outbound): one webhook per attempt, connected or not, unsigned — the endpoint
has already checked our URL token, so the schedule and attempt number here are trusted.
Inbound (deployment): one webhook per answered inbound call, signed by Sarvam.

Per call:
- call status: from Sarvam's status (connected / no_answer / busy / failed); for a connected call,
  the agent's `disposition` output variable and whether the person said anything decide between
  answered, busy (asked for a callback) and no_answer (nobody really reached) — the same rules as
  before the switch (services/call_outcome_rules.py).
- outcome: `disposition` through the existing table (D4). Reminder calls that claim
  APPOINTMENT_CONFIRMED are checked against the appointment first (reminder disposition check).
- summary: the `call_summary` output variable.
- transcript: Sarvam's transcripts API (original language), else the webhook's own transcript.
- recording: not stored — streamed on demand by GET /calls/{id}/recording.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.constants import (
    CallPurpose,
    CallScheduleStatus,
    CallStatus,
    CallType,
    Direction,
    VoiceProvider,
)
from app.core.exceptions import SarvamIntegrationError
from app.core.logging import get_logger
from app.integrations.sarvam.client import sarvam_client
from app.integrations.sarvam.schemas import (
    InboundWebhookPayload,
    OutboundWebhookPayload,
    TranscriptTurn,
)
from app.models.appointment import Appointment
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.web_enquiry import WebEnquiry
from app.repositories.call_repository import call_repository
from app.repositories.call_schedule_repository import call_schedule_repository
from app.repositories.person_repository import person_repository
from app.services.call_outcome_rules import (
    CONNECTED,
    connectivity_call_status,
    is_patient_speaker,
    map_outcome,
    norm,
    not_reached_status,
    schedule_result,
)
from app.services.call_service import LINK_WINDOW_SLACK, call_service

logger = get_logger(__name__)

REMINDER_PURPOSES = (
    CallPurpose.appointment_reminder_day_before,
    CallPurpose.appointment_reminder_morning,
)

# Sarvam transcript roles -> the roles stored in calls.transcript (the frontend reads agent/user).
_ROLE_MAP = {"assistant": "agent", "agent": "agent", "bot": "agent", "user": "user"}


def as_utc(value: datetime | None) -> datetime | None:
    """Sarvam's times are UTC; a value without an offset is UTC too (never IST)."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def call_type_for_purpose(purpose: CallPurpose) -> CallType:
    if purpose in REMINDER_PURPOSES:
        return CallType.outbound_reminder
    if purpose == CallPurpose.web_enquiry:
        return CallType.outbound_web_enquiry
    return CallType.outbound_admin_scheduled


def output_variable(name: str, *variable_sets: dict[str, Any] | None) -> str | None:
    """The first non-empty value of an agent variable across the given sets (output variables
    first, then final agent variables — whichever carries it)."""
    for variables in variable_sets:
        value = (variables or {}).get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def parse_is_emergency(value: Any) -> bool:
    """Parses Sarvam's post-call `is_emergency` output variable (Enum "true"/"false" or bool)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"true", "yes", "1"}


async def _web_enquiry_has_red_flags(call_schedule_id: str) -> bool:
    """True when ANY non-deleted website enquiry linked to this call schedule ticked red_flags."""
    flagged = await WebEnquiry.find_one(
        WebEnquiry.call_schedule_id == call_schedule_id,
        WebEnquiry.is_deleted == False,  # noqa: E712
        {"red_flags.0": {"$exists": True}},
    )
    return flagged is not None


async def save_caller_location(person_id: str | None, *variable_sets: dict[str, Any] | None) -> None:
    """Saves the after-call `current_location` variable (main and web-enquiry agents) on the
    patient: the latest location the caller said wins; an empty / "none" value keeps the saved
    one (person_repository.apply_location_if_given). Reminder agents don't have the variable."""
    location = output_variable("current_location", *variable_sets)
    if not location or not person_id:
        return
    if await person_repository.apply_location_if_given(person_id, location):
        logger.info("person_location_saved", person_id=person_id, source="call")


def _role(raw: str | None) -> str:
    key = (raw or "").strip().lower()
    return _ROLE_MAP.get(key, key or "user")


def _webhook_transcript(turns: list[TranscriptTurn] | None) -> str | None:
    lines = []
    for turn in turns or []:
        text = (turn.indic_text or turn.en_text or "").strip()
        if text:
            lines.append(f"{_role(turn.role)}: {text}")
    return "\n".join(lines) or None


async def fetch_transcript_text(app_id: str | None, interaction_id: str | None) -> str | None:
    """The call's transcript in its original language, as "role: content" lines — or None when
    Sarvam has none (yet) or can't be reached. Best-effort: never raises."""
    if not app_id or not interaction_id:
        return None
    try:
        messages = await sarvam_client.get_transcript(app_id, interaction_id)
    except SarvamIntegrationError:
        logger.warning("sarvam_transcript_fetch_failed", interaction_id=interaction_id)
        return None
    lines = [f"{_role(m.role)}: {m.content.strip()}" for m in messages if m.content and m.content.strip()]
    return "\n".join(lines) or None


def patient_silent(transcript: str | None) -> bool:
    """The person never said a word: no transcript line from them."""
    for line in (transcript or "").splitlines():
        speaker, _, text = line.partition(":")
        if text.strip() and is_patient_speaker(speaker):
            return False
    return True


async def reminder_confirmation_saved(
    schedule: CallSchedule, start_time: datetime | None, end_time: datetime | None
) -> bool:
    """Plan D4: Sarvam fills `disposition` from the conversation alone and can't see tool
    results, so a reminder call may claim APPOINTMENT_CONFIRMED although record_confirmation never
    saved it. True only if the appointment's own reply is "confirmed" and was saved during this
    call (with the usual clock slack)."""
    if not schedule.appointment_id:
        return False
    apt = await Appointment.get(schedule.appointment_id)
    if apt is None:
        return False
    if schedule.call_purpose == CallPurpose.appointment_reminder_day_before:
        response, responded_at = apt.day_before_response, apt.day_before_responded_at
    else:
        response, responded_at = apt.morning_response, apt.morning_responded_at
    if response != "confirmed" or responded_at is None:
        return False
    responded_at = as_utc(responded_at)
    if start_time is not None and responded_at < start_time - LINK_WINDOW_SLACK:
        return False
    if end_time is not None and responded_at > end_time + LINK_WINDOW_SLACK:
        return False
    return True


class SarvamCallService:
    async def handle_outbound(
        self, payload: OutboundWebhookPayload, schedule: CallSchedule, attempt_number: int
    ) -> Call:
        """One instant-outbound attempt finished. `schedule`/`attempt_number` come from our own
        verified URL token + metadata, so a late webhook for an earlier attempt still gets its call
        record but can never settle a later attempt (the schedule write is matched on it)."""
        status = (payload.status or "").strip().lower()
        connected = status == CONNECTED
        end_time = datetime.now(UTC)  # no end time in this payload (Q14): receipt time
        duration = int(round(payload.duration)) if payload.duration is not None else None
        start_time = end_time - timedelta(seconds=duration) if duration is not None else None

        transcript = None
        if connected:
            transcript = await fetch_transcript_text(payload.app_id, payload.interaction_id)
            transcript = transcript or _webhook_transcript(payload.interaction_transcript)
        silent = patient_silent(transcript)

        variables = payload.final_agent_variables
        disposition = output_variable("disposition", variables) if connected else None
        summary = output_variable("call_summary", variables) if connected else None

        if (
            connected
            and schedule.call_purpose in REMINDER_PURPOSES
            and norm(disposition) == "APPOINTMENT_CONFIRMED"
            and not await reminder_confirmation_saved(schedule, start_time, end_time)
        ):
            logger.warning(
                "reminder_confirmation_not_saved",
                schedule_id=str(schedule.id),
                attempt_id=payload.attempt_id,
            )
            disposition = "NO_ACTION"

        not_reached: CallStatus | None = None
        if not connected:
            call_status = connectivity_call_status(status)
            if call_status is None:
                logger.warning("sarvam_unmapped_call_status", status=payload.status, attempt_id=payload.attempt_id)
                call_status = CallStatus.failed
        else:
            if norm(disposition):
                not_reached = not_reached_status(disposition, silent)
            elif silent:
                # No disposition and the person never spoke: nobody was reached.
                not_reached = CallStatus.no_answer
            if not_reached is not None:
                call_status = not_reached
            elif norm(disposition) == "CALLBACK_SCHEDULED":
                # Picked up but asked to be called later: a "busy" call, not an answered one.
                call_status = CallStatus.busy
            else:
                call_status = CallStatus.answered

        outcome = map_outcome(disposition)
        if connected and not norm(disposition):
            logger.info("sarvam_disposition_missing", attempt_id=payload.attempt_id)

        sarvam_is_emergency = (
            parse_is_emergency(output_variable("is_emergency", variables)) if connected else False
        )
        web_form_red_flag = (
            await _web_enquiry_has_red_flags(str(schedule.id))
            if schedule.call_purpose == CallPurpose.web_enquiry
            else False
        )
        is_emergency = sarvam_is_emergency or web_form_red_flag

        call = await call_repository.get_by_provider_call_id(payload.attempt_id)
        if call is None:
            call = Call(
                call_schedule_id=str(schedule.id),
                person_id=schedule.person_id,
                appointment_id=schedule.appointment_id,
                call_type=call_type_for_purpose(schedule.call_purpose),
                direction=Direction.outbound,
                call_status=call_status,
                start_time=start_time,
                end_time=end_time,
                duration_seconds=duration,
                transcript=transcript,
                transcript_summary=summary,
                provider=VoiceProvider.sarvam,
                provider_call_id=payload.attempt_id,
                provider_conversation_id=payload.interaction_id,
                outcome=outcome,
                is_emergency=is_emergency,
            )
            await call.insert()
            logger.info(
                "call_recorded",
                call_id=str(call.id),
                attempt_id=payload.attempt_id,
                call_status=call_status,
                outcome=outcome,
                is_emergency=is_emergency,
            )
        else:
            # A repeated delivery of the same webhook: refresh, but never wipe a value with None
            # or clear an already-True emergency flag.
            call.call_status = call_status
            call.duration_seconds = duration if duration is not None else call.duration_seconds
            call.transcript = transcript or call.transcript
            call.transcript_summary = summary or call.transcript_summary
            call.provider_conversation_id = payload.interaction_id or call.provider_conversation_id
            call.outcome = outcome or call.outcome
            call.is_emergency = bool(call.is_emergency or is_emergency)
            await call.save()
            logger.info("call_updated", call_id=str(call.id), attempt_id=payload.attempt_id, call_status=call_status)

        if connected:
            await save_caller_location(schedule.person_id, variables)
        await self._settle_schedule(schedule, attempt_number, payload, connected, call_status, not_reached)
        await call_service.link_appointment_created_during_call(call, start_time, end_time)
        return call

    async def _settle_schedule(
        self,
        schedule: CallSchedule,
        attempt_number: int,
        payload: OutboundWebhookPayload,
        connected: bool,
        call_status: CallStatus,
        not_reached: CallStatus | None,
    ) -> None:
        # Every write below matches the row still in_progress at THIS attempt (see
        # call_schedule_repository._find_in_progress_attempt).
        attempt = schedule.model_copy(update={"attempt_number": attempt_number})
        await call_schedule_repository.set_provider_ids(
            schedule.id, attempt_number, payload.attempt_id, payload.interaction_id
        )

        if not connected:
            # Never connected: retried after a short gap while attempts are left (admin-scheduled,
            # callback and web-enquiry calls), otherwise missed. See retry_or_finalize.
            new_status = await call_schedule_repository.retry_or_finalize(attempt, CallScheduleStatus.missed)
        elif not_reached is None:
            # Reached ("busy" = picked up and asked for a callback, which is logged as its own
            # person_requested_callback schedule) — the scheduled call itself is completed.
            new_status = (
                CallScheduleStatus.completed
                if await call_schedule_repository.mark_completed_if_in_progress(attempt)
                else None
            )
        elif schedule_result(schedule.call_purpose, True) == "retry":
            # Connected, nobody reached: retried while attempts are left, then no_response.
            new_status = await call_schedule_repository.retry_or_finalize(
                attempt, CallScheduleStatus.no_response
            )
        else:
            # Reminder calls: connected = completed, as always — the reminder planner decides on
            # its own follow-up attempt.
            new_status = (
                CallScheduleStatus.completed
                if await call_schedule_repository.mark_completed_if_in_progress(attempt)
                else None
            )
        logger.info(
            "call_schedule_settled",
            schedule_id=str(schedule.id),
            attempt=attempt_number,
            sarvam_status=payload.status,
            call_status=call_status,
            new_status=new_status,
        )

    async def handle_inbound(self, payload: InboundWebhookPayload) -> Call:
        """An inbound call to the main agent finished (signature already verified)."""
        end_time = as_utc(payload.end_datetime) or datetime.now(UTC)
        duration = int(round(payload.duration)) if payload.duration is not None else None
        start_time = as_utc(payload.start_datetime) or (
            end_time - timedelta(seconds=duration) if duration is not None else None
        )
        if duration is None and payload.start_datetime and payload.end_datetime:
            duration = int((end_time - start_time).total_seconds())

        transcript = await fetch_transcript_text(payload.app_id, payload.interaction_id)
        transcript = transcript or _webhook_transcript(payload.interaction_transcript)
        disposition = output_variable(
            "disposition", payload.output_agent_variables, payload.final_agent_variables
        )
        summary = output_variable(
            "call_summary", payload.output_agent_variables, payload.final_agent_variables
        )
        outcome = map_outcome(disposition)
        is_emergency = parse_is_emergency(
            output_variable("is_emergency", payload.output_agent_variables, payload.final_agent_variables)
        )

        call = (
            await call_repository.get_by_provider_conversation_id(payload.interaction_id)
            if payload.interaction_id
            else None
        )
        if call is None:
            if payload.user_phone_number:
                person = await person_repository.get_or_create_by_phone(payload.user_phone_number)
                person_id = str(person.id)
            else:
                logger.error("sarvam_inbound_webhook_no_caller_number", interaction_id=payload.interaction_id)
                person_id = "unknown"
            call = Call(
                person_id=person_id,
                call_type=CallType.inbound,
                direction=Direction.inbound,
                call_status=CallStatus.answered,
                start_time=start_time,
                end_time=end_time,
                duration_seconds=duration,
                transcript=transcript,
                transcript_summary=summary,
                provider=VoiceProvider.sarvam,
                provider_conversation_id=payload.interaction_id,
                outcome=outcome,
                is_emergency=is_emergency,
            )
            await call.insert()
            logger.info(
                "call_recorded",
                call_id=str(call.id),
                interaction_id=payload.interaction_id,
                call_type="inbound",
                is_emergency=is_emergency,
            )
        else:
            call.transcript = transcript or call.transcript
            call.transcript_summary = summary or call.transcript_summary
            call.outcome = outcome or call.outcome
            call.is_emergency = bool(call.is_emergency or is_emergency)
            await call.save()
            logger.info("call_updated", call_id=str(call.id), interaction_id=payload.interaction_id)

        await save_caller_location(
            call.person_id, payload.output_agent_variables, payload.final_agent_variables
        )
        await call_service.link_appointment_created_during_call(call, start_time, end_time)
        return call


sarvam_call_service = SarvamCallService()
