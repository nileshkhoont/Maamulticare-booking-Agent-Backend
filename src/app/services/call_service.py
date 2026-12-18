from datetime import datetime, timedelta

from beanie.operators import Set

from app.core.logging import get_logger
from app.models.appointment import Appointment
from app.models.call import Call

# Slack around the call's own start/end to absorb clock skew between Sarvam and this server, and
# the second or two between the tool call and the webhook.
LINK_WINDOW_SLACK = timedelta(minutes=2)

logger = get_logger(__name__)


class CallService:
    """Provider-independent call bookkeeping. The Sarvam webhook handlers that create the Call
    records live in services/sarvam_call_service.py.
    """

    async def link_appointment_created_during_call(
        self, call: Call, start_time: datetime | None, end_time: datetime | None
    ) -> None:
        """book_appointment/reschedule_appointment (agent_tools.py) run *during* the live call,
        before this Call document exists — there is no real calls._id an agent could ever supply
        at that point. Appointment.created_by_call_id is deliberately left unset there and
        backfilled here instead, in two steps:

        1. Exact match on pending_call_ref — the value the tool sent at booking time, filled in by
           the voice platform, not the LLM: the call's Interaction ID (main agent), or the call_ref
           variable, i.e. this call's call_schedules id (outbound calls). Tried first because it's
           unambiguous.
        2. Falls back to a person + created-within-this-call's-time-window heuristic for bookings
           that carry neither. Safe across *different* people's concurrent calls (it's scoped by
           person_id) but could misattribute if the same person genuinely has two overlapping
           calls — step 1 is what actually closes that gap.
        """
        refs = [ref for ref in (call.provider_conversation_id, call.call_schedule_id) if ref]
        appointment = None
        if refs:
            appointment = await Appointment.find_one(
                {"pending_call_ref": {"$in": refs}},
                Appointment.created_by_call_id == None,  # noqa: E711
                Appointment.is_deleted == False,  # noqa: E712
            )

        if appointment is None and start_time and end_time:
            appointment = (
                await Appointment.find(
                    Appointment.person_id == call.person_id,
                    Appointment.created_by_call_id == None,  # noqa: E711
                    Appointment.created_at >= start_time - LINK_WINDOW_SLACK,
                    Appointment.created_at <= end_time + LINK_WINDOW_SLACK,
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
