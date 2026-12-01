from datetime import datetime

import pymongo
from pydantic import BaseModel

from app.core.constants import WebEnquiryCallDecision, WebEnquiryFormType
from app.db.base import TimestampedDocument


class WebEnquiryFile(BaseModel):
    """One report file attached to an enquiry. The file itself lives in the private folder
    settings.web_enquiry_files_dir/<enquiry id>/<stored_name>; stored_name is random, never the
    patient's own file name."""

    id: str
    original_name: str
    content_type: str
    size_bytes: int
    stored_name: str
    access_url: str  # admin-only API link, built from PUBLIC_BASE_URL
    uploaded_at: datetime


class WebEnquiry(TimestampedDocument):
    """One form submitted on the public website. Written only by the signed website endpoint
    (api/v1/endpoints/web_enquiries.py) and read only by admins.

    Only full_name and phone_number are required by the website; every other field is optional and
    stored exactly as submitted (already validated). Uploaded files are NOT part of this phase.
    """

    reference: str  # shown to the patient, e.g. "WEB-7K3QX9"
    request_id: str  # the website's own per-submission id — unique, so a replayed/retried request is never saved twice
    form_type: WebEnquiryFormType
    source_page: str | None = None

    full_name: str
    phone_number: str  # E.164
    email: str | None = None

    # Contact form
    location: str | None = None
    centre: str | None = None
    topic: str | None = None
    message: str | None = None

    # International enquiry / teleconsultation
    country: str | None = None
    contact_time: str | None = None
    patient_type: str | None = None
    consult_type: str | None = None
    timezone: str | None = None
    preferred_date1: str | None = None
    preferred_date2: str | None = None
    time_window: str | None = None

    # Clinical intake (international enquiry / teleconsultation)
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

    # Report upload form
    report_reference: str | None = None
    notes: str | None = None

    # Attached report files (uploaded separately, straight from the visitor's browser, with the
    # one-time pass below). Only a hash of the pass is stored.
    files_expected: int = 0
    files: list[WebEnquiryFile] = []
    upload_ticket_hash: str | None = None
    upload_ticket_expires_at: datetime | None = None

    # Consent ticks exactly as the patient gave them, and when.
    consents: dict[str, bool] = {}
    consent_at: datetime

    # HMAC of the visitor's IP (never the raw IP) — used only for the per-IP rate limit.
    ip_hash: str | None = None

    person_id: str
    person_created: bool  # True when this submission created the Person
    call_decision: WebEnquiryCallDecision
    call_schedule_id: str | None = None

    class Settings(TimestampedDocument.Settings):
        name = "web_enquiries"
        indexes = [
            pymongo.IndexModel([("reference", pymongo.ASCENDING)], unique=True),
            pymongo.IndexModel([("request_id", pymongo.ASCENDING)], unique=True),
            pymongo.IndexModel([("created_at", pymongo.DESCENDING)]),
            pymongo.IndexModel([("phone_number", pymongo.ASCENDING), ("created_at", pymongo.DESCENDING)]),
            pymongo.IndexModel([("ip_hash", pymongo.ASCENDING), ("created_at", pymongo.DESCENDING)]),
            pymongo.IndexModel([("call_schedule_id", pymongo.ASCENDING)], sparse=True),
            pymongo.IndexModel([("upload_ticket_hash", pymongo.ASCENDING)], sparse=True),
        ]
