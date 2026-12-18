"""The rules that turn a call's result into what the admin sees — shared by the Sarvam webhook
handlers (services/sarvam_call_service.py) and the fallback status check
(workers/tasks/call_status_check_task.py), so both always decide the same way.

Two inputs:
- the call's connectivity status from Sarvam (connected / no_answer / busy / failed), and
- for a connected call, the agent's `disposition` output variable. The Sarvam agents fill it with
  the same values the Edesy agents used (plan D4), so the table below is unchanged.
"""

from typing import Literal

from app.core.constants import CallOutcome, CallPurpose, CallStatus
from app.core.logging import get_logger
from app.repositories.call_schedule_repository import AUTO_RETRY_PURPOSES

logger = get_logger(__name__)

# Transcript speakers that are the AI agent rather than the person (stored values: user / agent).
AGENT_SPEAKERS = {"agent", "assistant", "bot", "ai", "system"}


def norm(value: str | None) -> str:
    """Values compared as UPPER_SNAKE_CASE ("no decision", "no-decision" -> NO_DECISION)."""
    return (value or "").strip().upper().replace(" ", "_").replace("-", "_")


def is_patient_speaker(speaker: str | None) -> bool:
    return (speaker or "").strip().lower() not in AGENT_SPEAKERS


# Every disposition value the agents send (main/web: SUCCESS ... DO_NOT_CALL; reminders:
# APPOINTMENT_CONFIRMED ... NO_ACTION), plus older values kept so the mapping of migrated Edesy data
# stays explainable. Anything else is stored as `other` and logged as unmapped_disposition so it can
# be given its own label.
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

# Sarvam's connectivity status for a call attempt (outbound webhook `status`, attempts list
# `connectivity_status`) -> the Calls-page status. Everything but "connected" means the call never
# connected, so nobody was reached.
CONNECTED = "connected"
NOT_CONNECTED_STATUSES: dict[str, CallStatus] = {
    "no_answer": CallStatus.no_answer,
    "busy": CallStatus.line_busy,
    "failed": CallStatus.failed,
}


def connectivity_call_status(status: str | None) -> CallStatus | None:
    """Calls-page status for a call that never connected, None for a connected (or unknown) one."""
    return NOT_CONNECTED_STATUSES.get((status or "").strip().lower())


def map_outcome(disposition: str | None) -> CallOutcome | None:
    key = norm(disposition)
    if not key:
        return None
    mapped = DISPOSITION_TO_OUTCOME.get(key)
    if mapped is None:
        logger.info("unmapped_disposition", disposition=disposition)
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
