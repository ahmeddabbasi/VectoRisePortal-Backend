from datetime import date

from sqlalchemy.orm import Session

from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.enums import AttendanceStatus, ExceptionType
from app.models.system_setting import SystemSetting
from app.models.weekly_schedule import Holiday
from app.services.attendance import AttendanceService
from app.services.exceptions import ExceptionService
from app.services.settings_service import SettingsService
from app.services.weekly_schedule import WeeklyScheduleService
from app.core.time import days_due, now_utc, today_pkt


class AttendanceJobService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)
        self.exceptions = ExceptionService(db)

    def _cutoff(self) -> tuple[int, int]:
        raw = self.settings.get("eod_cutoff_time", "23:59")
        hour, minute = raw.split(":")
        return int(hour), int(minute)

    def pending_days(self) -> list[date]:
        row = self.db.query(SystemSetting).filter(SystemSetting.key == "daily_jobs_last_pkt_date").one_or_none()
        last = date.fromisoformat(row.value) if row and row.value else None
        hour, minute = self._cutoff()
        return days_due(now_utc(), last, hour, minute)

    def process_end_of_day(self, work_date: date | None = None) -> dict:
        work_date = work_date or today_pkt()
        employees = self.db.query(Employee).filter(Employee.status == "active").all()
        policy = self.settings.get("incomplete_attendance_policy", "incomplete")
        holiday = self.db.query(Holiday).filter(Holiday.holiday_date == work_date).first()
        weekly = WeeklyScheduleService(self.db)
        created = 0
        skipped = []
        no_schedule = []

        for employee in employees:
            record = (
                self.db.query(AttendanceRecord)
                .filter(AttendanceRecord.employee_id == employee.id, AttendanceRecord.work_date == work_date)
                .first()
            )
            if holiday or (record and record.status == AttendanceStatus.ON_LEAVE):
                skipped.append(employee.id)
                continue
            day = weekly.approved_day(employee.id, work_date)
            if day is None:
                no_schedule.append(employee.id)
                continue
            if not day.is_working_day:
                skipped.append(employee.id)
                continue
            attendance = AttendanceService(self.db)
            open_record = attendance.open_check_in(employee.id)
            if open_record and attendance.shift_still_running(open_record):
                skipped.append(employee.id)
                continue
            if record and record.check_in_at and not record.check_out_at:
                if attendance.shift_still_running(record):
                    skipped.append(employee.id)
                    continue
                result = self.exceptions.create(
                    employee.id,
                    ExceptionType.MISSING_CHECK_OUT,
                    "Missing checkout",
                    f"No checkout recorded for {work_date.isoformat()}",
                    "attendance_record",
                    record.id,
                )
                record.status = AttendanceStatus.INCOMPLETE
                if result.created:
                    created += 1
                continue
            if record and record.check_in_at:
                continue
            if record and record.status == AttendanceStatus.ON_LEAVE:
                skipped.append(employee.id)
                continue
            if not record:
                record = attendance.get_or_create_record(employee.id, work_date)
            status = AttendanceStatus.ABSENT if policy == "absent" else AttendanceStatus.INCOMPLETE
            record.status = status
            record.weekly_schedule_id = day.schedule_id
            record.scheduled_start_time = day.start_time.strftime("%H:%M") if day.start_time else None
            record.scheduled_end_time = day.end_time.strftime("%H:%M") if day.end_time else None
            record.pre_schedule = False
            result = self.exceptions.create(
                employee.id,
                ExceptionType.MISSING_CHECK_IN,
                "Missing attendance",
                f"No check-in recorded for {work_date.isoformat()}",
                "attendance_record",
                record.id,
            )
            if result.created:
                created += 1

        return {
            "date": work_date.isoformat(),
            "exceptions_created": created,
            "skipped": skipped,
            "no_schedule": no_schedule,
        }

    def run_daily_jobs(self) -> dict:
        from app.services.schedule import ScheduleService

        pending = self.pending_days()
        processed = [self.process_end_of_day(day) for day in pending]
        locked = ScheduleService(self.db).lock_expired_schedules()
        reminders = WeeklyScheduleService(self.db).send_due_reminders()
        last = pending[-1].isoformat() if pending else None
        return {"schedules_locked": len(locked), "attendance": processed, "reminders": reminders, "last_pkt_date": last}
