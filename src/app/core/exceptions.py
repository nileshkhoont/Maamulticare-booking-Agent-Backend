from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse


class AppError(Exception):
    """Base class for domain errors that map to a specific HTTP status."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    default_message = "Request could not be processed"

    def __init__(self, message: str | None = None):
        self.message = message or self.default_message
        super().__init__(self.message)


class NotFoundError(AppError):
    status_code = status.HTTP_404_NOT_FOUND
    default_message = "Resource not found"


class SlotUnavailableError(AppError):
    status_code = status.HTTP_409_CONFLICT
    default_message = "Requested time slot is not available"


class DuplicateBookingError(AppError):
    status_code = status.HTTP_409_CONFLICT
    default_message = "An active appointment already exists for this slot"


class AppointmentNotActiveError(AppError):
    """The appointment exists but is no longer active (booked/rescheduled) — e.g. already
    cancelled — so the requested change would only duplicate or overwrite its history.
    """

    status_code = status.HTTP_409_CONFLICT
    default_message = "Appointment is no longer active"


class ScheduleNotPendingError(AppError):
    """A scheduled call can only be cancelled before it is placed — this one is already ringing,
    finished, or cancelled.
    """

    status_code = status.HTTP_409_CONFLICT
    default_message = "This call can no longer be cancelled"


class OutsideBusinessHoursError(AppError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_message = "Requested time is outside business working hours/days"


class RateLimitedError(AppError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_message = "Too many requests"


class InvalidCredentialsError(AppError):
    status_code = status.HTTP_401_UNAUTHORIZED
    default_message = "Invalid email or password"


class SarvamIntegrationError(AppError):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_message = "Voice agent API request failed"


class SarvamPlacementUncertainError(SarvamIntegrationError):
    """A call-placement request whose result is unknown (timed out after it was sent, or a server
    error): Sarvam may have placed the call anyway. Never retried automatically (it could ring the
    patient twice) — the call's own webhook, or the stuck-call sweep, settles it instead.
    """

    default_message = "Voice agent API did not confirm the call placement"


class GoogleCalendarIntegrationError(AppError):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_message = "Google Calendar API request failed"


class WhatsAppIntegrationError(AppError):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_message = "WhatsApp API request failed"


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
