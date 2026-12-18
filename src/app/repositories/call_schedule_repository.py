from datetime import UTC, datetime, timedelta

from beanie import PydanticObjectId, UpdateResponse
from beanie.operators import Set

from app.core.config import settings
from app.core.constants import CallPurpose, CallScheduleStatus, VoiceProvider
from app.models.call_schedule import CallSchedule
from app.schemas.common import PageParams

# Purposes that are retried automatically when a call doesn't connect. Reminder calls are left
# out on purpose: reminder_planner_task already plans their own retries as separate rows.
AUTO_RETRY_PURPOSES = (
    CallPurpose.admin_scheduled,
    CallPurpose.person_requested_callback,
    CallPurpose.web_enquiry,
)


class CallScheduleRepository:
    async def get_by_id(self, schedule_id: str) -> CallSchedule | None:
        if not PydanticObjectId.is_valid(schedule_id):
            return None
        schedule = await CallSchedule.get(schedule_id)
        if schedule is None or schedule.is_deleted:
            return None
        return schedule

    async def list_due(
        self,
        as_of: datetime,
        limit: int = 50,
        exclude_purposes: list[CallPurpose] | None = None,
    ) -> list[CallSchedule]:
        """The outbound queue worker's core read: all pending entries due now — backed by the
        {status, scheduled_at} compound index (schema doc §6).
        """
        query: dict = {
            "status": CallScheduleStatus.pending,
            "scheduled_at": {"$lte": as_of},
            "is_deleted": False,
        }
        if exclude_purposes:
            query["call_purpose"] = {"$nin": [p.value for p in exclude_purposes]}

        return (
            await CallSchedule.find(query)
            .sort(+CallSchedule.scheduled_at)
            .limit(limit)
            .to_list()
        )

    async def list_due_reminders(self, as_of: datetime, limit: int = 50) -> list[CallSchedule]:
        """Pending reminder schedules due as_of, sorted by attempt_number ASC, then appointment_datetime ASC."""
        query: dict = {
            "status": CallScheduleStatus.pending,
            "scheduled_at": {"$lte": as_of},
            "is_deleted": False,
            "call_purpose": {
                "$in": [
                    CallPurpose.appointment_reminder_day_before.value,
                    CallPurpose.appointment_reminder_morning.value,
                ]
            },
        }
        return (
            await CallSchedule.find(query)
            .sort([("attempt_number", 1), ("appointment_datetime", 1)])
            .limit(limit)
            .to_list()
        )

    async def count_dispatched_in_range(
        self, start_time: datetime, end_time: datetime, purposes: list[CallPurpose]
    ) -> int:
        return await CallSchedule.find(
            {"call_purpose": {"$in": [p.value for p in purposes]}},
            {"dispatched_at": {"$gte": start_time, "$lt": end_time}},
            CallSchedule.is_deleted == False,  # noqa: E712
        ).count()

    async def count_active_in_progress(
        self, since: datetime, purposes: list[CallPurpose]
    ) -> int:
        return await CallSchedule.find(
            CallSchedule.status == CallScheduleStatus.in_progress,
            {"call_purpose": {"$in": [p.value for p in purposes]}},
            {"dispatched_at": {"$gte": since}},
            CallSchedule.is_deleted == False,  # noqa: E712
        ).count()

    async def cancel_pending_reminders_for_appointment(
        self, appointment_id: str, purpose: CallPurpose | None = None
    ) -> int:
        query: dict = {
            "appointment_id": appointment_id,
            "status": CallScheduleStatus.pending,
            "is_deleted": False,
        }
        if purpose:
            query["call_purpose"] = purpose.value
        else:
            query["call_purpose"] = {
                "$in": [
                    CallPurpose.appointment_reminder_day_before.value,
                    CallPurpose.appointment_reminder_morning.value,
                ]
            }
        result = await CallSchedule.find(query).update(
            Set({CallSchedule.status: CallScheduleStatus.cancelled})
        )
        return result.modified_count

    async def claim_for_dispatch(
        self, schedule_id: PydanticObjectId, dispatched_at: datetime | None = None
    ) -> CallSchedule | None:
        """Atomically flips ONE schedule pending -> in_progress and stamps dispatched_at, returning
        the claimed row — or None if it's no longer pending (another worker/tick already claimed
        it, or an admin cancelled it in the meantime). A single find_one_and_update, so two
        overlapping dispatch ticks can never both claim — and both place — the same call.
        """
        stamp = dispatched_at or datetime.now(UTC)
        return await CallSchedule.find_one(
            CallSchedule.id == schedule_id,
            CallSchedule.status == CallScheduleStatus.pending,
            CallSchedule.is_deleted == False,  # noqa: E712
        ).update(
            Set({CallSchedule.status: CallScheduleStatus.in_progress, CallSchedule.dispatched_at: stamp}),
            response_type=UpdateResponse.NEW_DOCUMENT,
        )

    async def list_stuck_in_progress(self, older_than: datetime) -> list[CallSchedule]:
        """in_progress rows dispatched before `older_than`. Rows dispatched before dispatched_at
        existed (still in_progress at deploy time) have none, so only those fall back to the old
        updated_at comparison — nothing is left stuck forever across the upgrade.
        """
        return await CallSchedule.find(
            CallSchedule.status == CallScheduleStatus.in_progress,
            CallSchedule.is_deleted == False,  # noqa: E712
            {
                "$or": [
                    {"dispatched_at": {"$lte": older_than}},
                    {"dispatched_at": None, "updated_at": {"$lte": older_than}},
                ]
            },
        ).to_list()

    async def retry_or_finalize(
        self,
        schedule: CallSchedule,
        final_status: CallScheduleStatus = CallScheduleStatus.missed,
    ) -> CallScheduleStatus | None:
        """Called when an attempt did not reach the person: it never connected (no answer, line
        busy, failed, Sarvam refused to place it, or no result arrived in time), or it connected
        but nobody was reached (silent pick-up, voicemail ... — see services/sarvam_call_service.py). For AUTO_RETRY_PURPOSES with attempts left, the SAME row
        goes back to pending, due again after the retry gap, with attempt_number + 1 — the admin
        keeps seeing one row. Otherwise the row becomes `final_status`: missed (never connected)
        or no_response (connected, nobody reached).

        One conditional write, matched on the row still being in_progress AT THIS attempt_number:
        a duplicate/late webhook, or the stuck sweep racing the webhook, can never count the same
        failed attempt twice or overwrite a result already saved. A late webhook for this attempt
        still gets its call record (it carries its own schedule id and attempt number).
        Returns the status written, or None if the row had already moved on (nothing changed).
        """
        can_retry = (
            schedule.call_purpose in AUTO_RETRY_PURPOSES
            and schedule.attempt_number < settings.scheduled_call_retry_max_attempts
        )
        if can_retry:
            new_status = CallScheduleStatus.pending
            update = Set(
                {
                    CallSchedule.status: new_status,
                    CallSchedule.scheduled_at: datetime.now(UTC)
                    + timedelta(minutes=settings.scheduled_call_retry_gap_minutes),
                    CallSchedule.attempt_number: schedule.attempt_number + 1,
                }
            )
        else:
            new_status = final_status
            update = Set({CallSchedule.status: new_status})

        result = await self._find_in_progress_attempt(schedule).update(update)
        return new_status if result.modified_count == 1 else None

    async def mark_completed_if_in_progress(self, schedule: CallSchedule) -> bool:
        """in_progress -> completed for THIS attempt only (same conditional match as
        retry_or_finalize), so a status check racing the webhook can't overwrite a result already
        saved. Returns whether it changed anything.
        """
        result = await self._find_in_progress_attempt(schedule).update(
            Set({CallSchedule.status: CallScheduleStatus.completed})
        )
        return result.modified_count == 1

    async def set_provider_ids(
        self,
        schedule_id: PydanticObjectId,
        attempt_number: int,
        provider_call_id: str,
        provider_conversation_id: str | None,
    ) -> None:
        """Stores Sarvam's ids for an attempt — only while the row is still on THAT attempt, so a
        late webhook never overwrites the ids of a newer retry."""
        values: dict = {
            CallSchedule.provider: VoiceProvider.sarvam,
            CallSchedule.provider_call_id: provider_call_id,
        }
        if provider_conversation_id:
            values[CallSchedule.provider_conversation_id] = provider_conversation_id
        await CallSchedule.find_one(CallSchedule.id == schedule_id, self._attempt_match(attempt_number)).update(
            Set(values)
        )

    @staticmethod
    def _attempt_match(attempt_number: int) -> dict:
        # A row stored without attempt_number at all is attempt 1 (the model's default).
        return (
            {"attempt_number": {"$in": [1, None]}}
            if attempt_number == 1
            else {"attempt_number": attempt_number}
        )

    @classmethod
    def _find_in_progress_attempt(cls, schedule: CallSchedule):
        return CallSchedule.find_one(
            CallSchedule.id == schedule.id,
            CallSchedule.status == CallScheduleStatus.in_progress,
            cls._attempt_match(schedule.attempt_number),
        )

    async def list_filtered(
        self,
        page: PageParams,
        statuses: list[CallScheduleStatus] | None = None,
        call_purpose: CallPurpose | None = None,
        person_ids: list[str] | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> tuple[list[CallSchedule], int]:
        conditions: list = [CallSchedule.is_deleted == False]  # noqa: E712
        if statuses:
            conditions.append({"status": {"$in": [s.value for s in statuses]}})
        if call_purpose:
            conditions.append(CallSchedule.call_purpose == call_purpose)
        if person_ids is not None:
            conditions.append({"person_id": {"$in": person_ids}})
        if date_from or date_to:
            range_query: dict = {}
            if date_from:
                range_query["$gte"] = date_from
            if date_to:
                range_query["$lte"] = date_to
            conditions.append({"scheduled_at": range_query})

        query = CallSchedule.find(*conditions)
        total = await query.count()
        items = (
            await query.sort(-CallSchedule.scheduled_at)
            .skip(page.skip)
            .limit(page.page_size)
            .to_list()
        )
        return items, total


call_schedule_repository = CallScheduleRepository()
