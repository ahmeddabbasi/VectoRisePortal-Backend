import logging
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.database import SessionLocal

logger = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None


def _purge_reports():
    from app.services.weekly_report import purge_expired

    db = SessionLocal()
    try:
        removed = purge_expired(db)
        db.commit()
        if removed:
            logger.info("Removed %s expired weekly reports", removed)
    except Exception:
        db.rollback()
        logger.exception("Weekly report cleanup failed")
    finally:
        db.close()


def _purge_documents():
    from app.services.task_files import purge_expired_task_documents

    db = SessionLocal()
    try:
        removed = purge_expired_task_documents(db)
        db.commit()
        if removed:
            logger.info("Removed %s expired task documents", removed)
    except Exception:
        db.rollback()
        logger.exception("Expired document cleanup failed")
    finally:
        db.close()


def catch_up_daily_jobs() -> None:
    from app.models.system_setting import SystemSetting

    result = {}
    db = SessionLocal()
    try:
        from app.services.attendance_jobs import AttendanceJobService

        result = AttendanceJobService(db).run_daily_jobs()
        from app.services.oversight_alerts import run_oversight_alerts

        result["oversight_alerts"] = run_oversight_alerts(db)
        last = result.get("last_pkt_date")
        if last:
            row = db.query(SystemSetting).filter(SystemSetting.key == "daily_jobs_last_pkt_date").one_or_none()
            if row is None:
                db.add(SystemSetting(key="daily_jobs_last_pkt_date", value=last, description="Last Pakistan date the daily jobs completed"))
            else:
                row.value = last
        db.commit()
        logger.info("Daily jobs completed: %s", result)
    except Exception:
        db.rollback()
        logger.exception("Daily jobs failed")
    finally:
        db.close()


def run_project_reminders() -> None:
    from app.services.projects import ProjectService

    db = SessionLocal()
    try:
        sent = ProjectService(db).run()
        db.commit()
        if sent:
            logger.info("Sent %s project reminders", sent)
    except Exception:
        db.rollback()
        logger.exception("Project reminders failed")
    finally:
        db.close()


def _run_engagement() -> None:
    from app.services.presence import PresenceService

    db = SessionLocal()
    try:
        PresenceService(db).process_open_checkins()
        db.commit()
        from app.core.summary_cache import invalidate_summaries

        invalidate_summaries()
    except Exception:
        db.rollback()
        logger.exception("Engagement check failed")
    finally:
        db.close()


def _run_reminders() -> None:
    from app.services.weekly_schedule import WeeklyScheduleService

    db = SessionLocal()
    try:
        WeeklyScheduleService(db).send_due_reminders()
        db.commit()
        from app.services.mailer import process_outbox
        from app.services.presence import PresenceService

        PresenceService(db).process_open_checkins()
        process_outbox(db)
    except Exception:
        db.rollback()
        logger.exception("Schedule reminders failed")
    finally:
        db.close()


def _run_sync():
    from app.services.sync import SyncService

    creds = Path(settings.google_service_account_path)
    if not settings.google_spreadsheet_id or not creds.exists():
        logger.debug("Skipping scheduled sync — Google credentials not configured")
        return
    db = SessionLocal()
    try:
        run = SyncService(db).run()
        logger.info("Scheduled sync: %s — %s", run.status, run.message)
    except Exception:
        logger.exception("Scheduled sync failed")
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler and _scheduler.running:
        return _scheduler

    hour, minute = settings.daily_jobs_hour, settings.daily_jobs_minute
    db = SessionLocal()
    try:
        from app.services.settings_service import SettingsService

        raw = SettingsService(db).get("eod_cutoff_time", "23:59")
        hour, minute = (int(part) for part in raw.split(":"))
    except Exception:
        logger.exception("Using the default end-of-day clock")
    finally:
        db.close()
    _scheduler = BackgroundScheduler(timezone="Asia/Karachi")
    _scheduler.add_job(
        catch_up_daily_jobs,
        CronTrigger(hour=hour, minute=minute, timezone="Asia/Karachi"),
        id="daily_jobs",
        replace_existing=True,
        misfire_grace_time=6 * 60 * 60,
        coalesce=True,
    )
    _scheduler.add_job(
        _run_engagement,
        IntervalTrigger(minutes=1),
        id="engagement_idle",
        replace_existing=True,
        misfire_grace_time=10 * 60,
        coalesce=True,
    )
    _scheduler.add_job(
        _run_reminders,
        CronTrigger(minute=0, timezone="Asia/Karachi"),
        id="schedule_reminders",
        replace_existing=True,
        misfire_grace_time=60 * 60,
        coalesce=True,
    )
    _scheduler.add_job(
        run_project_reminders,
        IntervalTrigger(minutes=15),
        id="project_reminders",
        replace_existing=True,
        misfire_grace_time=60 * 60,
        coalesce=True,
    )
    _scheduler.add_job(
        _purge_reports,
        IntervalTrigger(hours=1),
        id="purge_weekly_reports",
        replace_existing=True,
        coalesce=True,
    )
    _scheduler.add_job(
        _purge_documents,
        IntervalTrigger(hours=1),
        id="purge_task_documents",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info("Scheduler started (daily jobs at %02d:%02d PKT)", hour, minute)
    return _scheduler


def stop_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        _scheduler = None
