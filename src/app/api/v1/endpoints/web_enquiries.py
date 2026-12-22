import re
from datetime import datetime

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from app.api.deps import get_current_admin, get_page_params
from app.core.config import settings
from app.core.constants import WebEnquiryFormType
from app.core.exceptions import AppError, NotFoundError
from app.core.web_enquiry_auth import verify_web_signature
from app.models.admin import Admin
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.repositories.call_schedule_repository import call_schedule_repository
from app.repositories.person_repository import person_repository
from app.schemas.common import Page, PageParams
from app.schemas.web_enquiry import WebEnquiryAccepted, WebEnquiryCreate, WebEnquiryOut
from app.services.web_enquiry_file_service import PREVIEWABLE, file_path, web_enquiry_file_service
from app.services.web_enquiry_service import web_enquiry_service
from app.utils.datetime_utils import ensure_utc
from app.utils.pagination import build_page

# A real form body is a few KB; anything far bigger is not a form submission.
MAX_BODY_BYTES = 32 * 1024

# ---------------------------------------------------------------------------------------------
# PUBLIC: called only by the website's own server, authenticated by HMAC signature (not by the
# admin JWT). The signing secret exists only on that server and in our .env, so a browser can never
# produce a valid request. It can do exactly one thing — save a form — and returns only a reference.
# ---------------------------------------------------------------------------------------------
public_router = APIRouter(prefix="/public/web-enquiries", tags=["public"])


@public_router.post("", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def submit_web_enquiry(
    request: Request,
    x_web_timestamp: str | None = Header(default=None),
    x_web_signature: str | None = Header(default=None),
):
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Too large")

    verify_web_signature(raw, x_web_timestamp, x_web_signature)

    try:
        payload = WebEnquiryCreate.model_validate_json(raw)
    except ValidationError as exc:
        # Field locations and messages only — never echo the submitted values back.
        errors = [
            {"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]}
            for e in exc.errors(include_input=False, include_url=False)
        ]
        return JSONResponse(status_code=422, content={"detail": "Invalid form data", "errors": errors})

    enquiry, upload_ticket = await web_enquiry_service.submit(payload)
    return WebEnquiryAccepted(
        reference=enquiry.reference,
        upload_ticket=upload_ticket,
        upload_expires_at=enquiry.upload_ticket_expires_at if upload_ticket else None,
    )


def _upload_cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin")
    if origin and origin in settings.web_enquiry_upload_origins:
        return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
    return {}


@public_router.post("/uploads", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def upload_web_enquiry_file(request: Request):
    """One report file, sent straight from the visitor's browser (a plain multipart form, so the
    browser sends no CORS preflight) with the one-time pass returned when the enquiry was saved.
    Fields: `ticket` and `file`. Browsers from any origin other than the website's are refused.
    """
    cors = _upload_cors_headers(request)

    def fail(code: int, detail: str) -> JSONResponse:
        return JSONResponse(status_code=code, content={"detail": detail}, headers=cors)

    if request.headers.get("origin") and not cors:
        return fail(status.HTTP_403_FORBIDDEN, "Forbidden")
    declared = request.headers.get("content-length")
    # Leave room for the multipart framing around the file itself.
    if declared and declared.isdigit() and int(declared) > settings.web_enquiry_max_file_bytes + 64 * 1024:
        return fail(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File too large")

    try:
        form = await request.form(max_files=1, max_fields=2)
    except Exception:
        return fail(status.HTTP_400_BAD_REQUEST, "Invalid upload")
    try:
        ticket = form.get("ticket")
        upload = form.get("file")
        if not isinstance(ticket, str) or not ticket or len(ticket) > 100 or not isinstance(upload, UploadFile):
            return fail(status.HTTP_400_BAD_REQUEST, "Invalid upload")
        try:
            record = await web_enquiry_file_service.save(ticket, upload)
        except AppError as exc:
            return fail(exc.status_code, exc.message)
        return JSONResponse(status_code=201, content={"success": True, "file_id": record.id}, headers=cors)
    finally:
        await form.close()


# ---------------------------------------------------------------------------------------------
# ADMIN: read-only views for the admin dashboard's "Web Enquiries" page.
# ---------------------------------------------------------------------------------------------
router = APIRouter(prefix="/web-enquiries", tags=["web_enquiries"])


def _to_out(
    enquiry: WebEnquiry, schedule: CallSchedule | None, person: Person | None = None
) -> WebEnquiryOut:
    return WebEnquiryOut(
        **enquiry.model_dump(
            exclude={
                "id",
                "request_id",
                "ip_hash",
                "upload_ticket_hash",
                "upload_ticket_expires_at",
                "is_deleted",
                "deleted_at",
                "updated_at",
            }
        ),
        id=str(enquiry.id),
        person_city=person.address.city if person and person.address else None,
        call_status=schedule.status if schedule else None,
        call_scheduled_at=schedule.scheduled_at if schedule else None,
    )


@router.get("", response_model=Page[WebEnquiryOut])
async def list_web_enquiries(
    q: str | None = Query(
        default=None, max_length=100, description="Search by name, phone number, or city"
    ),
    form_type: WebEnquiryFormType | None = Query(default=None),
    date_from: datetime | None = Query(default=None, description="created_at >= (inclusive)"),
    date_to: datetime | None = Query(default=None, description="created_at <= (inclusive)"),
    page: PageParams = Depends(get_page_params),
    _: Admin = Depends(get_current_admin),
) -> Page[WebEnquiryOut]:
    conditions: list = [WebEnquiry.is_deleted == False]  # noqa: E712
    if q:
        cleaned_q = q.strip()
        escaped = re.escape(cleaned_q)
        or_clauses: list[dict] = [
            {"full_name": {"$regex": escaped, "$options": "i"}},
            {"phone_number": {"$regex": escaped}},
            {"location": {"$regex": escaped, "$options": "i"}},
            {"country": {"$regex": escaped, "$options": "i"}},
        ]
        matching_person_ids = await person_repository.find_ids_matching(cleaned_q)
        if matching_person_ids:
            or_clauses.append({"person_id": {"$in": matching_person_ids}})
        conditions.append({"$or": or_clauses})
    if form_type:
        conditions.append(WebEnquiry.form_type == form_type)
    if date_from or date_to:
        range_query: dict = {}
        if date_from:
            range_query["$gte"] = ensure_utc(date_from)
        if date_to:
            range_query["$lte"] = ensure_utc(date_to)
        conditions.append({"created_at": range_query})

    query = WebEnquiry.find(*conditions)
    total = await query.count()
    items = await query.sort(-WebEnquiry.created_at).skip(page.skip).limit(page.page_size).to_list()

    schedule_ids = {e.call_schedule_id for e in items if e.call_schedule_id}
    schedules = {sid: await call_schedule_repository.get_by_id(sid) for sid in schedule_ids}
    persons = await person_repository.get_many_by_ids({e.person_id for e in items})
    return build_page(
        [_to_out(e, schedules.get(e.call_schedule_id or ""), persons.get(e.person_id)) for e in items],
        total,
        page,
    )


@router.get("/{enquiry_id}", response_model=WebEnquiryOut)
async def get_web_enquiry(enquiry_id: str, _: Admin = Depends(get_current_admin)) -> WebEnquiryOut:
    enquiry = await WebEnquiry.get(enquiry_id) if PydanticObjectId.is_valid(enquiry_id) else None
    if enquiry is None or enquiry.is_deleted:
        raise NotFoundError("Web enquiry not found")
    schedule = await call_schedule_repository.get_by_id(enquiry.call_schedule_id) if enquiry.call_schedule_id else None
    person = await person_repository.get_by_id(enquiry.person_id)
    return _to_out(enquiry, schedule, person)


@router.get("/{enquiry_id}/files/{file_id}")
async def download_web_enquiry_file(
    enquiry_id: str,
    file_id: str,
    download: bool = Query(default=False, description="Force a download instead of showing it"),
    _: Admin = Depends(get_current_admin),
) -> FileResponse:
    """Admin-only: the one way to read a stored report file."""
    enquiry = await WebEnquiry.get(enquiry_id) if PydanticObjectId.is_valid(enquiry_id) else None
    stored = next((f for f in enquiry.files if f.id == file_id), None) if enquiry and not enquiry.is_deleted else None
    if enquiry is None or stored is None:
        raise NotFoundError("File not found")
    path = file_path(enquiry, stored)
    if not path.is_file():
        raise NotFoundError("File not found")
    inline = stored.content_type in PREVIEWABLE and not download
    return FileResponse(
        path,
        media_type=stored.content_type,
        filename=stored.original_name,
        content_disposition_type="inline" if inline else "attachment",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )
