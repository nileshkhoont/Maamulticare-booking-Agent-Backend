import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from beanie.operators import Set
from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.core.constants import (
    ActorType,
    AuditAction,
    CallPurpose,
    CallScheduleStatus,
    RequestedBy,
    WebEnquiryCallDecision,
)
from app.core.exceptions import RateLimitedError
from app.core.logging import get_logger
from app.core.web_enquiry_auth import hash_ip
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.repositories.person_repository import person_repository
from app.schemas.web_enquiry import WebEnquiryCreate
from app.services.audit_service import audit_service

logger = get_logger(__name__)

# No 0/O/1/I/L — the reference may be read out over the phone.
_REFERENCE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

# Copied field-for-field from the request onto the stored enquiry.
_STORED_FIELDS = (
    "form_type", "source_page", "full_name", "phone_number", "email",
    "location", "centre", "topic", "message",
    "country", "contact_time", "patient_type", "consult_type", "timezone",
    "preferred_date1", "preferred_date2", "time_window",
    "age", "problem", "duration", "pain_location", "neuro", "function_limit",
    "previous_treatment", "previous_surgery", "previous_surgery_details",
    "medical_conditions", "reports_available", "red_flags",
    "report_reference", "notes",
)  # fmt: skip


def hash_upload_ticket(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


def _new_reference() -> str:
    return "WEB-" + "".join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))


def _form_location(payload: WebEnquiryCreate) -> str | None:
    """The form's location and country as one line — "Ahmedabad", "USA", "London, UK" — or None.
    The country is left out when the location text already names it."""
    location = (payload.location or "").strip()
    country = (payload.country or "").strip()
    if location and country and country.lower() not in location.lower():
        return f"{location}, {country}"
    return location or country or None


class WebEnquiryService:
    async def submit(self, payload: WebEnquiryCreate) -> tuple[WebEnquiry, str | None]:
        """Saves one website form submission, creates the Person only if the number is new (an
        existing Person is never modified — except that its current_location is filled from the
        form's location/country while it is still empty), and queues the automatic AI call.

        Returns the enquiry and, when the visitor attached files, the one-time upload pass (the
        plain value exists only in this response; only its hash is stored).

        Idempotent on request_id: a retried or replayed request returns the enquiry already saved
        for it and creates nothing new (and no new upload pass).
        """
        existing = await WebEnquiry.find_one(WebEnquiry.request_id == payload.request_id)
        if existing:
            return existing, None

        now = datetime.now(UTC)
        await self._enforce_rate_limits(payload, now)

        person, person_created = await self._get_or_create_person(payload)
        decision, pending_schedule = await self._call_decision(payload, person)

        upload_ticket = secrets.token_urlsafe(32) if payload.files_expected else None
        enquiry = WebEnquiry(
            files_expected=payload.files_expected,
            upload_ticket_hash=hash_upload_ticket(upload_ticket) if upload_ticket else None,
            upload_ticket_expires_at=(
                now + timedelta(minutes=settings.web_enquiry_upload_ticket_minutes) if upload_ticket else None
            ),
            **{name: getattr(payload, name) for name in _STORED_FIELDS},
            request_id=payload.request_id,
            reference=_new_reference(),
            consents=payload.given_consents(),
            consent_at=now,
            ip_hash=hash_ip(payload.client_ip),
            person_id=str(person.id),
            person_created=person_created,
            call_decision=decision,
            call_schedule_id=str(pending_schedule.id) if pending_schedule else None,
        )
        try:
            await self._insert_with_unique_reference(enquiry)
        except DuplicateKeyError:
            # Same request_id arrived twice at the same moment — the other one won; return it.
            winner = await WebEnquiry.find_one(WebEnquiry.request_id == payload.request_id)
            if winner:
                return winner, None
            raise

        # The only Person field a form may touch, and only while it is still empty (the form is
        # public — see fill_location_if_empty).
        if await person_repository.fill_location_if_empty(str(person.id), _form_location(payload)):
            logger.info("person_location_saved", person_id=str(person.id), source="web_enquiry")

        if decision == WebEnquiryCallDecision.scheduled:
            schedule = await self._schedule_call(enquiry, now)
            await enquiry.update(Set({WebEnquiry.call_schedule_id: str(schedule.id)}))
            enquiry.call_schedule_id = str(schedule.id)

        logger.info(
            "web_enquiry_saved",
            reference=enquiry.reference,
            form_type=enquiry.form_type.value,
            person_created=person_created,
            call_decision=decision.value,
            files_expected=payload.files_expected,
        )
        return enquiry, upload_ticket

    async def _enforce_rate_limits(self, payload: WebEnquiryCreate, now: datetime) -> None:
        per_phone = await WebEnquiry.find(
            WebEnquiry.phone_number == payload.phone_number,
            WebEnquiry.created_at >= now - timedelta(days=1),
        ).count()
        if per_phone >= settings.web_enquiry_max_per_phone_per_day:
            raise RateLimitedError("Too many requests for this phone number")

        ip_hash = hash_ip(payload.client_ip)
        if ip_hash:
            per_ip = await WebEnquiry.find(
                WebEnquiry.ip_hash == ip_hash,
                WebEnquiry.created_at >= now - timedelta(hours=1),
            ).count()
            if per_ip >= settings.web_enquiry_max_per_ip_per_hour:
                raise RateLimitedError("Too many requests")

    async def _get_or_create_person(self, payload: WebEnquiryCreate) -> tuple[Person, bool]:
        """An existing Person is returned untouched — no name, email or any other change."""
        person = await person_repository.get_by_phone(payload.phone_number)
        if person:
            return person, False
        person = Person(full_name=payload.full_name, phone_number=payload.phone_number, email=payload.email)
        try:
            await person.insert()
        except DuplicateKeyError:
            # Created by a parallel request (or call) in the meantime — use that one, unchanged.
            existing = await person_repository.get_by_phone(payload.phone_number)
            if existing:
                return existing, False
            raise
        return person, True

    async def _call_decision(
        self, payload: WebEnquiryCreate, person: Person
    ) -> tuple[WebEnquiryCallDecision, CallSchedule | None]:
        # Only Indian numbers are auto-called (every form except the international enquiry only
        # accepts +91; an NRI who gives a +91 number on that form is called too).
        if not payload.phone_number.startswith("+91"):
            return WebEnquiryCallDecision.international_number, None
        pending = await CallSchedule.find_one(
            CallSchedule.person_id == str(person.id),
            CallSchedule.call_purpose == CallPurpose.web_enquiry,
            CallSchedule.status == CallScheduleStatus.pending,
            CallSchedule.is_deleted == False,  # noqa: E712
        )
        if pending:
            return WebEnquiryCallDecision.existing_pending_call, pending
        return WebEnquiryCallDecision.scheduled, None

    async def _insert_with_unique_reference(self, enquiry: WebEnquiry) -> None:
        for _ in range(5):
            try:
                await enquiry.insert()
                return
            except DuplicateKeyError as exc:
                if "reference" not in str(exc):
                    raise
                enquiry.id = None
                enquiry.reference = _new_reference()
        raise RuntimeError("could not generate a unique web enquiry reference")

    async def _schedule_call(self, enquiry: WebEnquiry, now: datetime) -> CallSchedule:
        schedule = CallSchedule(
            person_id=enquiry.person_id,
            scheduled_at=now + timedelta(minutes=settings.web_enquiry_call_delay_minutes),
            call_purpose=CallPurpose.web_enquiry,
            requested_by=RequestedBy.system,
            notes=f"Website enquiry {enquiry.reference}",
            status=CallScheduleStatus.pending,
        )
        await schedule.insert()
        await audit_service.record(
            actor_type=ActorType.system,
            action=AuditAction.create,
            entity_type="call_schedule",
            entity_id=str(schedule.id),
            after=schedule.model_dump(mode="json"),
        )
        return schedule


web_enquiry_service = WebEnquiryService()
