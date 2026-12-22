import re
import unicodedata
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import settings
from app.core.constants import CallScheduleStatus, WebEnquiryCallDecision, WebEnquiryFormType

INDIAN_MOBILE = re.compile(r"^\+91[6-9]\d{9}$")
E164 = re.compile(r"^\+[1-9]\d{6,14}$")
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{16,64}$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RED_FLAGS = {"weakness", "bladder-bowel", "saddle", "fever", "trauma"}

# Which consent ticks each form requires (the website shows exactly these as required checkboxes).
REQUIRED_CONSENTS: dict[WebEnquiryFormType, tuple[str, ...]] = {
    WebEnquiryFormType.contact: ("consent",),
    WebEnquiryFormType.report_upload: ("consent",),
    WebEnquiryFormType.international_enquiry: ("consent_data", "consent_emergency"),
    WebEnquiryFormType.teleconsult_booking: ("consent_tele", "consent_data"),
}


def _is_valid_name(value: str) -> bool:
    """Letters in any script (incl. Gujarati/Hindi vowel signs), spaces and . ' - only, with at
    least 2 letters."""
    letters = 0
    for ch in value:
        category = unicodedata.category(ch)
        if category.startswith("L"):
            letters += 1
        elif category.startswith("M") or ch in " .'-":
            continue
        else:
            return False
    return letters >= 2


class WebEnquiryCreate(BaseModel):
    """Body the website's server sends (already validated there; re-validated here because the
    server is authoritative). Only full_name, phone_number and the form's consent ticks are
    required; every other field is optional. Unknown keys are rejected."""

    model_config = ConfigDict(extra="forbid")

    request_id: str
    form_type: WebEnquiryFormType
    source_page: str | None = Field(default=None, max_length=300)
    client_ip: str | None = Field(default=None, max_length=64)

    full_name: str = Field(min_length=2, max_length=100)
    phone_number: str = Field(max_length=20)
    email: str | None = Field(default=None, max_length=254)

    location: str | None = Field(default=None, max_length=120)
    centre: Literal["ahmedabad", "surat", "online", "no-preference"] | None = None
    topic: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=2000)

    country: str | None = Field(default=None, max_length=80)
    contact_time: str | None = Field(default=None, max_length=120)
    patient_type: Literal["domestic", "international"] | None = None
    consult_type: Literal["initial", "follow-up"] | None = None
    timezone: str | None = Field(default=None, max_length=80)
    preferred_date1: str | None = None
    preferred_date2: str | None = None
    time_window: Literal["morning", "afternoon", "evening", "any"] | None = None

    age: int | None = Field(default=None, ge=1, le=120)
    problem: str | None = Field(default=None, max_length=300)
    duration: str | None = Field(default=None, max_length=120)
    pain_location: str | None = Field(default=None, max_length=200)
    neuro: Literal["none", "radiating", "numbness", "weakness", "several", "unsure"] | None = None
    function_limit: str | None = Field(default=None, max_length=500)
    previous_treatment: str | None = Field(default=None, max_length=800)
    previous_surgery: Literal["no", "yes"] | None = None
    previous_surgery_details: str | None = Field(default=None, max_length=500)
    medical_conditions: str | None = Field(default=None, max_length=800)
    reports_available: Literal["yes", "no"] | None = None
    red_flags: list[str] = Field(default_factory=list, max_length=len(RED_FLAGS))

    report_reference: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=1000)

    # How many report files the visitor attached. When > 0 the response carries a one-time upload
    # pass the browser uses to send those files (see POST /public/web-enquiries/uploads).
    files_expected: int = Field(default=0, ge=0, le=20)

    consent: bool | None = None
    consent_data: bool | None = None
    consent_emergency: bool | None = None
    consent_tele: bool | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_to_none(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("request_id")
    @classmethod
    def _check_request_id(cls, value: str) -> str:
        if not REQUEST_ID.match(value):
            raise ValueError("invalid request_id")
        return value

    @field_validator("source_page")
    @classmethod
    def _check_source_page(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("/"):
            raise ValueError("source_page must be a site path")
        return value

    @field_validator("full_name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        value = re.sub(r"\s+", " ", value)
        if not _is_valid_name(value):
            raise ValueError("name may contain only letters, spaces, . ' and -")
        return value

    @field_validator("phone_number")
    @classmethod
    def _clean_phone(cls, value: str) -> str:
        return re.sub(r"[\s\-()]", "", value)

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str | None) -> str | None:
        if value is not None and not EMAIL.match(value):
            raise ValueError("invalid email address")
        return value.lower() if value else value

    @field_validator("preferred_date1", "preferred_date2")
    @classmethod
    def _check_date(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not ISO_DATE.match(value):
            raise ValueError("date must be YYYY-MM-DD")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("invalid date") from exc
        # One day of slack: the visitor's "today" can be behind ours across time zones.
        if parsed < (datetime.now(UTC) - timedelta(days=1)).date():
            raise ValueError("date must be today or later")
        return value

    @field_validator("red_flags")
    @classmethod
    def _check_red_flags(cls, value: list[str]) -> list[str]:
        if not set(value) <= RED_FLAGS:
            raise ValueError("unknown red flag")
        return sorted(set(value))

    @model_validator(mode="after")
    def _check_form_rules(self):
        # Every form except the international enquiry takes ONLY an Indian mobile number (+91,
        # 10 digits starting 6-9). The international enquiry accepts any E.164 number.
        if self.form_type == WebEnquiryFormType.international_enquiry:
            if not E164.match(self.phone_number):
                raise ValueError("phone_number must include the country code, e.g. +44...")
        elif not INDIAN_MOBILE.match(self.phone_number):
            raise ValueError("phone_number must be +91 followed by a 10-digit mobile number starting 6-9")

        for name in REQUIRED_CONSENTS[self.form_type]:
            if getattr(self, name) is not True:
                raise ValueError(f"{name} must be accepted")

        if self.files_expected > settings.web_enquiry_max_files:
            raise ValueError(f"at most {settings.web_enquiry_max_files} files can be attached")
        if self.form_type == WebEnquiryFormType.contact and self.files_expected:
            raise ValueError("the contact form takes no files")
        if self.form_type == WebEnquiryFormType.report_upload and not self.files_expected:
            raise ValueError("the report upload form needs at least one file")
        return self

    def given_consents(self) -> dict[str, bool]:
        return {
            name: value
            for name in ("consent", "consent_data", "consent_emergency", "consent_tele")
            if (value := getattr(self, name)) is not None
        }


class WebEnquiryAccepted(BaseModel):
    """The ONLY thing the website ever gets back — never person data, and the same shape whether
    or not the phone number was already known."""

    success: bool = True
    reference: str
    # Only when files were announced (files_expected > 0) and only on the first response.
    upload_ticket: str | None = None
    upload_expires_at: datetime | None = None


class WebEnquiryFileOut(BaseModel):
    id: str
    original_name: str
    content_type: str
    size_bytes: int
    access_url: str
    uploaded_at: datetime


class WebEnquiryOut(BaseModel):
    id: str
    reference: str
    form_type: WebEnquiryFormType
    source_page: str | None = None
    full_name: str
    phone_number: str
    email: str | None = None
    location: str | None = None
    centre: str | None = None
    topic: str | None = None
    message: str | None = None
    country: str | None = None
    contact_time: str | None = None
    patient_type: str | None = None
    consult_type: str | None = None
    timezone: str | None = None
    preferred_date1: str | None = None
    preferred_date2: str | None = None
    time_window: str | None = None
    age: int | None = None
    problem: str | None = None
    duration: str | None = None
    pain_location: str | None = None
    neuro: str | None = None
    function_limit: str | None = None
    previous_treatment: str | None = None
    previous_surgery: str | None = None
    previous_surgery_details: str | None = None
    medical_conditions: str | None = None
    reports_available: str | None = None
    red_flags: list[str] = []
    report_reference: str | None = None
    notes: str | None = None
    files_expected: int = 0
    files: list[WebEnquiryFileOut] = []
    consents: dict[str, bool] = {}
    consent_at: datetime
    person_id: str
    person_created: bool
    person_city: str | None = None
    call_decision: WebEnquiryCallDecision
    call_schedule_id: str | None = None
    call_status: CallScheduleStatus | None = None
    call_scheduled_at: datetime | None = None
    created_at: datetime
