"""Approved weekly schedules. Times of day are Pakistan wall clocks, dates are PKT dates."""

from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy import case
from sqlalchemy.orm import Session

from app.core.time import (
    format_clock,
    format_duration,
    format_pkt,
    next_week_range,
    now_utc,
    pkt_datetime,
    today_pkt,
    to_pkt,
    week_start_pkt,
)
from app.models.employee import Employee
from app.models.system_setting import SystemSetting
from app.models.user import User
from app.models.weekly_schedule import Holiday, WeeklySchedule, WeeklyScheduleDay
from app.services.activity_log import ActivityLogService
from app.services.audit import AuditService
from app.services.hierarchy import HierarchyService
from app.services.notifications import NotificationService
from app.services.settings_service import SettingsService

OPEN_STATUSES = ("draft", "pending", "approved", "rejected")


class WeeklyScheduleService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)
        self.notifications = NotificationService(db)
        self.audit = AuditService(db)
        self.activity = ActivityLogService(db)

    def _clock(self, value: str) -> time:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))

    def _deadline(self, week_start: date) -> datetime:
        weekday = self.settings.get_int("weekly_submit_deadline_weekday", 6)
        clock = self._clock(self.settings.get("weekly_submit_deadline_time", "21:00"))
        previous_monday = week_start - timedelta(days=7)
        return pkt_datetime(previous_monday + timedelta(days=weekday), clock)

    def _working_template(self) -> set[int]:
        raw = self.settings.get("working_days", "0,1,2,3,4")
        return {int(part) for part in raw.split(",") if part.strip() != ""}

    def template_days(self, week_start: date) -> list[dict]:
        working = self._working_template()
        start = self.settings.get("default_start_time", "09:00")
        end = self.settings.get("default_end_time", "17:00")
        days = []
        for offset in range(7):
            current = week_start + timedelta(days=offset)
            on = offset in working
            days.append(
                {
                    "work_date": current.isoformat(),
                    "weekday": offset,
                    "is_working_day": on,
                    "start_time": start if on else None,
                    "end_time": end if on else None,
                }
            )
        return days

    def _latest(self, employee_id: int, week_start: date, statuses: tuple[str, ...]) -> WeeklySchedule | None:
        return (
            self.db.query(WeeklySchedule)
            .filter(
                WeeklySchedule.employee_id == employee_id,
                WeeklySchedule.week_start == week_start,
                WeeklySchedule.status.in_(statuses),
            )
            .order_by(WeeklySchedule.version.desc())
            .first()
        )

    def approved_for_week(self, employee_id: int, week_start: date) -> WeeklySchedule | None:
        return self._latest(employee_id, week_start, ("approved",))

    def approved_day(self, employee_id: int, work_date: date) -> WeeklyScheduleDay | None:
        schedule = self.approved_for_week(employee_id, week_start_pkt(work_date))
        if not schedule:
            return None
        return next((day for day in schedule.days if day.work_date == work_date), None)

    def carried_day(self, employee_id: int, work_date: date) -> WeeklyScheduleDay | None:
        previous = (
            self.db.query(WeeklySchedule)
            .filter(
                WeeklySchedule.employee_id == employee_id,
                WeeklySchedule.status == "approved",
                WeeklySchedule.week_start < week_start_pkt(work_date),
            )
            .order_by(WeeklySchedule.week_start.desc())
            .first()
        )
        if not previous:
            return None
        return next((day for day in previous.days if day.weekday == work_date.weekday()), None)

    def _prefill(self, employee_id: int, week_start: date) -> list[dict]:
        rejected = self._latest(employee_id, week_start, ("rejected", "pending", "approved"))
        source = rejected.days if rejected else []
        if not source:
            previous = (
                self.db.query(WeeklySchedule)
                .filter(WeeklySchedule.employee_id == employee_id, WeeklySchedule.status == "approved")
                .order_by(WeeklySchedule.week_start.desc())
                .first()
            )
            source = previous.days if previous else []
        by_weekday = {day.weekday: day for day in source}
        days = self.template_days(week_start)
        if not by_weekday:
            return days
        filled = []
        for day in days:
            copied = by_weekday.get(day["weekday"])
            if not copied:
                filled.append(day)
                continue
            filled.append(
                {
                    "work_date": day["work_date"],
                    "weekday": day["weekday"],
                    "is_working_day": copied.is_working_day,
                    "start_time": copied.start_time.strftime("%H:%M") if copied.start_time else None,
                    "end_time": copied.end_time.strftime("%H:%M") if copied.end_time else None,
                }
            )
        return filled

    def _summary(self, days: list[dict]) -> str:
        working = [day for day in days if day.get("is_working_day") and day.get("start_time") and day.get("end_time")]
        minutes = 0
        for day in working:
            start = self._clock(day["start_time"])
            end = self._clock(day["end_time"])
            span = int((datetime.combine(date.min, end) - datetime.combine(date.min, start)).total_seconds() // 60)
            minutes += span if span > 0 else span + 24 * 60
        return f"{len(working)} days, {format_duration(minutes)}"

    def _day_payload(self, day: WeeklyScheduleDay) -> dict:
        return {
            "work_date": day.work_date.isoformat(),
            "weekday": day.weekday,
            "is_working_day": day.is_working_day,
            "start_time": day.start_time.strftime("%H:%M") if day.start_time else None,
            "end_time": day.end_time.strftime("%H:%M") if day.end_time else None,
            "overnight": bool(day.start_time and day.end_time and day.end_time <= day.start_time),
        }

    def _schedule_payload(self, row: WeeklySchedule | None, week_start: date, employee_id: int, editable: bool) -> dict:
        deadline = self._deadline(week_start)
        now = now_utc()
        remaining = int((deadline - now).total_seconds())
        days = [self._day_payload(day) for day in sorted(row.days, key=lambda item: item.work_date)] if row else self._prefill(employee_id, week_start)
        status = row.status if row else "not_submitted"
        return {
            "schedule_id": row.id if row else None,
            "week_start": week_start.isoformat(),
            "week_end": (week_start + timedelta(days=6)).isoformat(),
            "status": status,
            "version": row.version if row else None,
            "is_late_submission": bool(row.is_late_submission) if row else False,
            "past_deadline": now > deadline,
            "review_note": row.review_note if row else None,
            "submitted_at": row.submitted_at.isoformat() if row and row.submitted_at else None,
            "deadline_at": deadline.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "deadline_label": format_pkt(deadline).replace(" PKT", ""),
            "seconds_remaining": remaining,
            "locked": bool(row and row.status == "pending"),
            "editable": editable and not (row and row.status == "pending"),
            "days": days,
            "summary": self._summary(days),
        }

    def employee_page(self, employee_id: int) -> dict:
        today = today_pkt()
        current = week_start_pkt(today)
        upcoming, _ = next_week_range(today)
        current_row = self._latest(employee_id, current, OPEN_STATUSES)
        next_row = self._latest(employee_id, upcoming, OPEN_STATUSES)
        approved_next = self.approved_for_week(employee_id, upcoming)
        return {
            "today": today.isoformat(),
            "timezone": "Asia/Karachi",
            "current_week": self._schedule_payload(current_row, current, employee_id, editable=True),
            "next_week": self._schedule_payload(next_row, upcoming, employee_id, editable=True),
            "next_week_in_force": self._schedule_payload(approved_next, upcoming, employee_id, editable=False) if approved_next and next_row and next_row.id != approved_next.id else None,
        }

    def _validate(self, week_start: date, days: list[dict], employee_id: int) -> list[dict]:
        if week_start.weekday() != 0:
            raise HTTPException(status_code=422, detail={"code": "SCHEDULE_INVALID", "message": "The week must start on Monday.", "errors": [{"work_date": week_start.isoformat(), "message": "The week must start on Monday."}], "steps": []})
        today = today_pkt()
        allowed = {week_start_pkt(today), week_start_pkt(today) + timedelta(days=7)}
        if week_start not in allowed:
            raise HTTPException(status_code=422, detail={"code": "SCHEDULE_INVALID", "message": "Submit the upcoming week, or the remaining days of this week.", "errors": [{"work_date": week_start.isoformat(), "message": "Submit the upcoming week, or the remaining days of this week."}], "steps": []})
        minimum = self.settings.get_int("min_shift_hours", 4)
        maximum = self.settings.get_int("max_shift_hours", 12)
        previous = self.approved_for_week(employee_id, week_start)
        previous_days = {day.work_date: day for day in previous.days} if previous else {}
        errors = []
        cleaned = []
        seen = set()
        for raw in days:
            work_date = date.fromisoformat(str(raw["work_date"]))
            if work_date in seen or not (week_start <= work_date <= week_start + timedelta(days=6)):
                errors.append({"work_date": work_date.isoformat(), "message": "That date is outside this week."})
                continue
            seen.add(work_date)
            working = bool(raw.get("is_working_day"))
            start_text = raw.get("start_time") or None
            end_text = raw.get("end_time") or None
            if work_date < today:
                frozen = previous_days.get(work_date)
                if frozen and (working != frozen.is_working_day or (start_text or None) != (frozen.start_time.strftime("%H:%M") if frozen.start_time else None)):
                    errors.append({"work_date": work_date.isoformat(), "message": "Days that have already passed stay on the approved schedule."})
                continue
            if working:
                if not start_text or not end_text:
                    errors.append({"work_date": work_date.isoformat(), "message": "A working day needs a start and an end."})
                    continue
                start = self._clock(start_text)
                end = self._clock(end_text)
                if start.minute % 5 or end.minute % 5:
                    errors.append({"work_date": work_date.isoformat(), "message": "Use a 5-minute time step."})
                    continue
                overnight = end <= start
                span = datetime.combine(date.min, end) - datetime.combine(date.min, start)
                hours = (span.total_seconds() + (86400 if overnight else 0)) / 3600
                if hours < minimum or hours > maximum:
                    errors.append({"work_date": work_date.isoformat(), "message": f"A shift must be between {minimum} and {maximum} hours."})
                    continue
            cleaned.append(
                {
                    "work_date": work_date,
                    "weekday": work_date.weekday(),
                    "is_working_day": working,
                    "start_time": self._clock(start_text) if working else None,
                    "end_time": self._clock(end_text) if working else None,
                }
            )
        if errors:
            raise HTTPException(status_code=422, detail={"code": "SCHEDULE_INVALID", "message": errors[0]["message"], "errors": errors, "steps": []})
        for current in [week_start + timedelta(days=offset) for offset in range(7)]:
            if current < today and current not in {day["work_date"] for day in cleaned}:
                frozen = previous_days.get(current)
                cleaned.append(
                    {
                        "work_date": current,
                        "weekday": current.weekday(),
                        "is_working_day": frozen.is_working_day if frozen else False,
                        "start_time": frozen.start_time if frozen else None,
                        "end_time": frozen.end_time if frozen else None,
                    }
                )
        if not any(day["is_working_day"] for day in cleaned):
            raise HTTPException(status_code=422, detail={"code": "SCHEDULE_INVALID", "message": "Choose at least one working day.", "errors": [{"work_date": week_start.isoformat(), "message": "Choose at least one working day."}], "steps": []})
        cleaned.sort(key=lambda item: item["work_date"])
        return cleaned

    def _write_days(self, schedule: WeeklySchedule, days: list[dict]) -> None:
        schedule.days = []
        for day in days:
            row = WeeklyScheduleDay(
                schedule_id=schedule.id,
                work_date=day["work_date"],
                weekday=day["weekday"],
                is_working_day=day["is_working_day"],
                start_time=day["start_time"],
                end_time=day["end_time"],
            )
            schedule.days.append(row)
            self.db.add(row)

    def _next_version(self, employee_id: int, week_start: date) -> int:
        current = (
            self.db.query(WeeklySchedule.version)
            .filter(WeeklySchedule.employee_id == employee_id, WeeklySchedule.week_start == week_start)
            .order_by(WeeklySchedule.version.desc())
            .first()
        )
        return (current[0] if current else 0) + 1

    def _employee_user(self, employee_id: int) -> User | None:
        return self.db.query(User).filter(User.employee_id == employee_id).first()

    def submit(self, employee: Employee, user: User, week_start: date, days: list[dict]) -> dict:
        pending = self._latest(employee.id, week_start, ("pending",))
        if pending:
            raise HTTPException(status_code=400, detail={"code": "SCHEDULE_PENDING", "message": "Withdraw the pending schedule before editing it."})
        cleaned = self._validate(week_start, days, employee.id)
        late = now_utc() > self._deadline(week_start)
        row = WeeklySchedule(
            employee_id=employee.id,
            week_start=week_start,
            version=self._next_version(employee.id, week_start),
            status="pending",
            submitted_at=now_utc(),
            is_late_submission=late,
        )
        self.db.add(row)
        self.db.flush()
        self._write_days(row, cleaned)
        self.activity.record(
            action_type="schedule_submitted",
            entity_type="weekly_schedule",
            entity_id=row.id,
            actor_id=user.id,
            target_employee_id=employee.id,
            metadata={"week_start": week_start.isoformat(), "late": late},
        )
        self.audit.log("schedule_submitted", user, "weekly_schedule", row.id, None, {"week_start": week_start.isoformat(), "late": late})
        note = "Late submission. " if late else ""
        self.notifications.notify_admins(
            "Schedule submitted",
            f"{note}{employee.name} submitted the week of {week_start.isoformat()}.",
            "schedule",
            "/admin/schedules",
        )
        self.db.flush()
        return self._schedule_payload(row, week_start, employee.id, editable=False)

    def withdraw(self, employee: Employee, user: User, schedule_id: int) -> dict:
        row = self.db.get(WeeklySchedule, schedule_id)
        if not row or row.employee_id != employee.id:
            raise HTTPException(status_code=403, detail="You can only withdraw your own schedule")
        if row.status != "pending":
            raise HTTPException(status_code=400, detail={"code": "SCHEDULE_NOT_PENDING", "message": "Only a schedule waiting for approval can be withdrawn."})
        row.status = "withdrawn"
        row.updated_at = now_utc()
        self.activity.record(
            action_type="schedule_withdrawn",
            entity_type="weekly_schedule",
            entity_id=row.id,
            actor_id=user.id,
            target_employee_id=employee.id,
            metadata={"week_start": row.week_start.isoformat()},
        )
        self.db.flush()
        return {"status": "withdrawn", "schedule_id": row.id}

    def _apply_approval(self, row: WeeklySchedule, admin: User, note: str | None) -> None:
        previous = (
            self.db.query(WeeklySchedule)
            .filter(
                WeeklySchedule.employee_id == row.employee_id,
                WeeklySchedule.week_start == row.week_start,
                WeeklySchedule.status == "approved",
                WeeklySchedule.id != row.id,
            )
            .first()
        )
        if previous:
            from app.models.attendance_record import AttendanceRecord

            today = today_pkt()
            checked_in = {
                record.work_date
                for record in self.db.query(AttendanceRecord).filter(
                    AttendanceRecord.employee_id == row.employee_id,
                    AttendanceRecord.work_date >= row.week_start,
                    AttendanceRecord.work_date <= row.week_start + timedelta(days=6),
                    AttendanceRecord.check_in_at.isnot(None),
                )
            }
            previous_days = {day.work_date: day for day in previous.days}
            for day in row.days:
                if day.work_date < today or day.work_date in checked_in:
                    frozen = previous_days.get(day.work_date)
                    if frozen:
                        day.is_working_day = frozen.is_working_day
                        day.start_time = frozen.start_time
                        day.end_time = frozen.end_time
            previous.status = "superseded"
        row.status = "approved"
        row.reviewed_by = admin.id
        row.reviewed_at = now_utc()
        row.review_note = note
        owner = self._employee_user(row.employee_id)
        if owner:
            self.notifications.create(
                owner.id,
                "Schedule approved",
                f"Your schedule for the week of {row.week_start.isoformat()} is approved.",
                "schedule",
                "/employee/schedule",
            )
        self.activity.record(
            action_type="schedule_approved",
            entity_type="weekly_schedule",
            entity_id=row.id,
            actor_id=admin.id,
            target_employee_id=row.employee_id,
            metadata={"week_start": row.week_start.isoformat()},
        )
        self.audit.log("schedule_approved", admin, "weekly_schedule", row.id, None, {"week_start": row.week_start.isoformat()})

    def approve(self, admin: User, schedule_id: int, note: str | None = None) -> dict:
        row = self.db.get(WeeklySchedule, schedule_id)
        if not row:
            raise HTTPException(status_code=404, detail="Schedule not found")
        latest = self._latest(row.employee_id, row.week_start, ("pending",))
        if not latest or latest.id != row.id or row.status != "pending":
            raise HTTPException(status_code=409, detail={"code": "SCHEDULE_STALE", "message": "Approve the latest schedule that is waiting."})
        owner = self._employee_user(row.employee_id)
        if owner and owner.id == admin.id and admin.role != "admin":
            raise HTTPException(status_code=403, detail="You cannot approve your own schedule")
        self._apply_approval(row, admin, note)
        self.db.flush()
        return self._schedule_payload(row, row.week_start, row.employee_id, editable=False)

    def reject(self, admin: User, schedule_id: int, note: str) -> dict:
        if not note or not note.strip():
            raise HTTPException(status_code=422, detail={"code": "REASON_REQUIRED", "message": "A rejection reason is required."})
        row = self.db.get(WeeklySchedule, schedule_id)
        if not row or row.status != "pending":
            raise HTTPException(status_code=404, detail="Pending schedule not found")
        row.status = "rejected"
        row.reviewed_by = admin.id
        row.reviewed_at = now_utc()
        row.review_note = note.strip()
        owner = self._employee_user(row.employee_id)
        if owner:
            self.notifications.create(
                owner.id,
                "Schedule needs a change",
                note.strip(),
                "schedule",
                "/employee/schedule",
            )
        self.activity.record(
            action_type="schedule_rejected",
            entity_type="weekly_schedule",
            entity_id=row.id,
            actor_id=admin.id,
            target_employee_id=row.employee_id,
            metadata={"week_start": row.week_start.isoformat(), "note": note.strip()},
        )
        self.audit.log("schedule_rejected", admin, "weekly_schedule", row.id, None, {"note": note.strip()}, note.strip())
        self.db.flush()
        return self._schedule_payload(row, row.week_start, row.employee_id, editable=True)

    def bulk_approve(self, admin: User, schedule_ids: list[int]) -> dict:
        approved = []
        for schedule_id in schedule_ids:
            approved.append(self.approve(admin, schedule_id)["schedule_id"])
        return {"approved": approved}

    def admin_edit(self, admin: User, employee_id: int, week_start: date, days: list[dict], note: str) -> dict:
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")
        cleaned = self._validate(week_start, days, employee_id)
        pending = self._latest(employee_id, week_start, ("pending",))
        if pending:
            pending.status = "superseded"
        row = WeeklySchedule(
            employee_id=employee_id,
            week_start=week_start,
            version=self._next_version(employee_id, week_start),
            status="pending",
            submitted_at=now_utc(),
            is_late_submission=False,
        )
        self.db.add(row)
        self.db.flush()
        self._write_days(row, cleaned)
        self._apply_approval(row, admin, note or "Edited by an admin")
        self.activity.record(
            action_type="schedule_admin_edited",
            entity_type="weekly_schedule",
            entity_id=row.id,
            actor_id=admin.id,
            target_employee_id=employee_id,
            metadata={"week_start": week_start.isoformat()},
        )
        self.db.flush()
        return self._schedule_payload(row, week_start, employee_id, editable=False)

    def _diff(self, row: WeeklySchedule) -> list[dict]:
        previous = (
            self.db.query(WeeklySchedule)
            .filter(
                WeeklySchedule.employee_id == row.employee_id,
                WeeklySchedule.status == "approved",
                WeeklySchedule.week_start < row.week_start,
            )
            .order_by(WeeklySchedule.week_start.desc())
            .first()
        )
        before = {day.weekday: day for day in previous.days} if previous else {}
        changes = []
        for day in sorted(row.days, key=lambda item: item.work_date):
            old = before.get(day.weekday)
            old_label = "off" if not old or not old.is_working_day else f"{format_clock(old.start_time)}–{format_clock(old.end_time)}"
            new_label = "off" if not day.is_working_day else f"{format_clock(day.start_time)}–{format_clock(day.end_time)}"
            if old_label != new_label:
                changes.append({"work_date": day.work_date.isoformat(), "before": old_label, "after": new_label})
        return changes

    def queue(self) -> dict:
        return self.list_reviews(status="pending", page=1, page_size=50)

    def list_reviews(self, status: str = "all", search: str = "", week: date | None = None, page: int = 1, page_size: int = 20) -> dict:
        visible = ("pending", "approved", "rejected")
        query = self.db.query(WeeklySchedule).filter(WeeklySchedule.status.in_(visible))
        if status in visible:
            query = query.filter(WeeklySchedule.status == status)
        if week:
            query = query.filter(WeeklySchedule.week_start == week)
        term = " ".join((search or "").split())
        if term:
            matched = [row.id for row in self.db.query(Employee.id).filter(Employee.name.ilike(f"%{term}%"))]
            query = query.filter(WeeklySchedule.employee_id.in_(matched or [-1]))
        total = query.count()
        page = max(1, page)
        page_size = min(50, max(1, page_size))
        rows = (
            query.order_by(
                case((WeeklySchedule.status == "pending", 0), else_=1),
                WeeklySchedule.submitted_at.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        employees = {
            row.id: row
            for row in self.db.query(Employee).filter(Employee.id.in_({item.employee_id for item in rows} or [-1]))
        }
        reviewers = {
            row.id: row
            for row in self.db.query(User).filter(User.id.in_({item.reviewed_by for item in rows if item.reviewed_by} or [-1]))
        }
        reviewer_names = {}
        for user in reviewers.values():
            person = self.db.get(Employee, user.employee_id) if user.employee_id else None
            reviewer_names[user.id] = person.name if person and person.name else user.email
        items = []
        for row in rows:
            employee = employees.get(row.employee_id)
            items.append(
                {
                    "schedule_id": row.id,
                    "employee_id": row.employee_id,
                    "employee_name": employee.name if employee else "Employee",
                    "week_start": row.week_start.isoformat(),
                    "status": row.status,
                    "is_late_submission": row.is_late_submission,
                    "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
                    "reviewed_by": reviewer_names.get(row.reviewed_by),
                    "reviewed_at": format_pkt(row.reviewed_at) if row.reviewed_at else None,
                    "review_note": row.review_note,
                    "days": [self._day_payload(day) for day in sorted(row.days, key=lambda item: item.work_date)],
                    "diff": self._diff(row),
                }
            )
        pending_count = self.db.query(WeeklySchedule).filter(WeeklySchedule.status == "pending").count()
        return {
            "count": pending_count,
            "pending_count": pending_count,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
            "items": items,
        }

    def missing(self) -> dict:
        today = today_pkt()
        upcoming, week_end = next_week_range(today)
        local = to_pkt(now_utc())
        reminder = self._clock(self.settings.get("schedule_reminder_sunday", "18:00"))
        show = local.weekday() == 6 and local.time() >= reminder
        covered = {
            row.employee_id
            for row in self.db.query(WeeklySchedule).filter(
                WeeklySchedule.week_start == upcoming,
                WeeklySchedule.status.in_(("pending", "approved")),
            )
        }
        people = []
        for employee in self.db.query(Employee).filter(Employee.status == "active").order_by(Employee.name):
            if employee.id not in covered:
                people.append({"employee_id": employee.id, "name": employee.name, "job_title": employee.job_title})
        return {
            "week_start": upcoming.isoformat(),
            "week_end": week_end.isoformat(),
            "show_missing": show or bool(people),
            "sunday_evening": show,
            "employees": people,
        }

    def remind_missing(self, admin: User) -> dict:
        payload = self.missing()
        sent = 0
        for person in payload["employees"]:
            user = self._employee_user(person["employee_id"])
            if not user:
                continue
            self.notifications.create(
                user.id,
                "Schedule needed",
                f"Submit your schedule for the week of {payload['week_start']} .",
                "schedule",
                "/employee/schedule",
            )
            sent += 1
        self.audit.log("schedule_reminder_sent", admin, "weekly_schedule", None, None, {"sent": sent, "week_start": payload["week_start"]})
        return {"sent": sent}

    def default_preview(self) -> dict:
        today = today_pkt()
        upcoming, _ = next_week_range(today)
        missing = self.missing()["employees"]
        return {
            "week_start": upcoming.isoformat(),
            "days": self.template_days(upcoming),
            "employees": missing,
            "gate_enabled": self.settings.get_bool("schedule_gate_enabled"),
        }

    def create_defaults(self, admin: User, confirm: bool) -> dict:
        if not confirm:
            raise HTTPException(status_code=400, detail={"code": "CONFIRM_REQUIRED", "message": "Confirm the preview before creating schedules."})
        preview = self.default_preview()
        week_start = date.fromisoformat(preview["week_start"])
        created = []
        for person in preview["employees"]:
            if self._latest(person["employee_id"], week_start, ("pending", "approved")):
                continue
            self.admin_edit(admin, person["employee_id"], week_start, preview["days"], "Default week created by an admin")
            created.append(person["employee_id"])
        return {"created": created, "week_start": preview["week_start"], "gate_enabled": False}

    def send_due_reminders(self) -> int:
        local = to_pkt(now_utc())
        slots = (
            (4, self._clock(self.settings.get("schedule_reminder_friday", "17:00")), "friday"),
            (6, self._clock(self.settings.get("schedule_reminder_sunday", "18:00")), "sunday"),
        )
        sent = 0
        for weekday, clock, kind in slots:
            if local.weekday() != weekday or local.time() < clock:
                continue
            key = f"schedule_reminder_{kind}_{local.date().isoformat()}"
            if self.db.query(SystemSetting).filter(SystemSetting.key == key).first():
                continue
            for person in self.missing()["employees"]:
                user = self._employee_user(person["employee_id"])
                if not user:
                    continue
                self.notifications.create(
                    user.id,
                    "Schedule reminder",
                    "Submit next week's schedule. Sunday 9:00 PM PKT is the deadline.",
                    "schedule",
                    "/employee/schedule",
                )
                sent += 1
            self.db.add(SystemSetting(key=key, value="sent", description="Schedule reminder stamp"))
        upcoming, _week_end = next_week_range(local.date())
        if local > self._deadline(upcoming):
            stamp = f"schedule_missed_admin_{upcoming.isoformat()}"
            if not self.db.query(SystemSetting).filter(SystemSetting.key == stamp).first():
                missing = self.missing()["employees"]
                if missing:
                    names = ", ".join(person["name"] for person in missing[:12])
                    self.notifications.notify_admins(
                        "Schedules missing",
                        f"{len(missing)} employees have no schedule for the week of {upcoming.isoformat()}: {names}.",
                        "schedule",
                        "/admin/schedules",
                    )
                self.db.add(SystemSetting(key=stamp, value="sent", description="Admin notice for a missed weekly schedule"))
        return sent

    def can_read(self, user: User, employee_id: int) -> bool:
        if user.role == "admin" or user.employee_id == employee_id:
            return True
        if not user.employee_id:
            return False
        return HierarchyService(self.db).leads(user.employee_id, employee_id)

    def read_for(self, user: User, employee_id: int) -> dict:
        if not self.can_read(user, employee_id):
            raise HTTPException(status_code=403, detail="You cannot view this schedule")
        if user.role != "admin" and user.employee_id != employee_id:
            page = self.employee_page(employee_id)
            for key in ("current_week", "next_week"):
                page[key]["editable"] = False
                page[key]["locked"] = True
            return page
        return self.employee_page(employee_id)

    def add_holiday(self, admin: User, holiday_date: date, name: str) -> dict:
        existing = self.db.query(Holiday).filter(Holiday.holiday_date == holiday_date).first()
        if existing:
            existing.name = name.strip()
            row = existing
        else:
            row = Holiday(holiday_date=holiday_date, name=name.strip())
            self.db.add(row)
            self.db.flush()
        self.audit.log("holiday_saved", admin, "holiday", row.id, None, {"date": holiday_date.isoformat(), "name": name.strip()})
        return {"id": row.id, "date": row.holiday_date.isoformat(), "name": row.name}

    def list_holidays(self) -> list[dict]:
        rows = self.db.query(Holiday).order_by(Holiday.holiday_date).all()
        return [{"id": row.id, "date": row.holiday_date.isoformat(), "name": row.name} for row in rows]

    def delete_holiday(self, admin: User, holiday_id: int) -> None:
        row = self.db.get(Holiday, holiday_id)
        if not row:
            raise HTTPException(status_code=404, detail="Holiday not found")
        self.audit.log("holiday_removed", admin, "holiday", row.id, {"date": row.holiday_date.isoformat()}, None)
        self.db.delete(row)
