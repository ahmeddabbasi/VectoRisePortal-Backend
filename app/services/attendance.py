from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.enums import AttendanceStatus, CheckEventType, ExceptionType
from app.models.time_session import TimeSession
from app.models.user import User
from app.models.work_schedule import WorkSchedule
from app.core.violations import raise_violation, violation
from app.services.audit import AuditService
from app.services.exceptions import ExceptionService
from app.services.notifications import NotificationService
from app.services.settings_service import SettingsService
from app.core.time import as_utc, as_utc_iso, format_clock, format_duration, format_pkt, now_utc, pkt_wall, schedule_wall, shift_bounds, today_pkt


class AttendanceService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)
        self.exceptions = ExceptionService(db)
        self.notifications = NotificationService(db)
        self.audit = AuditService(db)

    def _parse_time(self, value: str) -> time:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))

    def _get_schedule_for_date(self, employee_id: int, work_date: date) -> WorkSchedule | None:
        week_start = work_date - timedelta(days=work_date.weekday())
        return (
            self.db.query(WorkSchedule)
            .filter(
                WorkSchedule.employee_id == employee_id,
                WorkSchedule.week_start == week_start,
                WorkSchedule.day_of_week == work_date.weekday(),
            )
            .first()
        )

    def _expectation(self, employee_id: int, work_date: date) -> dict:
        from app.services.weekly_schedule import WeeklyScheduleService

        weekly = WeeklyScheduleService(self.db)
        day = weekly.approved_day(employee_id, work_date)
        gate = self.settings.get_bool("schedule_gate_enabled")
        carried = False
        if day is None and gate and self.settings.get_bool("schedule_carry_over"):
            day = weekly.carried_day(employee_id, work_date)
            carried = day is not None
        if day is not None and not day.is_working_day:
            if self.settings.get("off_day_check_in", "allow_and_flag") == "block":
                return {"block": "DAY_NOT_SCHEDULED"}
            start = day.start_time or self._parse_time(self.settings.get("default_start_time", "09:00"))
            end = day.end_time or self._parse_time(self.settings.get("default_end_time", "17:00"))
            return {
                "block": None,
                "unscheduled": True,
                "pre_schedule": False,
                "schedule_id": day.schedule_id,
                "start": start,
                "end": end,
                "early_window": True,
                "carried": carried,
            }
        if day is not None and day.start_time and day.end_time:
            return {
                "block": None,
                "unscheduled": False,
                "pre_schedule": False,
                "schedule_id": day.schedule_id,
                "start": day.start_time,
                "end": day.end_time,
                "early_window": True,
                "carried": carried,
            }
        if gate:
            return {"block": "SCHEDULE_NOT_APPROVED"}
        return {
            "block": None,
            "unscheduled": False,
            "pre_schedule": True,
            "schedule_id": None,
            "start": self._parse_time(self.settings.get("default_start_time", "09:00")),
            "end": self._parse_time(self.settings.get("default_end_time", "17:00")),
            "early_window": False,
            "carried": False,
        }

    def describe(self, record: AttendanceRecord | None, expectation: dict | None = None) -> dict:
        start = record.scheduled_start_time if record and record.scheduled_start_time else None
        end = record.scheduled_end_time if record and record.scheduled_end_time else None
        if not start and expectation and expectation.get("start"):
            start = expectation["start"].strftime("%H:%M")
            end = expectation["end"].strftime("%H:%M")
        scheduled = None
        if start and end:
            scheduled = f"Scheduled {format_clock(self._parse_time(start))} to {format_clock(self._parse_time(end))}"
        if not record or not record.check_in_at:
            return {"headline": "Not checked in", "detail": None, "scheduled": scheduled, "hours_label": None}
        headline = f"Checked in at {format_clock(pkt_wall(record.check_in_at).time())}"
        detail = None
        if record.unscheduled_day:
            detail = "Unscheduled day"
        elif record.minutes_late:
            detail = f"Late by {record.minutes_late} minute" if record.minutes_late == 1 else f"Late by {record.minutes_late} minutes"
        elif record.minutes_short:
            detail = f"Left {record.minutes_short} minutes early"
        elif record.overtime_minutes:
            detail = f"Overtime {format_duration(record.overtime_minutes)}"
        hours_label = format_duration(record.total_minutes)
        if record.check_out_at:
            from app.services.work_time import record_breakdown

            breakdown = record_breakdown(self.db, record)
            headline = f"Checked out at {breakdown['checkout_label']}"
            hours_label = breakdown["elapsed_label"]
        return {
            "headline": headline,
            "detail": detail,
            "scheduled": scheduled,
            "hours_label": hours_label,
        }

    def gate_view(self, employee_id: int) -> dict:
        from app.services.weekly_schedule import WeeklyScheduleService

        today = today_pkt()
        decision = self._expectation(employee_id, today)
        week = WeeklyScheduleService(self.db)._latest(employee_id, today - timedelta(days=today.weekday()), ("pending", "approved", "rejected"))
        state = "open"
        message = "Not checked in"
        if decision.get("block") == "SCHEDULE_NOT_APPROVED":
            state = week.status if week else "not_submitted"
            if state == "pending":
                message = "Your schedule is waiting for approval."
            elif state == "rejected":
                message = week.review_note or "Your schedule was rejected."
            else:
                state = "not_submitted"
                message = "Set an approved schedule before checking in."
        elif decision.get("block") == "DAY_NOT_SCHEDULED":
            state = "off"
            message = "Today is not a scheduled working day."
        elif decision.get("unscheduled"):
            state = "off"
            message = "Today is an off day. A check-in is sent to an admin for review."
        elif decision.get("start"):
            message = f"Scheduled {format_clock(decision['start'])} to {format_clock(decision['end'])}"
        return {
            "gate_enabled": self.settings.get_bool("schedule_gate_enabled"),
            "can_check_in": decision.get("block") is None,
            "state": state,
            "message": message,
            "review_note": week.review_note if week else None,
            "scheduled_label": f"{format_clock(decision['start'])} to {format_clock(decision['end'])}" if decision.get("start") else None,
        }

    def _scheduled_times(self, employee_id: int, work_date: date) -> tuple[datetime | None, datetime | None]:
        schedule = self._get_schedule_for_date(employee_id, work_date)
        if schedule and schedule.is_working_day and schedule.start_time and schedule.end_time:
            return (
                datetime.combine(work_date, schedule.start_time),
                datetime.combine(work_date, schedule.end_time),
            )
        start = self._parse_time(self.settings.get("default_start_time", "09:00"))
        end = self._parse_time(self.settings.get("default_end_time", "17:00"))
        return datetime.combine(work_date, start), datetime.combine(work_date, end)

    def _get_record(self, employee_id: int, work_date: date, for_update: bool = False) -> AttendanceRecord | None:
        q = self.db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.work_date == work_date,
        )
        if for_update:
            q = q.with_for_update()
        return q.first()

    def get_or_create_record(self, employee_id: int, work_date: date | None = None) -> AttendanceRecord:
        work_date = work_date or today_pkt()
        record = self._get_record(employee_id, work_date)
        if record:
            return record
        scheduled_start, scheduled_end = self._scheduled_times(employee_id, work_date)
        record = AttendanceRecord(
            employee_id=employee_id,
            work_date=work_date,
            scheduled_start=scheduled_start,
            scheduled_end=scheduled_end,
            status=AttendanceStatus.INCOMPLETE,
        )
        self.db.add(record)
        self.db.flush()
        return record

    def open_check_in(self, employee_id: int) -> AttendanceRecord | None:
        return (
            self.db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.employee_id == employee_id,
                AttendanceRecord.check_in_at.isnot(None),
                AttendanceRecord.check_out_at.is_(None),
            )
            .order_by(AttendanceRecord.work_date.desc(), AttendanceRecord.id.desc())
            .first()
        )

    def previous_open_checkout(self, employee_id: int, work_date: date) -> AttendanceRecord | None:
        record = self.open_check_in(employee_id)
        if record and record.work_date < work_date:
            return record
        return None

    def shift_still_running(self, record: AttendanceRecord, now: datetime | None = None) -> bool:
        if not record.check_in_at or record.check_out_at or not record.scheduled_end_time:
            return False
        start = self._parse_time(record.scheduled_start_time or record.scheduled_end_time)
        end = self._parse_time(record.scheduled_end_time)
        _start_at, end_at, _minutes, _overnight = shift_bounds(record.work_date, start, end)
        grace = record.grace_minutes if record.grace_minutes is not None else self.settings.get_int("check_out_grace_minutes", 15)
        buffer = self.settings.get_int("open_shift_buffer_minutes", 120)
        return pkt_wall(now or now_utc()) < end_at + timedelta(minutes=grace + buffer)

    def check_in(self, employee: Employee, user: User | None = None) -> dict:
        now = now_utc()
        work_date = today_pkt()
        previous = self.previous_open_checkout(employee.id, work_date)
        if previous:
            raise_violation(
                self.db,
                "CHECKOUT_REQUIRED_FIRST",
                status_code=403,
                message=f"You have an open check-in from {format_pkt(previous.check_in_at)}. Please check out first.",
            )
        record = self._get_record(employee.id, work_date, for_update=True)
        if record and record.check_in_at:
            raise_violation(self.db, "already_checked_in", status_code=400)
        decision = self._expectation(employee.id, work_date)
        if decision.get("block") == "SCHEDULE_NOT_APPROVED":
            self.exceptions.create(
                employee.id,
                ExceptionType.SCHEDULE_NOT_APPROVED,
                "No approved schedule",
                f"Check-in on {work_date.isoformat()} has no approved schedule.",
                "schedule_day",
                int(work_date.strftime("%Y%m%d")),
            )
            raise_violation(self.db, "SCHEDULE_NOT_APPROVED", status_code=403, commit=True)
        if decision.get("block") == "DAY_NOT_SCHEDULED":
            raise_violation(self.db, "DAY_NOT_SCHEDULED", status_code=403)
        if not record:
            record = self.get_or_create_record(employee.id, work_date)
            record = self._get_record(employee.id, work_date, for_update=True) or record

        grace = self.settings.get_int("check_in_grace_minutes", 15)
        start, end, _span, _overnight = shift_bounds(work_date, decision["start"], decision["end"])
        arrived = pkt_wall(now)
        opens = start - timedelta(minutes=self.settings.get_int("early_check_in_minutes", 60))
        if decision.get("early_window") and arrived < opens:
            raise_violation(
                self.db,
                "CHECK_IN_TOO_EARLY",
                status_code=403,
                message=f"Check-in opens at {format_clock(opens.time())}.",
            )

        minutes_late = 0
        if decision.get("unscheduled"):
            check_in_status = "unscheduled"
        elif arrived <= start + timedelta(minutes=grace):
            check_in_status = AttendanceStatus.ON_TIME
        else:
            check_in_status = AttendanceStatus.LATE
            minutes_late = int((arrived - start).total_seconds() // 60)
            self.exceptions.create(
                employee.id,
                ExceptionType.LATE_CHECK_IN,
                "Late check-in",
                f"Checked in at {format_clock(arrived.time())} PKT, {minutes_late} minutes after the scheduled start.",
                "attendance_record",
                record.id,
            )
            if user:
                self.notifications.create(
                    user.id,
                    "Late check-in recorded",
                    f"You checked in {minutes_late} minutes after the scheduled start.",
                    "attendance",
                    "/employee/attendance",
                )

        record.scheduled_start = start
        record.scheduled_end = end
        record.scheduled_start_time = decision["start"].strftime("%H:%M")
        record.scheduled_end_time = decision["end"].strftime("%H:%M")
        record.weekly_schedule_id = decision.get("schedule_id")
        record.grace_minutes = grace
        record.pre_schedule = decision.get("pre_schedule")
        record.unscheduled_day = bool(decision.get("unscheduled"))
        record.minutes_late = minutes_late or None
        record.check_in_at = now
        record.check_in_status = check_in_status
        record.status = check_in_status if check_in_status != AttendanceStatus.ON_TIME else AttendanceStatus.ON_TIME
        if decision.get("unscheduled"):
            self.exceptions.create(
                employee.id,
                ExceptionType.UNSCHEDULED_CHECK_IN,
                "Unscheduled day",
                f"Check-in on an off day, {work_date.isoformat()}.",
                "attendance_record",
                record.id,
            )

        session = TimeSession(
            employee_id=employee.id,
            attendance_record_id=record.id,
            session_type=CheckEventType.CHECK_IN,
            started_at=now,
        )
        self.db.add(session)
        if user:
            self.audit.log("check_in", user, "attendance_record", record.id, None, {"check_in_at": now.isoformat()})
        from app.services.presence import PresenceService

        PresenceService(self.db).on_check_in(employee, record, now)
        self.db.flush()
        copy = self.describe(record)
        result = {"record": record, "status": check_in_status, "session": session, **copy}
        if check_in_status == AttendanceStatus.LATE:
            result["notice"] = violation("late_check_in")
        return result

    def check_out(self, employee: Employee, user: User | None = None) -> dict:
        now = now_utc()
        record = self.open_check_in(employee.id)
        if record:
            record = self._get_record(employee.id, record.work_date, for_update=True) or record
        if not record or not record.check_in_at:
            raise_violation(self.db, "must_check_in_first", status_code=400)
        if record.check_out_at:
            raise_violation(self.db, "already_checked_out", status_code=400)

        grace = record.grace_minutes if record.grace_minutes is not None else self.settings.get_int("check_out_grace_minutes", 15)
        start_clock = self._parse_time(record.scheduled_start_time or self.settings.get("default_start_time", "09:00"))
        end_clock = self._parse_time(record.scheduled_end_time or self.settings.get("default_end_time", "17:00"))
        _start_at, end, _span, overnight = shift_bounds(record.work_date, start_clock, end_clock)
        left = pkt_wall(now)
        notice = None
        record.minutes_short = None
        record.overtime_minutes = None
        record.late_checkout = False
        if left < end - timedelta(minutes=grace):
            checkout_status = AttendanceStatus.EARLY
            record.minutes_short = int((end - left).total_seconds() // 60)
            notice = violation("early_check_out")
        else:
            checkout_status = AttendanceStatus.ON_TIME
            if left > end:
                record.overtime_minutes = int((left - end).total_seconds() // 60)

        threshold = self.settings.get_int("late_checkout_threshold_minutes", 60)
        cap = self.settings.get_int("overtime_cap_minutes", 120)
        forgotten = left.date() > end.date()
        record.late_checkout = bool(forgotten or left > end + timedelta(minutes=threshold))
        arrived = pkt_wall(record.check_in_at)
        actual = int((left - arrived).total_seconds() // 60) if left > arrived else 0
        if record.late_checkout:
            counted_end = min(left, end + timedelta(minutes=cap))
            counted = int((counted_end - arrived).total_seconds() // 60) if counted_end > arrived else 0
            record.counted_minutes = max(0, counted)
            record.unverified_minutes = max(0, actual - record.counted_minutes)
            record.review_status = "pending" if record.unverified_minutes else "accepted"
            record.total_minutes = record.counted_minutes
            self.exceptions.create(
                employee.id,
                ExceptionType.LATE_CHECK_OUT,
                "Late check-out",
                f"Checked out at {format_pkt(now)}. The shift ended at {format_clock(end.time())} PKT{' +1 day' if overnight else ''}.",
                "attendance_record",
                record.id,
                notify_admins=False,
            )
            self.notifications.notify_admins(
                "Late check-out",
                f"{employee.name} checked out at {format_pkt(now)}. Scheduled end {format_clock(end.time())} PKT{' +1 day' if overnight else ''}.",
                "attendance",
                "/admin/attendance",
            )
        else:
            record.counted_minutes = actual
            record.unverified_minutes = 0
            record.review_status = None
            record.total_minutes = actual

        record.check_out_at = now
        record.check_out_status = "late_checkout" if record.late_checkout else checkout_status

        open_session = (
            self.db.query(TimeSession)
            .filter(
                TimeSession.employee_id == employee.id,
                TimeSession.attendance_record_id == record.id,
                TimeSession.ended_at.is_(None),
            )
            .first()
        )
        if open_session:
            open_session.ended_at = now
            open_session.duration_minutes = int((as_utc(now) - as_utc(open_session.started_at)).total_seconds() // 60)

        if user:
            self.audit.log("check_out", user, "attendance_record", record.id, None, {"check_out_at": now.isoformat()})
        from app.services.presence import PresenceService

        PresenceService(self.db).on_check_out(employee, record, now)
        self.db.flush()
        result = {"record": record, "status": checkout_status, **self.describe(record)}
        if notice:
            result["notice"] = notice
        return result

    def admin_correct(
        self,
        record_id: int,
        admin: User,
        check_in_at: datetime | None = None,
        check_out_at: datetime | None = None,
        status: str | None = None,
        reason: str = "",
    ):
        record = self.db.get(AttendanceRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="Attendance record not found")
        previous = {
            "check_in_at": record.check_in_at.isoformat() if record.check_in_at else None,
            "check_out_at": record.check_out_at.isoformat() if record.check_out_at else None,
            "status": record.status,
        }
        if check_in_at:
            record.check_in_at = as_utc(check_in_at)
        if check_out_at:
            record.check_out_at = as_utc(check_out_at)
        if record.check_in_at and record.check_out_at and as_utc(record.check_out_at) <= as_utc(record.check_in_at):
            raise HTTPException(status_code=422, detail="Check-out must be after check-in")
        if record.check_in_at and record.check_out_at:
            record.total_minutes = int((as_utc(record.check_out_at) - as_utc(record.check_in_at)).total_seconds() // 60)
            derived = self._status_after_checkout(record)
            record.status = derived if not status or status == AttendanceStatus.INCOMPLETE else status
            self._close_recorded_day(record)
        elif status:
            record.status = status
        record.is_corrected = True
        record.corrected_by = admin.id
        record.correction_reason = reason
        self.audit.log("attendance_corrected", admin, "attendance_record", record.id, previous, {
            "check_in_at": record.check_in_at.isoformat() if record.check_in_at else None,
            "check_out_at": record.check_out_at.isoformat() if record.check_out_at else None,
            "status": record.status,
        }, reason)
        return record

    def review_extra(self, record_id: int, admin: User, action: str, reason: str, minutes: int | None = None) -> AttendanceRecord:
        if action not in {"accept", "adjust", "reject"}:
            raise HTTPException(status_code=400, detail="Choose accept, adjust, or reject")
        if not reason or not reason.strip():
            raise HTTPException(status_code=400, detail="A reason is required")
        record = self.db.get(AttendanceRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="Attendance record not found")
        previous = {"review_status": record.review_status, "counted_minutes": record.counted_minutes, "unverified_minutes": record.unverified_minutes}
        if action == "accept":
            record.total_minutes = (record.counted_minutes or 0) + (record.unverified_minutes or 0)
            record.counted_minutes = record.total_minutes
            record.unverified_minutes = 0
            record.review_status = "accepted"
        elif action == "reject":
            record.review_status = "rejected"
        else:
            if minutes is None or minutes < 0:
                raise HTTPException(status_code=400, detail="Enter the minutes to count")
            record.counted_minutes = minutes
            record.total_minutes = minutes
            record.unverified_minutes = 0
            record.review_status = "adjusted"
        self.audit.log("late_checkout_reviewed", admin, "attendance_record", record.id, previous, {"action": action, "review_status": record.review_status, "counted_minutes": record.counted_minutes}, reason.strip())
        self.db.flush()
        return record

    def _status_after_checkout(self, record: AttendanceRecord) -> str:
        start_clock = (record.scheduled_start_time or self.settings.get("default_start_time", "09:00"))[:5]
        end_clock = (record.scheduled_end_time or self.settings.get("default_end_time", "17:00"))[:5]
        _start_at, end, _span, _overnight = shift_bounds(record.work_date, self._parse_time(start_clock), self._parse_time(end_clock))
        left = pkt_wall(record.check_out_at)
        grace = record.grace_minutes if record.grace_minutes is not None else self.settings.get_int("check_out_grace_minutes", 15)
        record.minutes_short = None
        record.overtime_minutes = None
        if left < end - timedelta(minutes=grace):
            record.minutes_short = int((end - left).total_seconds() // 60)
            record.check_out_status = AttendanceStatus.EARLY
        else:
            record.check_out_status = AttendanceStatus.ON_TIME
            if left > end:
                record.overtime_minutes = int((left - end).total_seconds() // 60)
        if record.check_in_status == AttendanceStatus.LATE or (record.minutes_late or 0) > 0:
            return AttendanceStatus.LATE
        if record.minutes_short:
            return AttendanceStatus.EARLY
        return AttendanceStatus.ON_TIME

    def _close_recorded_day(self, record: AttendanceRecord) -> None:
        when = as_utc(record.check_out_at)
        open_session = (
            self.db.query(TimeSession)
            .filter(
                TimeSession.employee_id == record.employee_id,
                TimeSession.attendance_record_id == record.id,
                TimeSession.ended_at.is_(None),
            )
            .first()
        )
        if open_session and open_session.started_at:
            open_session.ended_at = when
            open_session.duration_minutes = max(0, int((when - as_utc(open_session.started_at)).total_seconds() // 60))
        employee = self.db.get(Employee, record.employee_id)
        if employee:
            from app.services.presence import PresenceService

            PresenceService(self.db).on_check_out(employee, record, when)

    def list_records(self, employee_id: int | None = None, start: date | None = None, end: date | None = None):
        q = self.db.query(AttendanceRecord)
        if employee_id:
            q = q.filter(AttendanceRecord.employee_id == employee_id)
        if start:
            q = q.filter(AttendanceRecord.work_date >= start)
        if end:
            q = q.filter(AttendanceRecord.work_date <= end)
        return q.order_by(AttendanceRecord.work_date.desc()).all()

    def today_summary(self) -> dict:
        today = today_pkt()
        records = self.db.query(AttendanceRecord).filter(AttendanceRecord.work_date == today).all()
        total_employees = self.db.query(Employee).filter(Employee.status == "active").count()
        present = sum(1 for r in records if r.check_in_at)
        late = sum(1 for r in records if r.check_in_status == AttendanceStatus.LATE)
        missing_checkout = sum(1 for r in records if r.check_in_at and not r.check_out_at)
        absent = sum(1 for r in records if r.status == AttendanceStatus.ABSENT)
        working = sum(1 for r in records if r.check_in_at and not r.check_out_at)
        return {
            "date": today.isoformat(),
            "total_employees": total_employees,
            "present": present,
            "absent": absent,
            "late": late,
            "currently_working": working,
            "missing_checkout": missing_checkout,
        }

    def today_summary_merged(self) -> dict:
        from sqlalchemy import case, func, literal, select, union_all

        today = today_pkt()
        rows = self.db.execute(
            union_all(
                select(
                    literal("total").label("metric"),
                    func.count(Employee.id).label("value"),
                ).where(Employee.status == "active"),
                select(
                    literal("present").label("metric"),
                    func.coalesce(func.sum(case((AttendanceRecord.check_in_at.isnot(None), 1), else_=0)), 0),
                ).where(AttendanceRecord.work_date == today),
                select(
                    literal("late").label("metric"),
                    func.coalesce(func.sum(case((AttendanceRecord.check_in_status == AttendanceStatus.LATE, 1), else_=0)), 0),
                ).where(AttendanceRecord.work_date == today),
                select(
                    literal("absent").label("metric"),
                    func.coalesce(func.sum(case((AttendanceRecord.status == AttendanceStatus.ABSENT, 1), else_=0)), 0),
                ).where(AttendanceRecord.work_date == today),
                select(
                    literal("working").label("metric"),
                    func.coalesce(func.sum(case((AttendanceRecord.check_in_at.isnot(None) & AttendanceRecord.check_out_at.is_(None), 1), else_=0)), 0),
                ).where(AttendanceRecord.work_date == today),
            )
        ).all()
        values = {metric: int(value or 0) for metric, value in rows}
        working = values.get("working", 0)
        return {
            "date": today.isoformat(),
            "total_employees": values.get("total", 0),
            "present": values.get("present", 0),
            "absent": values.get("absent", 0),
            "late": values.get("late", 0),
            "currently_working": working,
            "missing_checkout": working,
        }

    def mark_on_leave(self, employee_id: int, work_date: date, admin: User, reason: str) -> AttendanceRecord:
        record = self.get_or_create_record(employee_id, work_date)
        if record.check_in_at:
            raise HTTPException(status_code=400, detail="This day already has a check-in")
        record.status = AttendanceStatus.ON_LEAVE
        record.notes = reason
        record.is_corrected = True
        record.corrected_by = admin.id
        record.correction_reason = reason
        self.audit.log("attendance_on_leave", admin, "attendance_record", record.id, None, {"work_date": work_date.isoformat()}, reason)
        return record

    def preview_work_date_backfill(self) -> dict:
        rows = self.db.query(AttendanceRecord).filter(AttendanceRecord.check_in_at.isnot(None)).all()
        grouped: dict[tuple[int, date], list[int]] = {}
        samples = []
        changes = 0
        for row in rows:
            pkt_date = pkt_wall(row.check_in_at).date()
            grouped.setdefault((row.employee_id, pkt_date), []).append(row.id)
            changed = row.work_date != pkt_date
            if changed:
                changes += 1
            if len(samples) < 8:
                samples.append(
                    {
                        "id": row.id,
                        "employee_id": row.employee_id,
                        "before": row.work_date.isoformat(),
                        "after": pkt_date.isoformat(),
                        "check_in_at": as_utc_iso(row.check_in_at),
                        "changes": changed,
                    }
                )
        collisions = [
            {"employee_id": employee_id, "work_date": day.isoformat(), "ids": ids}
            for (employee_id, day), ids in grouped.items()
            if len(ids) > 1
        ]
        return {"samples": samples, "would_change": changes, "collisions": collisions, "applied": False}
