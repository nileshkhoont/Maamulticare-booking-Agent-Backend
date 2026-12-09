"""Safety-net sweep for call_schedules stuck `in_progress` past a reasonable window — the backup
for when neither Edesy's webhook (connected calls) nor workers/tasks/call_status_check_task.py
(calls that never connected) settled the row: delivery failure, Edesy lookup errors, a call Edesy
reports as completed but whose webhook never came, ... A stuck entry counts as a not-connected
attempt: admin-scheduled, callback and web-enquiry calls with attempts left are re-queued for a
retry, everything else is marked `missed` (see call_schedule_repository.retry_or_finalize).

"In progress too long" is measured from dispatched_at (when the call was actually placed), and the
write is conditional on the row still being in_progress — see call_schedule_repository.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from app.core.logging import get_logger
from app.db.mongodb import close_db, connect_db
from app.repositories.call_schedule_repository import call_schedule_repository
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

STUCK_THRESHOLD_MINUTES = 45


async def sweep_stuck_schedules_once() -> int:
    """Core sweep logic — assumes the DB is already connected. Shared by the standalone Celery
    task below and by workers/inprocess_scheduler.py.
    """
    swept = 0
    cutoff = datetime.now(UTC) - timedelta(minutes=STUCK_THRESHOLD_MINUTES)
    stuck = await call_schedule_repository.list_stuck_in_progress(cutoff)
    for schedule in stuck:
        new_status = await call_schedule_repository.retry_or_finalize(schedule)
        if new_status is not None:
            swept += 1
            logger.warning(
                "stuck_call_schedule_swept",
                schedule_id=str(schedule.id),
                attempt=schedule.attempt_number,
                new_status=new_status,
            )
    return swept


async def _sweep_stuck_schedules() -> int:
    await connect_db()
    try:
        return await sweep_stuck_schedules_once()
    finally:
        await close_db()


@celery_app.task(name="app.workers.tasks.missed_call_retry_task.sweep_stuck_schedules")
def sweep_stuck_schedules() -> int:
    return asyncio.run(_sweep_stuck_schedules())
