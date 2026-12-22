"""
Background scheduler — scans for new jobs every N hours using APScheduler.
"""
import asyncio
import datetime
import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func

from database import Job, SessionLocal
from digest import send_daily_digest
from scan_service import scan_and_store
from user_settings import load as load_user_settings

logger = logging.getLogger("scheduler")
scheduler = BackgroundScheduler(timezone="UTC")
_loop: asyncio.AbstractEventLoop | None = None  # the app's loop, set at startup


def run_scan():
    """Synchronous wrapper called by APScheduler: scan, then email the digest."""
    logger.info("⏰ Scheduled scan started")
    try:
        # hand the scan to the app loop; this thread just waits for it
        new_ids = asyncio.run_coroutine_threadsafe(scan_and_store(SessionLocal), _loop).result()
    except Exception as exc:
        logger.error(f"❌ Scan failed: {exc}")
        return
    if new_ids is None:
        logger.info("⏰ Scheduled scan skipped — a scan is already running")
        return

    db = SessionLocal()
    try:
        # blocking SMTP is fine here: we're on the scheduler thread, not the loop
        send_daily_digest(db, new_ids)
    except Exception as exc:
        logger.error(f"❌ Digest failed: {exc}")
    finally:
        db.close()


# An overdue scan waits this long after startup, so opening the app isn't a scan by itself
CATCH_UP_DELAY = datetime.timedelta(minutes=5)


def _first_run(hours: int) -> datetime.datetime | None:
    """When the next scan is due, counted from the last one, so restarting the
    app doesn't restart the countdown. None (never scanned) = `hours` from now."""
    db = SessionLocal()
    try:
        last = db.query(func.max(Job.last_seen)).scalar()
    finally:
        db.close()
    if last is None:
        return None
    due = last.replace(tzinfo=datetime.UTC) + datetime.timedelta(hours=hours)
    return max(due, datetime.datetime.now(datetime.UTC) + CATCH_UP_DELAY)


def start_scheduler(loop: asyncio.AbstractEventLoop):
    global _loop
    _loop = loop
    hours = load_user_settings()["scan_interval_hours"]
    scheduler.add_job(
        run_scan,
        trigger="interval",
        hours=hours,
        start_date=_first_run(hours),
        id="job_scan",
        replace_existing=True,
        misfire_grace_time=None,  # due while the computer slept: run on wake, don't skip
        coalesce=True,
    )
    scheduler.start()
    logger.info(f"🕐 Scheduler started — scans every {hours}h")


def reschedule_scan(hours: int):
    """Apply a new scan interval without restarting the app."""
    scheduler.reschedule_job("job_scan", trigger="interval", hours=hours, start_date=_first_run(hours))
    logger.info(f"🕐 Scan interval updated — every {hours}h")


def stop_scheduler():
    scheduler.shutdown(wait=False)
