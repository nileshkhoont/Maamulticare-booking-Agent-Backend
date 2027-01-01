from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response, status
from pydantic import ValidationError

from app.core.config import settings
from app.core.logging import get_logger
from app.core.webhook_security import verify_interakt_signature, verify_meta_signature
from app.integrations.sarvam.schemas import InboundWebhookPayload, OutboundWebhookPayload
from app.integrations.sarvam.webhook_security import verify_inbound_signature, verify_outbound_token
from app.repositories.call_schedule_repository import call_schedule_repository
from app.schemas.common import Message
from app.services.chatbot_service import chatbot_service
from app.services.sarvam_call_service import sarvam_call_service
from app.services.whatsapp_notification_service import whatsapp_notification_service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = get_logger(__name__)


def _attempt_number(payload: OutboundWebhookPayload) -> int | None:
    metadata = (payload.webhook_config.metadata if payload.webhook_config else None) or {}
    try:
        return int(metadata.get("attempt_number"))
    except (TypeError, ValueError):
        return None


@router.post("/sarvam/outbound", response_model=Message)
async def sarvam_outbound_webhook(
    request: Request,
    s: str | None = Query(default=None, description="call_schedules id"),
    t: str | None = Query(default=None, description="our token for this schedule + attempt"),
) -> Message:
    """Sarvam's after-call webhook for an Instant Outbound call — one per attempt, connected or
    not. Sarvam does not sign these, so the URL we gave it for this call carries our own token
    (integrations/sarvam/webhook_security.py); the attempt number it was issued for comes back in
    webhook_config.metadata. A shape we can't read is logged and still answered 200, so a format
    change shows up in our logs rather than as failed deliveries on Sarvam's side.
    """
    raw_body = await request.body()
    try:
        payload = OutboundWebhookPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        logger.warning("sarvam_outbound_webhook_unreadable", error=str(exc)[:1000])
        if not s or not t:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook credentials") from exc
        return Message(detail="ok")

    attempt_number = _attempt_number(payload)
    if not verify_outbound_token(s, attempt_number, t):
        logger.warning("sarvam_outbound_webhook_unauthorized", schedule_id=s)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook credentials")

    schedule = await call_schedule_repository.get_by_id(s or "")
    if schedule is None:
        logger.error("sarvam_outbound_webhook_schedule_missing", schedule_id=s, attempt_id=payload.attempt_id)
        return Message(detail="ok")

    assert attempt_number is not None
    await sarvam_call_service.handle_outbound(payload, schedule, attempt_number)
    return Message(detail="ok")


@router.post("/sarvam/inbound", response_model=Message)
async def sarvam_inbound_webhook(request: Request) -> Message:
    """Sarvam's after-call webhook for an inbound call (the main agent's deployment, configured
    with a saved webhook so every delivery is signed — Sarvam-Signature / Sarvam-Timestamp)."""
    raw_body = await request.body()
    if not verify_inbound_signature(
        raw_body, request.headers.get("Sarvam-Signature"), request.headers.get("Sarvam-Timestamp")
    ):
        logger.warning("sarvam_inbound_webhook_unauthorized")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = InboundWebhookPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        logger.warning("sarvam_inbound_webhook_unreadable", error=str(exc)[:1000], body=raw_body[:2000])
        return Message(detail="ok")

    await sarvam_call_service.handle_inbound(payload)
    return Message(detail="ok")


@router.get("/whatsapp")
async def whatsapp_webhook_verify(request: Request) -> Response:
    """Meta's one-time GET verification handshake (App Dashboard > WhatsApp > Configuration >
    Webhook > Verify and Save): echo back `hub.challenge` as plain text if `hub.mode` is
    "subscribe" and `hub.verify_token` matches our own configured value, else reject.
    """
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if (
        mode == "subscribe"
        and token is not None
        and settings.meta_whatsapp_webhook_verify_token is not None
        and token == settings.meta_whatsapp_webhook_verify_token
        and challenge is not None
    ):
        return Response(content=challenge, media_type="text/plain")

    logger.warning("whatsapp_webhook_verify_rejected", mode=mode)
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Verification failed")


@router.post("/whatsapp", response_model=Message)
async def whatsapp_webhook(request: Request) -> Message:
    """Receives Meta's WhatsApp webhook deliveries — in practice, only message status updates
    (sent/delivered/read/failed) for messages this system sent, since the single `messages` field
    subscription carries both those and inbound patient replies. Inbound replies (a `messages[]`
    entry) are deliberately logged and ignored — this is a one-way, OUTBOUND-ONLY notification
    channel, not a chatbot; any real reply belongs in the clinic's own WhatsApp Business app, not
    in this system. See services/whatsapp_notification_service.py's module docstring.

    On anything we can't parse, we log and still return 200 — Meta disables/backs off a webhook
    URL that looks like it's failing deliveries, and a shape drift here must show up in our own
    logs instead.
    """
    raw_body = await request.body()

    if not verify_meta_signature(raw_body, request.headers.get("X-Hub-Signature-256")):
        logger.warning("whatsapp_webhook_unauthorized")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except ValueError:
        logger.warning("whatsapp_webhook_invalid_json", body=raw_body[:2000])
        return Message(detail="ok")

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            for message in value.get("messages", []):
                # Deliberately not processed — see this function's docstring.
                logger.info("whatsapp_inbound_message_ignored", from_=message.get("from"))

            for status_event in value.get("statuses", []):
                message_id = status_event.get("id")
                event_status = status_event.get("status")
                if not message_id or not event_status:
                    logger.warning("whatsapp_status_event_malformed", status_event=status_event)
                    continue
                error_detail = None
                errors = status_event.get("errors") or []
                if errors:
                    error_detail = errors[0].get("title") or errors[0].get("message")
                await whatsapp_notification_service.process_status_webhook_event(
                    message_id=message_id, new_status=event_status, error_detail=error_detail
                )

    return Message(detail="ok")


_INTERAKT_STATUS_EVENTS = {
    "message_api_sent": "sent",
    "message_api_delivered": "delivered",
    "message_api_read": "read",
    "message_api_failed": "failed",
}


def _queue_chatbot_reply(payload: dict, background_tasks: BackgroundTasks) -> None:
    """Answered after the response is sent: Interakt expects its 200 within 3 seconds. Only a
    patient's own text message is answered; photos, voice notes and our own messages are not.
    """
    try:
        data = payload["data"]
        message = data["message"]
        if message["chat_message_type"] != "CustomerMessage" or message["message_content_type"] != "Text":
            return
        phone_number = data["customer"]["channel_phone_number"]
        message_id = message["id"]
        text = message["message"]
    except (KeyError, TypeError):
        logger.warning("interakt_incoming_message_unreadable")
        return
    if all(isinstance(value, str) and value.strip() for value in (phone_number, message_id, text)):
        background_tasks.add_task(chatbot_service.handle_incoming, phone_number, message_id, text)


@router.post("/interakt", response_model=Message)
async def interakt_webhook(request: Request, background_tasks: BackgroundTasks) -> Message:
    """Receives Interakt's webhook deliveries: the delivery status of messages sent through
    Interakt's API, and patients' messages for the chatbot (see services/chatbot_service.py).
    Other events are ignored. Patients' messages also still appear in the Interakt inbox. As with Meta above, anything we can't read is logged
    and still answered 200, because Interakt disables a webhook that keeps failing.
    """
    raw_body = await request.body()

    if not verify_interakt_signature(raw_body, request.headers.get("Interakt-Signature")):
        logger.warning("interakt_webhook_unauthorized")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = await request.json()
        if payload.get("type") == "message_received":
            _queue_chatbot_reply(payload, background_tasks)
            return Message(detail="ok")
        event_status = _INTERAKT_STATUS_EVENTS.get(payload.get("type"))
        if event_status is None:
            return Message(detail="ok")
        message = payload["data"]["message"]
        message_id = message["id"]
        error_detail = message.get("channel_failure_reason")
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.warning("interakt_webhook_unreadable", body=raw_body[:2000])
        return Message(detail="ok")

    if not isinstance(message_id, str) or not message_id:
        logger.warning("interakt_webhook_unreadable", body=raw_body[:2000])
        return Message(detail="ok")

    await whatsapp_notification_service.process_status_webhook_event(
        message_id=message_id,
        new_status=event_status,
        error_detail=str(error_detail) if error_detail else None,
    )
    return Message(detail="ok")
