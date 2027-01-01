from enum import Enum


class AdminRole(str, Enum):
    super_admin = "super_admin"
    admin = "admin"
    viewer = "viewer"


class AppointmentStatus(str, Enum):
    booked = "booked"
    rescheduled = "rescheduled"
    confirmed = "confirmed"
    cancelled = "cancelled"
    completed = "completed"
    no_show = "no_show"


class BookingSource(str, Enum):
    whatsapp_chat = "whatsapp_chat"
    inbound_call = "inbound_call"
    admin_scheduled_call = "admin_scheduled_call"
    # Booked by the agent during the automatic call placed after a website form submission.
    web_enquiry_call = "web_enquiry_call"


class GoogleCalendarSyncStatus(str, Enum):
    """Queue state for pushing an app-initiated Appointment to Google Calendar — consumed by
    workers/tasks/google_calendar_push_task.py's sweep, not by the admin-facing
    book/reschedule/cancel request itself (which must stay fast and not block on Google's
    latency/retries). This is a one-way, outbound-only mirror — there is no inbound direction at
    all, so no "permanently_failed" state is needed: unlike a service with Event-Type-style slot
    reservations, Google Calendar has no concept of a time being "already taken" — calendars
    natively allow overlapping events, so that whole failure class doesn't exist here.
    """

    pending = "pending"  # needs a push (or a deletion push) to Google Calendar
    syncing = "syncing"  # claimed by a sweep tick, push in flight
    synced = "synced"  # local state matches Google Calendar
    failed = "failed"  # last push attempt errored — see Appointment.google_calendar_sync_error
    not_applicable = "not_applicable"  # nothing to push (e.g. cancelled before ever reaching Google Calendar)


class WhatsAppNotificationType(str, Enum):
    """Which patient-facing WhatsApp template an Appointment row is queued to send — set once, at
    the exact moment appointment_service.py creates/mutates the row, never inferred later. See
    services/whatsapp_notification_service.py.
    """

    booked = "booked"
    rescheduled = "rescheduled"
    cancelled = "cancelled"


class WhatsAppNotificationStatus(str, Enum):
    """Queue state for sending an app-initiated Appointment's WhatsApp confirmation — consumed by
    workers/tasks/whatsapp_push_task.py's sweep, not by the admin-facing book/reschedule/cancel
    request itself. `sent`/`delivered`/`read` are populated opportunistically from Meta's own
    status webhook (see api/v1/endpoints/webhooks.py) — `sent` is set immediately after our own
    send call succeeds either way. Unlike GoogleCalendarSyncStatus, `failed` is not retried
    forever — see Appointment.whatsapp_notification_attempt_count and
    workers/tasks/whatsapp_reconciliation_task.py's MAX_WHATSAPP_SEND_ATTEMPTS, since a WhatsApp
    send failure is far more often permanent (invalid number, rejected template, outside
    messaging policy) than Google Calendar's typically-transient config errors.
    """

    pending = "pending"  # needs a send
    sending = "sending"  # claimed by a sweep tick, send in flight
    sent = "sent"  # our send call succeeded (Meta accepted the message)
    delivered = "delivered"  # Meta's status webhook confirmed delivery to the device
    read = "read"  # Meta's status webhook confirmed the patient read it
    failed = "failed"  # last send attempt errored — see Appointment.whatsapp_notification_error


class CallType(str, Enum):
    inbound = "inbound"
    outbound_admin_scheduled = "outbound_admin_scheduled"
    outbound_reminder = "outbound_reminder"
    outbound_web_enquiry = "outbound_web_enquiry"


class Direction(str, Enum):
    inbound = "inbound"
    outbound = "outbound"


class VoiceProvider(str, Enum):
    """The voice platform that handled a call: Edesy before the Sarvam switch, Sarvam after."""

    edesy = "edesy"
    sarvam = "sarvam"


class CallStatus(str, Enum):
    answered = "answered"
    missed = "missed"
    failed = "failed"
    # The person picked up and asked to be called later (disposition CALLBACK_SCHEDULED).
    busy = "busy"
    no_answer = "no_answer"
    # The phone line itself was busy (call status busy / disposition BUSY) — nobody was reached.
    line_busy = "line_busy"


class CallOutcome(str, Enum):
    """The call's outcome, from the agent's `disposition` output variable — see
    services/call_outcome_rules.py's DISPOSITION_TO_OUTCOME for the exact mapping. Calls migrated
    from Edesy keep the outcome they were stored with."""

    success = "success"
    not_interested = "not_interested"
    callback_requested = "callback_requested"
    no_decision = "no_decision"
    no_response = "no_response"
    no_answer = "no_answer"
    voicemail = "voicemail"
    busy = "busy"
    failed = "failed"
    call_time_limit = "call_time_limit"
    wrong_number = "wrong_number"
    do_not_call = "do_not_call"
    transferred = "transferred"
    other = "other"


class CallPurpose(str, Enum):
    admin_scheduled = "admin_scheduled"
    person_requested_callback = "person_requested_callback"
    appointment_reminder_day_before = "appointment_reminder_day_before"
    appointment_reminder_morning = "appointment_reminder_morning"
    # Automatic call placed a few minutes after a website form submission (see
    # services/web_enquiry_service.py). Dispatched by the regular outbound queue with the main agent.
    web_enquiry = "web_enquiry"


class WebEnquiryFormType(str, Enum):
    """The four forms on the public website (drplasma.in)."""

    contact = "contact"
    international_enquiry = "international_enquiry"
    teleconsult_booking = "teleconsult_booking"
    report_upload = "report_upload"


class WebEnquiryCallDecision(str, Enum):
    """What happened about the automatic AI call when the enquiry was saved."""

    scheduled = "scheduled"  # a new web_enquiry call was queued
    existing_pending_call = "existing_pending_call"  # a web call for this number was already queued
    international_number = "international_number"  # not a +91 number: never auto-called


class RequestedBy(str, Enum):
    admin = "admin"
    system = "system"
    person = "person"


class CallScheduleStatus(str, Enum):
    pending = "pending"
    in_progress = "in_progress"
    completed = "completed"
    missed = "missed"
    # The last attempt connected but the person was never reached (silent, voicemail, line busy,
    # no answer or failed) — see services/sarvam_call_service.py.
    no_response = "no_response"
    cancelled = "cancelled"


class ActorType(str, Enum):
    admin = "admin"
    system = "system"
    ai_agent = "ai_agent"


class AuditAction(str, Enum):
    create = "create"
    update = "update"
    delete = "delete"
    reschedule = "reschedule"
    cancel = "cancel"
