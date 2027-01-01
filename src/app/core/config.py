from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    port: int = 5000
    environment: str = "development"
    # Our own app logs at this level; noisy third-party libraries (pymongo, httpx, the --reload
    # file watcher, etc.) are always capped at WARNING regardless of this — see core/logging.py.
    log_level: str = "INFO"
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    # Dev-only: lets the frontend be reached from another device on the same LAN (e.g. testing
    # on a phone via http://192.168.x.x:3000) without hardcoding that machine's IP into
    # cors_origins above — which would break again the next time DHCP hands out a different one.
    # Matches http://<private-network IP>:<any port> only; never applied outside development
    # (see register_middleware in core/middleware.py), so production CORS stays the explicit
    # cors_origins list above.
    cors_origin_regex_dev: str = (
        r"^http://(localhost|127\.0\.0\.1"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}):\d+$"
    )
    # Publicly reachable base URL for THIS backend — Sarvam's servers call agent_tools/webhooks
    # endpoints here, so in any real deployment this must be a public HTTPS URL, not localhost.
    public_base_url: str = "http://localhost:5000"

    # MongoDB
    mongodb_uri: str
    mongodb_db_name: str = "ai_calling_agent"

    # Admin JWT auth
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_minutes: int = 60 * 24 * 7

    # Sarvam Samvaad voice agents (apps.sarvam.ai). The org and workspace ids are in the Sarvam
    # dashboard URL / Settings. The API key is sent as X-API-Key and never leaves this backend.
    sarvam_base_url: str = "https://apps.sarvam.ai/api"
    sarvam_org_id: str | None = None
    sarvam_workspace_id: str | None = None
    sarvam_api_key: str | None = None
    # The phone connection outbound calls are placed through, and the number patients see.
    sarvam_connection_id: str | None = None
    sarvam_agent_phone_number: str | None = None
    # One Sarvam agent ("app") per flow, each with the committed version calls must use.
    # Main: admin-scheduled and callback calls (and inbound). Web enquiry: never falls back to the
    # main agent — web enquiry calls are skipped when unset. Day-before / morning: reminder calls.
    sarvam_main_app_id: str | None = None
    sarvam_main_app_version: int | None = None
    sarvam_web_enquiry_app_id: str | None = None
    sarvam_web_enquiry_app_version: int | None = None
    sarvam_day_before_app_id: str | None = None
    sarvam_day_before_app_version: int | None = None
    sarvam_morning_app_id: str | None = None
    sarvam_morning_app_version: int | None = None
    # Inbound (deployment) webhooks: Sarvam's own signing secret, including the "whsec_" prefix.
    sarvam_inbound_webhook_signing_secret: str | None = None
    # Outbound webhooks are unsigned by Sarvam, so each call's webhook URL carries a token we make
    # with this secret of our own (integrations/sarvam/webhook_security.py).
    sarvam_outbound_webhook_token_secret: str | None = None

    @field_validator(
        "sarvam_main_app_version",
        "sarvam_web_enquiry_app_version",
        "sarvam_day_before_app_version",
        "sarvam_morning_app_version",
        mode="before",
    )
    @classmethod
    def _blank_version_is_unset(cls, value):
        # An empty "SARVAM_..._APP_VERSION=" line in .env means "not configured", not an error.
        return None if isinstance(value, str) and not value.strip() else value

    # Shared secret the voice agent's tool calls (agent_tools) must present (not an admin JWT)
    agent_tool_secret: str

    # Public website (drplasma.in) -> backend form submissions. The website's SERVER (never the
    # visitor's browser) signs each request with HMAC-SHA256 over "<timestamp>.<raw body>" using this
    # secret (see core/web_enquiry_auth.py). Unset = the endpoint is disabled (503). The optional
    # "previous" secret is also accepted, so the secret can be rotated without downtime.
    web_enquiry_signing_secret: str | None = None
    web_enquiry_signing_secret_previous: str | None = None
    # Requests whose timestamp is further than this from our clock are rejected (replay protection).
    web_enquiry_max_clock_skew_seconds: int = 300
    # The automatic AI call is placed this many minutes after the form is submitted.
    web_enquiry_call_delay_minutes: int = 5
    # Abuse limits, counted from saved enquiries (no Redis needed).
    web_enquiry_max_per_phone_per_day: int = 3
    web_enquiry_max_per_ip_per_hour: int = 10
    # Report files patients attach to a website form. Stored on disk in this PRIVATE folder (never
    # served by any web server — only admins can download them, through the API). In Docker this is
    # a named volume so files survive rebuilds (see docker-compose.yml).
    web_enquiry_files_dir: str = "storage/web-enquiry-files"
    web_enquiry_max_file_bytes: int = 25 * 1024 * 1024
    web_enquiry_max_files: int = 5
    # How long the one-time upload pass returned with a saved enquiry stays valid.
    web_enquiry_upload_ticket_minutes: int = 30
    # Website origins whose visitors' browsers may upload files directly to the API (JSON list),
    # e.g. ["https://drplasma.in","https://www.drplasma.in"]. Only the upload endpoint uses this.
    web_enquiry_upload_origins: list[str] = []

    # Celery / Redis
    redis_url: str = "redis://127.0.0.1:6379/0"
    celery_broker_url: str = "redis://127.0.0.1:6379/0"
    celery_result_backend: str = "redis://127.0.0.1:6379/1"

    # call_schedules queue worker
    outbound_call_poll_interval_seconds: int = 30
    # Auto-retry for admin-scheduled, callback-request and website-enquiry calls that don't
    # connect: total calls placed (first call + retries), and the wait before each retry.
    # Set via SCHEDULED_CALL_RETRY_MAX_ATTEMPTS / SCHEDULED_CALL_RETRY_GAP_MINUTES in .env — the
    # values here are only a fallback if those lines are missing. Reminder calls keep their own
    # reminder_* retry settings below.
    scheduled_call_retry_max_attempts: int = 3
    scheduled_call_retry_gap_minutes: int = 5
    # Backup for a lost webhook: a periodic check looks up, in Sarvam's attempts list, every call
    # still in progress after CALL_STATUS_CHECK_AFTER_MINUTES, every
    # CALL_STATUS_CHECK_INTERVAL_SECONDS — see workers/tasks/call_status_check_task.py. Values here
    # are only a fallback for .env.
    call_status_check_interval_seconds: int = 60
    call_status_check_after_minutes: int = 2

    # Appointment confirmation & reminder calls
    reminders_enabled: bool = False
    reminder_batch_size: int = 3
    reminder_batch_gap_minutes: int = 5
    reminder_max_concurrent_calls: int = 3
    reminder_call_max_duration_minutes: int = 10
    reminder_day_before_start: str = "20:00"
    reminder_day_before_end: str = "21:00"
    reminder_morning_start: str = "09:00"
    reminder_morning_end: str = "13:00"
    reminder_morning_cutoff_minutes: int = 20
    reminder_retry_gap_minutes: int = 30
    reminder_max_attempts: int = 2
    reminder_planner_interval_seconds: float = 60.0
    reminder_dispatch_interval_seconds: float = 30.0

    # Dev-only fallback: runs the same outbound-dispatch/stuck-sweep logic on a timer inside the
    # API process itself, instead of via Celery+Redis. OFF by default — Celery+Redis (workers/) is
    # the documented, production-intended path; this exists purely so the queue still works when
    # Redis isn't available (e.g. local Windows dev without Docker/WSL set up).
    enable_inprocess_scheduler: bool = False

    # Google Calendar — a one-way, OUTBOUND-ONLY mirror of appointments onto a single dedicated
    # calendar, purely for the doctor's own visibility (see services/google_calendar_sync_service.py).
    # Patients can NEVER book/reschedule/cancel through Google Calendar directly — only via the
    # Sarvam AI phone system above. There is no inbound sync, no webhooks, and no "watch" channel
    # subscriptions of any kind.
    #
    # Auth is a Google Cloud SERVICE ACCOUNT (not OAuth), granted access via plain calendar sharing
    # — confirmed to work with a 100% free personal Gmail account; no Google Workspace and no
    # domain-wide delegation needed (that's a separate, Workspace-only mechanism this integration
    # does not use). Setup: create a GCP project -> enable the Calendar API -> create a Service
    # Account -> download its JSON key -> in the doctor's own Gmail, create a NEW secondary
    # calendar (Settings -> "Create new calendar", NOT the primary one) -> share that calendar
    # with the service account's own email (the JSON key's "client_email" field), permission
    # "Make changes to events".
    google_service_account_json: str | None = None
    # The dedicated secondary calendar's own ID (NOT the doctor's "primary" calendar) — found on
    # its own Settings page under "Integrate calendar", looks like
    # "xxxxxxxxxxxxxxxxxxxxxxxxxxxx@group.calendar.google.com".
    google_calendar_id: str | None = None
    # Plain text shown in each event's `location` field (e.g. the hospital's physical address).
    # Optional — a single free-text string, with no "kind" concept to configure (unlike a
    # multi-location-type scheduling product), since Calendar's `location` field is just text.
    google_calendar_event_location: str | None = None
    # Fallback event duration when Appointment.duration_minutes wasn't specified at booking time
    # — the event's end time becomes start + this many minutes.
    google_calendar_default_event_duration_minutes: int = 30
    # How often workers/tasks/google_calendar_push_task.py's sweep looks for Appointments with
    # google_calendar_sync_status=pending to push — mirrors outbound_call_poll_interval_seconds's
    # role for the (unrelated) outbound-call queue. Poll-based, not fired inline from
    # book/reschedule/cancel, matching this codebase's existing convention of never calling an
    # external integration synchronously from an admin-facing request.
    google_calendar_push_poll_interval_seconds: int = 30

    # Meta WhatsApp Business Platform — a second, independent one-way OUTBOUND notification
    # channel: patients get an automatic WhatsApp message on book/reschedule/cancel (see
    # services/whatsapp_notification_service.py). Separate concern from Google Calendar above
    # (that one's for the doctor's own visibility; this one messages the patient themselves) but
    # the same architecture — poll-based via Celery, never fired inline. Inbound replies from
    # patients are acknowledged (200) and logged, never acted on — this is not a chatbot.
    #
    # Setup: create/use a Meta Business Portfolio at business.facebook.com -> create an App at
    # developers.facebook.com/apps, add the WhatsApp product -> WhatsApp > API Setup gives the
    # phone number ID -> Business Settings > Users > System Users: create one, assign the WhatsApp
    # Business Account with Full Control, generate a non-expiring token with
    # whatsapp_business_messaging + whatsapp_business_management permissions -> App Dashboard >
    # Settings > Basic has the App Secret -> WhatsApp > Configuration > Webhook: set the callback
    # URL to <public_base_url>/api/v1/webhooks/whatsapp and a verify token of your own choosing,
    # then subscribe to the "messages" field -> create 3 Utility-category message templates
    # (appointment_booked_v1, appointment_rescheduled_v1, appointment_cancelled_v1) in WhatsApp
    # Manager and wait for APPROVED status.
    meta_whatsapp_access_token: str | None = None
    meta_whatsapp_phone_number_id: str | None = None
    # Verifies the X-Hub-Signature-256 header on every inbound webhook POST (see
    # core/webhook_security.py::verify_meta_signature) — never trust an unsigned/mis-signed
    # delivery, since this endpoint is public and unauthenticated by design (Meta has no
    # concept of a bearer token for webhook delivery).
    meta_whatsapp_app_secret: str | None = None
    # A string YOU choose (not issued by Meta) — entered in both this setting and in the
    # Dashboard's webhook config, compared verbatim during the one-time GET verification
    # handshake. Not a secret in the cryptographic sense (it's only ever used over a GET query
    # param during setup), but still worth keeping unguessable.
    meta_whatsapp_webhook_verify_token: str | None = None
    # Must exactly match the language the 3 templates above were approved in.
    meta_whatsapp_template_language_code: str = "en_US"
    # Kill switch — set false to pause all outbound WhatsApp sends without a redeploy. The push
    # sweep just logs a warning and does nothing while this is false, same early-exit shape as
    # Google Calendar's push task when GOOGLE_CALENDAR_ID is unset.
    meta_whatsapp_notifications_enabled: bool = True
    # How often workers/tasks/whatsapp_push_task.py's sweep looks for Appointments with
    # whatsapp_notification_status=pending to send.
    meta_whatsapp_push_poll_interval_seconds: int = 30

    # Which service sends the patient's WhatsApp notifications. "meta" uses the META_WHATSAPP_*
    # settings above; "interakt" uses the INTERAKT_* settings below. The kill switch and poll
    # interval above apply to both.
    whatsapp_provider: Literal["meta", "interakt"] = "meta"
    # Interakt > Settings > Developer Settings. Interakt labels the API key "Secret Key".
    interakt_api_key: str | None = None
    # The secret entered under "Configure Webhook" in Interakt, used to verify the
    # Interakt-Signature header on POST /api/v1/webhooks/interakt.
    interakt_webhook_secret: str | None = None
    # Must match the language the Interakt templates were approved in.
    interakt_template_language_code: str = "en"

    # WhatsApp question-and-answer chatbot (services/chatbot_service.py). Off by default.
    chatbot_enabled: bool = False
    # Key for Sarvam's text chat API (dashboard.sarvam.ai), not the Samvaad voice agent key.
    sarvam_chat_api_key: str | None = None
    chatbot_model: str = "sarvam-105b-conversations"

    @property
    def whatsapp_credentials_present(self) -> bool:
        """True when the selected provider has the settings it needs to send."""
        if self.whatsapp_provider == "interakt":
            return bool(self.interakt_api_key)
        return bool(self.meta_whatsapp_access_token and self.meta_whatsapp_phone_number_id)

    @property
    def whatsapp_configured(self) -> bool:
        """True once WhatsApp notifications are both enabled and have the two settings the push
        sweep actually needs to send anything (see workers/tasks/whatsapp_push_task.py's own
        early-exit guard, which checks the same thing). Used by appointment_service.py to decide
        whether to queue a pending notification at all — deliberately NOT queuing one while this
        is false means no backlog accumulates during an unconfigured window, so there's nothing
        to send a flood of stale confirmations for once you do configure it.
        """
        return self.meta_whatsapp_notifications_enabled and self.whatsapp_credentials_present


settings = Settings()
