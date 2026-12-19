"""One definition of overdue and completed-late tasks. Dates are PKT calendar days."""

from datetime import date, datetime, timedelta

from app.core.time import as_utc, now_utc, pkt_day_bounds, to_pkt, today_pkt
from app.models.enums import TaskStatus

CLOSED = {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.PENDING_APPROVAL, TaskStatus.REJECTED, "completed", "cancelled", "pending_approval", "rejected"}


def due_date_for(task) -> date | None:
    if getattr(task, "completed_at", None) and getattr(task, "due_date_at_completion", None):
        return task.due_date_at_completion
    return task.due_date


def completion_day(task) -> date | None:
    if not task.completed_at:
        return None
    return to_pkt(as_utc(task.completed_at)).date()


def is_overdue(task, today: date | None = None) -> bool:
    if task.status in CLOSED or not task.due_date or task.completed_at:
        return False
    return (today or today_pkt()) > task.due_date


def is_completed_late(task) -> bool:
    if task.status not in {TaskStatus.COMPLETED, "completed"} or not task.completed_at:
        return False
    if getattr(task, "completed_late", None) is not None and task.due_date_at_completion:
        return bool(task.completed_late)
    due = due_date_for(task)
    day = completion_day(task)
    return bool(due and day and day > due)


def late_label(task, now: datetime | None = None) -> str | None:
    due = due_date_for(task)
    if not due:
        return None
    if is_completed_late(task):
        _start, end = pkt_day_bounds(due)
        finished = as_utc(task.completed_at)
        return _span(finished - end)
    if is_overdue(task):
        current = as_utc(now or now_utc())
        _start, end = pkt_day_bounds(due)
        return _span(current - end)
    return None


def _span(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} day" if days == 1 else f"{days} days")
    if hours:
        parts.append(f"{hours} hour" if hours == 1 else f"{hours} hours")
    if not parts:
        parts.append(f"{max(1, minutes)} minute" if minutes == 1 else f"{max(1, minutes)} minutes")
    return " ".join(parts)


def task_timing(task) -> dict:
    overdue = is_overdue(task)
    late = is_completed_late(task)
    label = late_label(task)
    display = "completed_late" if late else ("overdue" if overdue else task.status)
    return {
        "overdue": overdue,
        "completed_late": late,
        "late_label": (f"Late by {label}" if late and label else (f"Overdue by {label}" if overdue and label else None)),
        "display_status": display,
        "due_date_at_completion": str(task.due_date_at_completion) if getattr(task, "due_date_at_completion", None) else None,
        "delay_reason": getattr(task, "delay_reason", None),
        "version": int(getattr(task, "version", 1) or 1),
    }
