"""The rules that turn Edesy's result for a call into what the admin sees — shared by the
call.ended webhook (services/call_service.py) and the 1-minute status check
(workers/tasks/call_status_check_task.py), so both always decide the same way.

Edesy's "Outcome" (its `endDisposition`, the same value the webhook sends as
outcome.disposition) is only in the webhook when the AI ended the call after a conversation. For a
call where the person stayed silent or hung up, the webhook carries just {"status": "completed"}
and Edesy fills the Outcome in afterwards — confirmed against real webhooks 2026-12-09. That's why
the 1-minute check reads it from Edesy's API for those calls.
"""

from typing import Literal

from app.core.constants import CallOutcome, CallPurpose, CallStatus
from app.core.logging import get_logger
from app.repositories.call_schedule_repository import AUTO_RETRY_PURPOSES

logger = get_logger(__name__)

# Transcript speakers that are the AI agent rather than the person (stored values: user / agent).
AGENT_SPEAKERS = {"agent", "assistant", "bot", "ai", "system"}


def norm(value: str | None) -> str:
    """Edesy values compared as UPPER_SNAKE_CASE ("no decision", "no-decision" -> NO_DECISION)."""
    return (value or "").strip().upper().replace(" ", "_").replace("-", "_")


def is_patient_speaker(speaker: str | None) -> bool:
    return (speaker or "").strip().lower() not in AGENT_SPEAKERS


# Values from Edesy's dispositions reference plus the two seen in our own data but not documented
# there (NO_RESPONSE, MAX_DURATION). Anything else (CUSTOM, or a value Edesy adds later) is stored
# as `other` and logged as edesy_unmapped_disposition so it can be given its own label.
DISPOSITION_TO_OUTCOME: dict[str, CallOutcome] = {
    "SUCCESS": CallOutcome.success,
    "COMPLETED": CallOutcome.success,
    "QUALIFIED": CallOutcome.success,
    "NOT_INTERESTED": CallOutcome.not_interested,
    "CALLBACK_SCHEDULED": CallOutcome.callback_requested,
    "CALLBACK_REQUESTED": CallOutcome.callback_requested,
    "NO_DECISION": CallOutcome.no_decision,
    "NO_RESPONSE": CallOutcome.no_response,
    "NO_ANSWER": CallOutcome.no_answer,
    "VOICEMAIL": CallOutcome.voicemail,
    "BUSY": CallOutcome.busy,
    "FAILED": CallOutcome.failed,
    "PARTIAL": CallOutcome.call_time_limit,
    "MAX_DURATION": CallOutcome.call_time_limit,
    "WRONG_NUMBER": CallOutcome.wrong_number,
    "DO_NOT_CALL": CallOutcome.do_not_call,
    "TRANSFERRED": CallOutcome.transferred,
    "CUSTOM": CallOutcome.other,
    # The reminder agent's own dispositions (seen on real reminder calls up to 7 Dec 2026) — shown
    # with the same labels as the old outcome values were converted to in the database.
    "APPOINTMENT_CONFIRMED": CallOutcome.success,
    "APPOINTMENT_RESCHEDULED": CallOutcome.success,
    "APPOINTMENT_BOOKED": CallOutcome.success,
    "CONFIRMATION_DECLINED": CallOutcome.not_interested,
    "NO_ACTION": CallOutcome.no_decision,
    "NO_ACTION_TAKEN": CallOutcome.no_decision,
}

# A CONNECTED outbound call whose Outcome shows nobody was actually reached -> the call status
# shown on the Calls page. NO_DECISION / NO_RESPONSE only count when the person never said a word —
# if they spoke at all, it was a real (if undecided) conversation and is not retried.
NOT_REACHED_DISPOSITIONS: dict[str, CallStatus] = {
    "NO_ANSWER": CallStatus.no_answer,
    "VOICEMAIL": CallStatus.no_answer,
    "BUSY": CallStatus.line_busy,
    "FAILED": CallStatus.failed,
}
SILENT_DISPOSITIONS = {"NO_DECISION", "NO_RESPONSE"}


def map_outcome(disposition: str | None) -> CallOutcome | None:
    key = norm(disposition)
    if not key:
        return None
    mapped = DISPOSITION_TO_OUTCOME.get(key)
    if mapped is None:
        logger.info("edesy_unmapped_disposition", disposition=disposition)
        return CallOutcome.other
    return mapped


def not_reached_status(disposition: str | None, patient_silent: bool) -> CallStatus | None:
    """For a CONNECTED outbound call: the Calls-page status when nobody was reached (silent
    pick-up, no answer, voicemail, line busy, failed), or None when the person was reached.
    """
    key = norm(disposition)
    if key in NOT_REACHED_DISPOSITIONS:
        return NOT_REACHED_DISPOSITIONS[key]
    if key in SILENT_DISPOSITIONS and patient_silent:
        return CallStatus.no_answer
    return None


def schedule_result(purpose: CallPurpose, not_reached: bool) -> Literal["completed", "retry"]:
    """What a CONNECTED call means for its scheduled call. "retry" goes through
    call_schedule_repository.retry_or_finalize (retry while attempts are left, then no_response).
    Reminder calls are never retried here: connected = completed, as always — the reminder planner
    decides on its own follow-up attempt.
    """
    if not_reached and purpose in AUTO_RETRY_PURPOSES:
        return "retry"
    return "completed"
