"""One-way, OUTBOUND-ONLY WhatsApp notifications: sends a pre-approved template message to the
patient whenever appointment_service.py books/reschedules/cancels their appointment. Patients can
act on an appointment through this notification channel (the separate, optional chatbot in
chatbot_service.py can). A reply they send lands in the clinic's own WhatsApp Business app for a human to read; this system never
processes it (see api/v1/endpoints/webhooks.py's POST /webhooks/whatsapp, which logs and ignores
`messages[]` payload entries by design).

Outbound sends are poll-based (workers/tasks/whatsapp_push_task.py), not fired inline from
appointment_service.py, matching this codebase's existing convention of never calling an external
integration synchronously from an admin-facing request.

Unlike Google Calendar, reschedule needs ONE piece of special handling: appointment_service.
reschedule_existing creates a brand-new Appointment row (status=rescheduled) and independently
cancels the old one (status=cancelled) as two separate rows — for Google Calendar that's fine
(delete old event, create new event), but for a patient-facing message, notifying on BOTH rows
would send a confusing "cancelled" message immediately followed by a "rescheduled" one for what is
really one action. Fix lives in appointment_service.py: only the new (rescheduled) row ever gets
whatsapp_notification_status=pending set — the old (now-cancelled) row's WhatsApp fields are left
None entirely, so the push sweep (which only ever queries status=pending) never picks it up.

Every write here uses Beanie's atomic `Set` operator (a MongoDB `$set` touching only the named
fields) instead of `appointment.save()`. `save()` writes EVERY field from this process's in-memory
copy of the document — including whatsapp_notification_status/whatsapp_message_id, which this
exact appointment's google_calendar_sync_service is independently reading/writing on its OWN
in-memory copy of the SAME row at roughly the same time (both are poll-based sweeps that pick up a
freshly-booked appointment within the same ~30s window). Two `save()` calls racing like that is a
classic lost-update: whichever one saves last silently overwrites the other's fields back to its
own stale snapshot — root-caused 2026-10-15 from a real double-send (whatsapp_notification_status
got reverted from "sent" back to "pending" by a concurrent google_calendar_push_task save, so the
next whatsapp sweep tick saw "pending" again and sent a second message). `Set` sidesteps this
entirely: it only ever touches the fields named in this file, so it can never clobber a field some
other concurrent writer owns.
"""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from beanie import UpdateResponse
from beanie.operators import Inc, Set

from app.core.config import settings
from app.core.constants import WhatsAppNotificationStatus, WhatsAppNotificationType
from app.core.exceptions import WhatsAppIntegrationError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.integrations.whatsapp.client import whatsapp_client
from app.integrations.whatsapp.interakt_client import interakt_client
from app.integrations.whatsapp.schemas import WhatsAppSendResult
from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.repositories.person_repository import person_repository
from app.utils.datetime_utils import ensure_utc

logger = get_logger(__name__)

_DEFAULT_TIMEZONE = "Asia/Kolkata"  # fallback only — see _resolve_timezone

_TEMPLATE_NAMES: dict[WhatsAppNotificationType, str] = {
    WhatsAppNotificationType.booked: "appointment_booked_v1",
    WhatsAppNotificationType.rescheduled: "appointment_rescheduled_v1",
    WhatsAppNotificationType.cancelled: "appointment_cancelled_v1",
}

_INTERAKT_TEMPLATE_NAMES: dict[WhatsAppNotificationType, str] = {
    WhatsAppNotificationType.booked: "appointment_confirmation",
    WhatsAppNotificationType.rescheduled: "appointment_rescheduled",
    WhatsAppNotificationType.cancelled: "appointment_cancelled",
}

# Status rank used to decide whether a status webhook event is forward progress (ignore a
# same-or-lower-rank redelivery) or must be applied (a higher rank, or "failed" regardless of
# rank — see process_status_webhook_event).
_STATUS_RANK: dict[str, int] = {
    WhatsAppNotificationStatus.pending.value: 0,
    WhatsAppNotificationStatus.sending.value: 1,
    WhatsAppNotificationStatus.sent.value: 2,
    WhatsAppNotificationStatus.delivered.value: 3,
    WhatsAppNotificationStatus.read.value: 4,
}


class WhatsAppNotificationService:
    async def _resolve_timezone(self) -> str:
        config = await BusinessConfig.find_one({})
        return config.timezone if config and config.timezone else _DEFAULT_TIMEZONE

    def _format_phone(self, phone_number: str) -> str:
        # Meta's `to` field wants digits only, no leading "+" (Person.phone_number is stored
        # E.164, e.g. "+919876543210").
        return phone_number.lstrip("+")

    def _localize(self, dt_utc: datetime, timezone: str) -> datetime:
        try:
            return dt_utc.astimezone(ZoneInfo(timezone))
        except ZoneInfoNotFoundError:
            logger.warning("whatsapp_invalid_timezone", timezone=timezone)
            return dt_utc.astimezone(ZoneInfo(_DEFAULT_TIMEZONE))

    async def _send(
        self,
        notification_type: WhatsAppNotificationType,
        phone_number: str,
        name: str,
        local_time: datetime,
    ) -> WhatsAppSendResult:
        if settings.whatsapp_provider == "interakt":
            # The Interakt templates take date and time as two separate variables.
            return await interakt_client.send_template_message(
                phone_number=phone_number,
                template_name=_INTERAKT_TEMPLATE_NAMES[notification_type],
                language_code=settings.interakt_template_language_code,
                body_values=[name, local_time.strftime("%d %b %Y"), local_time.strftime("%I:%M %p")],
            )
        return await whatsapp_client.send_template_message(
            to=self._format_phone(phone_number),
            template_name=_TEMPLATE_NAMES[notification_type],
            language_code=settings.meta_whatsapp_template_language_code,
            body_parameters=[name, local_time.strftime("%d %b %Y, %I:%M %p")],
        )

    # --- Outbound: app -> WhatsApp (called only by whatsapp_push_task's sweep) ---

    async def process_pending_appointment(self, appointment: Appointment) -> None:
        # Atomic pending -> sending claim: stamps whatsapp_send_started_at and $inc's the attempt
        # count in the same write. None means the row is no longer pending (an overlapping sweep
        # tick already claimed it, or it was sent since the sweep read it), so a stale snapshot
        # can never trigger a second send. Rows that already carry a message id are excluded —
        # see the already-sent branch just below.
        claimed = await Appointment.find_one(
            Appointment.id == appointment.id,
            Appointment.whatsapp_notification_status == WhatsAppNotificationStatus.pending,
            Appointment.whatsapp_message_id == None,  # noqa: E711
        ).update(
            Set(
                {
                    Appointment.whatsapp_notification_status: WhatsAppNotificationStatus.sending,
                    Appointment.whatsapp_send_started_at: utcnow(),
                }
            ),
            Inc({Appointment.whatsapp_notification_attempt_count: 1}),
            response_type=UpdateResponse.NEW_DOCUMENT,
        )
        if claimed is None:
            # Still pending but already has a message id: it was sent on an earlier claim and then
            # re-queued — mark it sent rather than double-send (same guard as before).
            await Appointment.find_one(
                Appointment.id == appointment.id,
                Appointment.whatsapp_notification_status == WhatsAppNotificationStatus.pending,
                Appointment.whatsapp_message_id != None,  # noqa: E711
            ).update(Set({Appointment.whatsapp_notification_status: WhatsAppNotificationStatus.sent}))
            return

        try:
            person = await person_repository.get_by_id(claimed.person_id)
            if person is None:
                raise WhatsAppIntegrationError(
                    f"Person {claimed.person_id} not found for WhatsApp notification"
                )

            timezone = await self._resolve_timezone()
            result = await self._send(
                claimed.whatsapp_notification_type,
                person.phone_number,
                person.full_name or person.phone_number,
                self._localize(ensure_utc(claimed.appointment_datetime), timezone),
            )

            await self._finish_claim(
                claimed,
                {
                    Appointment.whatsapp_message_id: result.message_id,
                    Appointment.whatsapp_notification_status: WhatsAppNotificationStatus.sent,
                    Appointment.whatsapp_notification_error: None,
                    Appointment.whatsapp_notification_last_event_at: utcnow(),
                },
            )
            logger.info(
                "whatsapp_notification_sent",
                appointment_id=str(claimed.id),
                message_id=result.message_id,
            )
        except WhatsAppIntegrationError as exc:
            await self._finish_claim(
                claimed,
                {
                    Appointment.whatsapp_notification_status: WhatsAppNotificationStatus.failed,
                    Appointment.whatsapp_notification_error: str(exc),
                },
            )
            logger.error("whatsapp_notification_failed", appointment_id=str(claimed.id), error=str(exc))

    async def _finish_claim(self, claimed: Appointment, updates: dict) -> None:
        """Applies a send's result ONLY if the row is still in the exact claim this send made. If
        appointment_service re-queued the row while the send was in flight (e.g. the admin
        cancelled while the "booked" confirmation was still going out), the newer pending
        notification wins and the next sweep tick sends it — instead of this result overwriting
        it as "sent" and the patient never hearing about the cancellation.
        """
        result = await Appointment.find_one(
            Appointment.id == claimed.id,
            Appointment.whatsapp_notification_status == WhatsAppNotificationStatus.sending,
            Appointment.whatsapp_send_started_at == claimed.whatsapp_send_started_at,
        ).update(Set(updates))
        if result.modified_count == 0:
            logger.info("whatsapp_notification_result_superseded", appointment_id=str(claimed.id))

    # --- Inbound (status only): Meta's status webhook -> app ---

    async def process_status_webhook_event(
        self, message_id: str, new_status: str, error_detail: str | None
    ) -> None:
        appointment = await Appointment.find_one(Appointment.whatsapp_message_id == message_id)
        if appointment is None:
            # Not one of ours (e.g. a message sent by hand from the WhatsApp Business app
            # directly) — nothing to update, never an error.
            logger.info("whatsapp_status_event_unmatched", message_id=message_id, status=new_status)
            return

        updates: dict = {Appointment.whatsapp_notification_last_event_at: utcnow()}
        if new_status == WhatsAppNotificationStatus.failed.value:
            updates[Appointment.whatsapp_notification_status] = WhatsAppNotificationStatus.failed
            updates[Appointment.whatsapp_notification_error] = (
                error_detail or "WhatsApp reported delivery failure"
            )
        else:
            current_rank = _STATUS_RANK.get(
                appointment.whatsapp_notification_status.value
                if appointment.whatsapp_notification_status
                else "",
                -1,
            )
            new_rank = _STATUS_RANK.get(new_status, -1)
            if new_rank <= current_rank:
                # Same-or-lower-rank redelivery (Meta can redeliver/reorder status webhooks) —
                # a pure no-op, not an error.
                return
            updates[Appointment.whatsapp_notification_status] = WhatsAppNotificationStatus(new_status)

        await appointment.update(Set(updates))
        logger.info(
            "whatsapp_status_event_applied",
            appointment_id=str(appointment.id),
            message_id=message_id,
            status=new_status,
        )


whatsapp_notification_service = WhatsAppNotificationService()
