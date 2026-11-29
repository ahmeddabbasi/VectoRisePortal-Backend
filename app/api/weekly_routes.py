import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_admin, require_employee
from app.core.time import format_pkt
from app.database import get_db
from app.models.employee import Employee
from app.models.user import User
from app.services.attendance import AttendanceService
from app.services.weekly_schedule import WeeklyScheduleService

employee_router = APIRouter(prefix="/api/employee/weekly-schedule", tags=["weekly-schedule"])
admin_router = APIRouter(prefix="/api/hrm/weekly-schedules", tags=["weekly-schedule"])
holiday_router = APIRouter(prefix="/api/hrm/holidays", tags=["holidays"])


class DayIn(BaseModel):
    work_date: date
    is_working_day: bool = True
    start_time: str | None = None
    end_time: str | None = None


class SubmitIn(BaseModel):
    week_start: date
    days: list[DayIn] = Field(min_length=1, max_length=7)


class RejectIn(BaseModel):
    note: str


class BulkIn(BaseModel):
    schedule_ids: list[int] = Field(min_length=1)
    confirm: bool = False


class AdminEditIn(BaseModel):
    employee_id: int
    week_start: date
    days: list[DayIn]
    note: str = ""


class ConfirmIn(BaseModel):
    confirm: bool = False


class HolidayIn(BaseModel):
    date: date
    name: str = Field(min_length=1, max_length=120)


class LeaveIn(BaseModel):
    employee_id: int
    work_date: date
    reason: str = Field(min_length=1, max_length=500)


def _employee(user: User, db: Session) -> Employee:
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="No employee profile linked")
    employee = db.get(Employee, user.employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    return employee


@employee_router.get("")
def my_weekly_schedule(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    return WeeklyScheduleService(db).employee_page(employee.id)


@employee_router.post("")
def submit_weekly_schedule(payload: SubmitIn, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    result = WeeklyScheduleService(db).submit(employee, user, payload.week_start, [day.model_dump() for day in payload.days])
    db.commit()
    return result


@employee_router.post("/{schedule_id}/withdraw")
def withdraw_weekly_schedule(schedule_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    result = WeeklyScheduleService(db).withdraw(employee, user, schedule_id)
    db.commit()
    return result


@admin_router.get("")
def approval_queue(
    status: str = Query("all"),
    search: str = Query(""),
    week: date | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return WeeklyScheduleService(db).list_reviews(status, search, week, page, page_size)


@admin_router.get("/missing")
def missing_schedules(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return WeeklyScheduleService(db).missing()


@admin_router.post("/remind")
def remind_missing(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).remind_missing(admin)
    db.commit()
    return result


@admin_router.get("/default-preview")
def default_preview(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return WeeklyScheduleService(db).default_preview()


@admin_router.post("/default-create")
def default_create(payload: ConfirmIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).create_defaults(admin, payload.confirm)
    db.commit()
    return result


@admin_router.post("/bulk-approve")
def bulk_approve(payload: BulkIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail={"code": "CONFIRM_REQUIRED", "message": "Confirm before approving these schedules."})
    result = WeeklyScheduleService(db).bulk_approve(admin, payload.schedule_ids)
    db.commit()
    return result


@admin_router.post("/admin-edit")
def admin_edit(payload: AdminEditIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).admin_edit(admin, payload.employee_id, payload.week_start, [day.model_dump() for day in payload.days], payload.note)
    db.commit()
    return result


@admin_router.post("/{schedule_id}/approve")
def approve_schedule(schedule_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).approve(admin, schedule_id)
    db.commit()
    return result


@admin_router.post("/{schedule_id}/reject")
def reject_schedule(schedule_id: int, payload: RejectIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).reject(admin, schedule_id, payload.note)
    db.commit()
    return result


@holiday_router.get("")
def list_holidays(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return WeeklyScheduleService(db).list_holidays()


@holiday_router.post("")
def save_holiday(payload: HolidayIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    result = WeeklyScheduleService(db).add_holiday(admin, payload.date, payload.name)
    db.commit()
    return result


@holiday_router.delete("/{holiday_id}")
def remove_holiday(holiday_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    WeeklyScheduleService(db).delete_holiday(admin, holiday_id)
    db.commit()
    return {"status": "removed"}


leave_router = APIRouter(prefix="/api/hrm/attendance", tags=["attendance"])


@leave_router.post("/leave")
def mark_leave(payload: LeaveIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    record = AttendanceService(db).mark_on_leave(payload.employee_id, payload.work_date, admin, payload.reason)
    db.commit()
    return {"id": record.id, "status": record.status, "work_date": record.work_date.isoformat()}


@leave_router.get("/work-date-preview")
def work_date_preview(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return AttendanceService(db).preview_work_date_backfill()


def _csv_cell(value) -> str:
    text = "" if value is None else str(value)
    if text[:1] in {"=", "+", "-", "@", "\t", "\r"}:
        return "'" + text
    return text


@leave_router.get("/export.csv")
def export_attendance(
    start: date | None = None,
    end: date | None = None,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    service = AttendanceService(db)
    records = service.list_records(start=start, end=end)
    names = {row.id: row.name for row in db.query(Employee).all()}

    def generate():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["Employee", "Date (PKT)", "Check-in (PKT)", "Check-out (PKT)", "Hours", "Status", "Scheduled"])
        yield buffer.getvalue()
        for record in records:
            copy = service.describe(record)
            buffer.seek(0)
            buffer.truncate(0)
            writer.writerow(
                [
                    _csv_cell(names.get(record.employee_id, "")),
                    _csv_cell(record.work_date.isoformat()),
                    _csv_cell(format_pkt(record.check_in_at).replace(" PKT", "") if record.check_in_at else ""),
                    _csv_cell(format_pkt(record.check_out_at).replace(" PKT", "") if record.check_out_at else ""),
                    _csv_cell(copy["hours_label"] or ""),
                    _csv_cell(record.status),
                    _csv_cell(copy["scheduled"] or ""),
                ]
            )
            yield buffer.getvalue()

    return StreamingResponse(generate(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=attendance.csv"})


@employee_router.get("/read/{employee_id}")
def read_schedule(employee_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return WeeklyScheduleService(db).read_for(user, employee_id)
