"""Aggregates shared by the charts, the performance page, and the weekly PDF."""

from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.core.time import as_utc, format_clock, format_pkt, now_utc, to_pkt, week_start_pkt
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.task_review import TaskReview
from app.models.user import User
from app.models.weekly_schedule import WeeklySchedule, WeeklyScheduleDay
from app.models.work_presence import WorkSegment
from app.services.attendance_evaluation import _minutes_between, classify
from app.services.hierarchy import HierarchyService
from app.services.task_lateness import completion_day, due_date_for, is_completed_late


def _task_on_time(task) -> bool:
    due = due_date_for(task)
    day = completion_day(task)
    return bool(task.status == "completed" and due and day and day <= due)


def _task_completed_late(task) -> bool:
    return is_completed_late(task)


def allowed_employee_ids(db: Session, user: User, employee_id: int | None, team: bool) -> list[int] | None:
    hierarchy = HierarchyService(db)
    if user.role == "admin":
        if team and employee_id:
            return hierarchy.report_ids(employee_id) or []
        if employee_id:
            return [employee_id]
        return None
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="You cannot view this attendance")
    reports = hierarchy.report_ids(user.employee_id)
    if team:
        if not reports:
            raise HTTPException(status_code=403, detail="You can only view your own attendance")
        if employee_id and employee_id not in set(reports):
            raise HTTPException(status_code=403, detail="That employee is outside your team")
        return [employee_id] if employee_id else list(reports)
    if employee_id and employee_id != user.employee_id:
        raise HTTPException(status_code=403, detail="You can only view your own attendance")
    return [user.employee_id]


def _segment_minutes(db: Session, employee_id: int, work_date: date) -> dict[str, int]:
    totals = {"work": 0, "idle": 0, "break": 0, "legacy": 0}
    rows = db.query(WorkSegment).filter(WorkSegment.employee_id == employee_id, WorkSegment.work_date == work_date)
    for row in rows:
        end = as_utc(row.ended_at) if row.ended_at else now_utc()
        minutes = max(0, int((end - as_utc(row.started_at)).total_seconds() // 60))
        if row.kind in {"no_signal", "unverified"}:
            totals["legacy"] += minutes
        elif row.kind in totals:
            totals[row.kind] += minutes
    return totals


def chart_series(db: Session, user: User, start: date, end: date, employee_id: int | None, team: bool) -> dict:
    if (end - start).days > 93:
        raise HTTPException(status_code=422, detail="Choose a period of 93 days or less")
    allowed = allowed_employee_ids(db, user, employee_id, team)
    query = db.query(AttendanceRecord).filter(AttendanceRecord.work_date >= start, AttendanceRecord.work_date <= end)
    if allowed is not None:
        query = query.filter(AttendanceRecord.employee_id.in_(allowed or [0]))
    days: dict[str, dict] = {}
    cursor = start
    while cursor <= end:
        days[cursor.isoformat()] = {
            "date": cursor.isoformat(),
            "on_time": 0,
            "late": 0,
            "absent": 0,
            "leave": 0,
            "off": 0,
            "present": 0,
            "worked_minutes": 0,
            "scheduled_minutes": 0,
            "idle_minutes": 0,
            "break_minutes": 0,
            "legacy_minutes": 0,
            "check_in_offsets": [],
        }
        cursor += timedelta(days=1)
    for record in query.all():
        key = record.work_date.isoformat()
        bucket = classify(record)
        row = days[key]
        if bucket == "late":
            row["late"] += 1
        elif bucket == "absent":
            row["absent"] += 1
        elif bucket == "on_leave":
            row["leave"] += 1
        elif bucket in {"off_day", "no_schedule"}:
            row["off"] += 1
        elif bucket == "present":
            row["on_time"] += 1
            row["present"] += 1
        if bucket == "late":
            row["present"] += 1
        from app.services.work_time import record_breakdown

        breakdown = record_breakdown(db, record)
        row["worked_minutes"] += breakdown["worked_minutes"]
        row["idle_minutes"] += breakdown["idle_minutes"]
        row["break_minutes"] += breakdown["break_minutes"]
        row["legacy_minutes"] += breakdown["legacy_minutes"]
        row["scheduled_minutes"] += _minutes_between(record.scheduled_start_time, record.scheduled_end_time)
        if record.check_in_at and record.scheduled_start_time:
            scheduled = datetime.combine(record.work_date, _clock(record.scheduled_start_time))
            arrived = as_utc(record.check_in_at)
            from app.core.time import to_pkt

            local = to_pkt(arrived).replace(tzinfo=None)
            row["check_in_offsets"].append(int((local - scheduled).total_seconds() // 60))
    series = []
    for row in days.values():
        offsets = row.pop("check_in_offsets")
        present = row["on_time"] + row["late"]
        row["punctuality"] = round(row["on_time"] / present * 100, 1) if present else None
        row["check_in_offset_avg"] = round(sum(offsets) / len(offsets), 1) if offsets else None
        series.append(row)
    return {"start": start.isoformat(), "end": end.isoformat(), "days": series}


def schedule_board(db: Session, user: User, week: date, team_lead_id: int | None, search: str | None) -> dict:
    start = week_start_pkt(week)
    allowed = allowed_employee_ids(db, user, team_lead_id if user.role != "admin" else None, user.role != "admin")
    if user.role == "admin" and team_lead_id:
        allowed = HierarchyService(db).report_ids(team_lead_id) or []
    people = db.query(Employee).filter(Employee.status == "active").order_by(Employee.name)
    if allowed is not None:
        people = people.filter(Employee.id.in_(allowed or [0]))
    needle = (search or "").strip().lower()
    rows = []
    hours = [0] * 24
    for person in people.all():
        if needle and needle not in person.name.lower():
            continue
        approved = _schedule(db, person.id, start, "approved")
        pending = None if approved else _schedule(db, person.id, start, "pending")
        chosen = approved or pending
        cells = []
        for offset in range(7):
            day = start + timedelta(days=offset)
            item = _day_cell(chosen, day) if chosen else {"date": day.isoformat(), "off": True, "label": "No schedule"}
            cells.append(item)
            if item.get("start_hour") is not None:
                for hour in range(item["start_hour"], item["end_hour"]):
                    if 0 <= hour < 24:
                        hours[hour] += 1
        rows.append({
            "employee_id": person.id,
            "employee_name": person.name,
            "status": chosen.status if chosen else "missing",
            "pending": bool(pending),
            "days": cells,
        })
    return {
        "week_start": start.isoformat(),
        "week_end": (start + timedelta(days=6)).isoformat(),
        "employees": rows,
        "overlap": [{"hour": hour, "people": count} for hour, count in enumerate(hours)],
    }


def week_pack(db: Session, employee: Employee, week: date) -> dict:
    start = week_start_pkt(week)
    end = start + timedelta(days=6)
    records = {
        row.work_date: row
        for row in db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee.id,
            AttendanceRecord.work_date >= start,
            AttendanceRecord.work_date <= end,
        )
    }
    days = []
    summary = {"present": 0, "late": 0, "absent": 0, "on_leave": 0, "early": 0, "worked_minutes": 0, "idle_minutes": 0, "break_minutes": 0, "legacy_minutes": 0}
    for offset in range(7):
        day = start + timedelta(days=offset)
        record = records.get(day)
        from app.services.work_time import record_breakdown

        breakdown = record_breakdown(db, record) if record else None
        segments = {
            "idle": breakdown["idle_minutes"] if breakdown else 0,
            "break": breakdown["break_minutes"] if breakdown else 0,
            "legacy": breakdown["legacy_minutes"] if breakdown else 0,
        }
        bucket = classify(record) if record else "no_schedule"
        worked = breakdown["worked_minutes"] if breakdown else 0
        if bucket in summary:
            summary[bucket] += 1
        summary["worked_minutes"] += worked
        summary["idle_minutes"] += segments["idle"]
        summary["break_minutes"] += segments["break"]
        summary["legacy_minutes"] += segments["legacy"]
        days.append({
            "date": day.isoformat(),
            "shift": f"{record.scheduled_start_time}–{record.scheduled_end_time}" if record and record.scheduled_start_time and record.scheduled_end_time else "—",
            "check_in": format_pkt(record.check_in_at) if record and record.check_in_at else "—",
            "check_out": (format_pkt(record.check_out_at) + (" +1 day" if breakdown and (breakdown.get("checkout_label") or "").endswith("+1 day") else "")) if record and record.check_out_at else "—",
            "worked_minutes": worked,
            "break_minutes": segments["break"],
            "idle_minutes": segments["idle"],
            "legacy_minutes": segments["legacy"],
            "status": bucket,
            "minutes_late": record.minutes_late or 0 if record else 0,
            "minutes_short": record.minutes_short or 0 if record else 0,
            "scheduled_minutes": _minutes_between(
                record.scheduled_start_time if record else None,
                record.scheduled_end_time if record else None,
            ),
            "scheduled_start_minutes": _clock_minutes(record.scheduled_start_time if record else None),
            "check_in_minutes": _pkt_minutes(record.check_in_at if record else None),
            "check_out_minutes": _pkt_minutes(record.check_out_at if record else None),
            "checkout_next_day": bool(breakdown and (breakdown.get("checkout_label") or "").endswith("+1 day")),
            "grace_minutes": int(record.grace_minutes or 0) if record else 0,
            "unscheduled": bool(getattr(record, "unscheduled_day", False)) if record else False,
        })
    punctual_base = summary["present"] + summary["late"]
    summary["punctuality"] = round(summary["present"] / punctual_base * 100, 1) if punctual_base else None
    summary["scheduled_minutes"] = sum(day["scheduled_minutes"] for day in days)
    summary["days_present"] = sum(1 for day in days if day["check_in"] not in {"", "—"})
    tasks = db.query(Task).filter(Task.assigned_employee_id == employee.id).all()
    in_week = sorted((task for task in tasks if _task_in_week(task, start, end)), key=lambda task: (task.due_date or date.max, task.id or 0))
    reviews, items = _task_rows(db, in_week)
    ratings = [row["rating"] for row in reviews if isinstance(row.get("rating"), (int, float))]
    project_ids = [row.project_id for row in db.query(ProjectMember.project_id).filter(ProjectMember.employee_id == employee.id)]
    owned = [row.id for row in db.query(Project.id).filter(Project.owner_employee_id == employee.id)]
    projects = db.query(Project).filter(Project.id.in_(set(project_ids + owned) or {0})).all()
    leads = HierarchyService(db).lead_ids(employee.id)
    lead_names = [row.name for row in db.query(Employee).filter(Employee.id.in_(leads or [0])).order_by(Employee.name)]
    department = employee.department.name if employee.department else None
    return {
        "employee_name": employee.name,
        "employee_code": employee.employee_code or "—",
        "job_title": employee.job_title or "Employee",
        "department": department or "—",
        "team": ", ".join(lead_names) or "—",
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "days": days,
        "summary": summary,
        "tasks": {
            "assigned": len(in_week),
            "completed": sum(1 for task in in_week if task.status == "completed"),
            "on_time": sum(1 for task in in_week if task.status == "completed" and _task_on_time(task)),
            "completed_late": sum(1 for task in in_week if _task_completed_late(task)),
            "overdue": sum(1 for task in in_week if task.due_date and task.due_date < end and task.status not in {"completed", "cancelled"}),
            "average_rating": round(sum(ratings) / len(ratings), 1) if ratings else None,
            "reviews": reviews,
            "items": items,
        },
        "projects": sorted(
            ({"name": project.name, "status": project.status, "due": format_pkt(project.due_at) if project.due_at else "No due time"} for project in projects),
            key=lambda project: project["name"],
        ),
    }


def _task_rows(db: Session, tasks: list[Task]) -> tuple[list[dict], list[dict]]:
    if not tasks:
        return [], []
    review_rows = db.query(TaskReview).filter(TaskReview.task_id.in_([task.id for task in tasks])).order_by(TaskReview.id).all()
    by_task: dict[int, list[TaskReview]] = {}
    for row in review_rows:
        by_task.setdefault(row.task_id, []).append(row)
    user_ids = {row.reviewer_user_id for row in review_rows}
    users = {}
    if user_ids:
        users = {
            user.id: user
            for user in db.query(User).options(joinedload(User.employee)).filter(User.id.in_(user_ids))
        }

    def reviewer_name(user_id: int) -> str:
        user = users.get(user_id)
        if user and user.employee and user.employee.name:
            return user.employee.name
        if user and user.email:
            return user.email
        return "Reviewer"

    reviews: list[dict] = []
    items: list[dict] = []
    for task in tasks:
        task_reviews = by_task.get(task.id, [])
        latest = task_reviews[-1] if task_reviews else None
        items.append({
            "title": task.title,
            "due": task.due_date.isoformat() if task.due_date else None,
            "status": "completed late" if _task_completed_late(task) else task.status,
            "late_label": __import__("app.services.task_lateness", fromlist=["task_timing"]).task_timing(task)["late_label"],
            "rating": latest.rating if latest else None,
            "comment": latest.comments if latest else None,
            "reviewer": reviewer_name(latest.reviewer_user_id) if latest else None,
        })
        for row in task_reviews:
            reviews.append({
                "title": task.title,
                "rating": row.rating,
                "comment": row.comments,
                "reviewer": reviewer_name(row.reviewer_user_id),
            })
    return reviews, items


def _clock_minutes(value: str | None) -> int | None:
    if not value:
        return None
    try:
        clock = time.fromisoformat(value[:5])
    except ValueError:
        return None
    return clock.hour * 60 + clock.minute


def _pkt_minutes(value: datetime | None) -> int | None:
    instant = as_utc(value)
    if instant is None:
        return None
    local = to_pkt(instant)
    return local.hour * 60 + local.minute


def _task_in_week(task: Task, start: date, end: date) -> bool:
    if task.due_date and start <= task.due_date <= end:
        return True
    if task.completed_at and start <= as_utc(task.completed_at).date() <= end:
        return True
    return False


def _schedule(db: Session, employee_id: int, week: date, status: str) -> WeeklySchedule | None:
    return (
        db.query(WeeklySchedule)
        .filter(WeeklySchedule.employee_id == employee_id, WeeklySchedule.week_start == week, WeeklySchedule.status == status)
        .first()
    )


def _day_cell(schedule: WeeklySchedule, day: date) -> dict:
    match = next((item for item in schedule.days if item.work_date == day), None)
    if not match or not match.is_working_day:
        return {"date": day.isoformat(), "off": True, "label": "Off"}
    label = f"{format_clock(match.start_time)}–{format_clock(match.end_time)}" if match.start_time and match.end_time else "Working"
    return {
        "date": day.isoformat(),
        "off": False,
        "label": label,
        "start_hour": match.start_time.hour if match.start_time else None,
        "end_hour": match.end_time.hour if match.end_time else None,
    }


def _clock(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))
