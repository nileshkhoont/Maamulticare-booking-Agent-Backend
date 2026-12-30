from datetime import datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.api.deps import get_current_admin, get_page_params
from app.core.constants import CallOutcome, CallStatus, CallType, VoiceProvider
from app.core.exceptions import NotFoundError
from app.integrations.sarvam.apps import app_id_for_call
from app.integrations.sarvam.client import sarvam_client
from app.models.admin import Admin
from app.models.call import Call
from app.models.person import Person
from app.repositories.call_repository import call_repository
from app.repositories.call_schedule_repository import call_schedule_repository
from app.repositories.person_repository import person_repository
from app.schemas.call import CallOut
from app.schemas.common import Page, PageParams
from app.utils.pagination import build_page

router = APIRouter(prefix="/calls", tags=["calls"])


def _to_out(call: Call, person: Person | None = None) -> CallOut:
    return CallOut(
        id=str(call.id),
        call_schedule_id=call.call_schedule_id,
        person_id=call.person_id,
        person_full_name=person.full_name if person else None,
        person_phone_number=person.phone_number if person else None,
        person_current_location=person.current_location if person else None,
        appointment_id=call.appointment_id,
        call_type=call.call_type,
        direction=call.direction,
        call_status=call.call_status,
        start_time=call.start_time,
        end_time=call.end_time,
        duration_seconds=call.duration_seconds,
        transcript=call.transcript,
        transcript_summary=call.transcript_summary,
        recording_url=call.recording_url,
        provider=call.provider,
        provider_call_id=call.provider_call_id,
        provider_conversation_id=call.provider_conversation_id,
        outcome=call.outcome,
        is_emergency=bool(call.is_emergency),
        created_at=call.created_at,
    )


@router.get("", response_model=Page[CallOut])
async def list_calls(
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    call_type: CallType | None = Query(default=None),
    call_status: CallStatus | None = Query(default=None),
    outcome: CallOutcome | None = Query(default=None),
    is_emergency: bool | None = Query(default=None),
    location: str | None = Query(default=None, description="Filter by person location"),
    person_id: str | None = Query(default=None),
    q: str | None = Query(default=None, description="Search by person name, phone number or location"),
    page: PageParams = Depends(get_page_params),
    _: Admin = Depends(get_current_admin),
) -> Page[CallOut]:
    """Admin Call Management: date-wise list with type/status/outcome filters (PDF §2.2)."""
    person_ids: list[str] | None = None
    if q:
        person_ids = await person_repository.find_ids_matching(q, include_location=True)
        if not person_ids:
            return build_page([], 0, page)
    if location and location.strip():
        location_ids = await person_repository.find_ids_matching_location(location.strip())
        if not location_ids:
            return build_page([], 0, page)
        if person_ids is None:
            person_ids = location_ids
        else:
            location_id_set = set(location_ids)
            person_ids = [pid for pid in person_ids if pid in location_id_set]
            if not person_ids:
                return build_page([], 0, page)

    items, total = await call_repository.list_filtered(
        page,
        date_from=date_from,
        date_to=date_to,
        call_type=call_type,
        call_status=call_status,
        outcome=outcome,
        is_emergency=is_emergency,
        person_id=person_id,
        person_ids=person_ids,
    )
    persons = await person_repository.get_many_by_ids({c.person_id for c in items})
    return build_page([_to_out(c, persons.get(c.person_id)) for c in items], total, page)


@router.get("/{call_id}", response_model=CallOut)
async def get_call(call_id: str, _: Admin = Depends(get_current_admin)) -> CallOut:
    call = await call_repository.get_by_id(call_id)
    if call is None:
        raise NotFoundError("Call not found")
    person = await person_repository.get_by_id(call.person_id)
    return _to_out(call, person)


@router.get("/{call_id}/recording")
async def get_call_recording(call_id: str, _: Admin = Depends(get_current_admin)) -> StreamingResponse:
    """Streams a Sarvam call's recording (WAV) from Sarvam, using our API key — nothing is public
    and nothing expires (plan D7). Old Edesy calls have no recording here: the frontend plays their
    stored recording_url instead. 404 when the call has no recording."""
    call = await call_repository.get_by_id(call_id)
    if call is None:
        raise NotFoundError("Call not found")
    if call.provider != VoiceProvider.sarvam or not call.provider_conversation_id:
        raise NotFoundError("No recording available for this call")

    schedule = await call_schedule_repository.get_by_id(call.call_schedule_id) if call.call_schedule_id else None
    app_id = app_id_for_call(call.call_type, schedule.call_purpose if schedule else None)
    if not app_id:
        raise NotFoundError("No recording available for this call")

    stream = await sarvam_client.open_recording(app_id, call.provider_conversation_id)
    if stream is None:
        raise NotFoundError("No recording available for this call")
    return StreamingResponse(
        stream.chunks(),
        media_type=stream.media_type,
        headers={"Cache-Control": "private, no-store"},
        background=BackgroundTask(stream.aclose),
    )
