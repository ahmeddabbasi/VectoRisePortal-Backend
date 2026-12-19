from datetime import date

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import require_admin
from app.database import get_db
from app.models.task import Task
from app.models.task_checklist_item import TaskChecklistItem
from app.models.user import User
from app.models.employee import Employee
from app.models.schedule_change_request import ScheduleChangeRequest
from app.schemas.hrm import (
    AttendanceCorrect,
    AttendanceRecordEnriched,
    AttendanceRecordOut,
    ChecklistItemOut,
    ExceptionEnriched,
    ExceptionOut,
    ExceptionResolve,
    ScheduleChangeOut,
    ScheduleChangeReview,
    TaskCreate,
    TaskOut,
    TaskReject,
    TaskUpdate,
)
from app.services.attendance import AttendanceService
from app.services.exceptions import ExceptionService
from app.services.schedule import ScheduleService
from app.services.tasks import TaskService
from app.core.time import today_pkt

router = APIRouter(prefix="/api/hrm", tags=["hrm"])


def _employee_map(db: Session) -> dict[int, str]:
    return {e.id: e.name for e in db.query(Employee).all()}


@router.get("/attendance", response_model=list[AttendanceRecordEnriched])
def list_attendance(
    employee_id: int | None = None,
    start: date | None = None,
    end: date | None = None,
    limit: int = Query(500, le=2000),
    late_only: bool = False,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from datetime import timedelta

    names = _employee_map(db)
    if not start and not end:
        end = today_pkt()
        start = end - timedelta(days=90)
    service = AttendanceService(db)
    records = service.list_records(employee_id, start, end)
    if late_only:
        records = [row for row in records if row.late_checkout]
    records = records[:limit]
    from app.services.work_time import load_segments

    ids = sorted({row.employee_id for row in records})
    range_start = min((row.work_date for row in records), default=start)
    range_end = max((row.work_date for row in records), default=end)
    if ids and range_start and range_end:
        db.info["segment_map"] = load_segments(db, ids, range_start, range_end)
    result = []
    for record in records:
        out = AttendanceRecordEnriched.model_validate(record)
        copy = service.describe(record)
        out.employee_name = names.get(record.employee_id)
        out.hours_label = copy["hours_label"]
        out.attendance_text = copy["headline"]
        out.attendance_detail = copy["detail"]
        out.scheduled_label = copy["scheduled"]
        result.append(out)
    return result


@router.get("/attendance/summary")
def attendance_summary(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return AttendanceService(db).today_summary()


class ExtraReview(BaseModel):
    action: str
    reason: str
    minutes: int | None = None


@router.put("/attendance/{record_id}/review")
def review_late_checkout(record_id: int, payload: ExtraReview, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    record = AttendanceService(db).review_extra(record_id, admin, payload.action, payload.reason, payload.minutes)
    db.commit()
    return {"id": record.id, "review_status": record.review_status, "counted_minutes": record.counted_minutes}


@router.put("/attendance/{record_id}/correct")
def correct_attendance(record_id: int, payload: AttendanceCorrect, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    record = AttendanceService(db).admin_correct(
        record_id, admin, payload.check_in_at, payload.check_out_at, payload.status, payload.reason
    )
    db.commit()
    return AttendanceRecordOut.model_validate(record)


@router.get("/exceptions", response_model=list[ExceptionEnriched])
def list_exceptions(
    employee_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    names = _employee_map(db)
    records = ExceptionService(db).list_exceptions(employee_id, status)
    result = []
    for record in records:
        out = ExceptionEnriched.model_validate(record)
        out.employee_name = names.get(record.employee_id)
        result.append(out)
    return result


@router.post("/exceptions/{exception_id}/resolve")
def resolve_exception(exception_id: int, payload: ExceptionResolve, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    record = ExceptionService(db).resolve(exception_id, admin, payload.status, payload.admin_response)
    db.commit()
    return ExceptionOut.model_validate(record)


@router.get("/tasks", response_model=list[TaskOut])
def list_all_tasks(
    request: Request,
    employee_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/hrm/tasks", request.url.query)
    if cached is not None:
        return cached
    tasks = TaskService(db).list_tasks(employee_id, status)
    payload = [TaskService(db).present(task) for task in tasks]
    store_summary(user.id, "/api/hrm/tasks", request.url.query, payload)
    return payload


@router.post("/tasks/{task_id}/documents")
async def upload_admin_task_document(
    task_id: int,
    file: UploadFile = File(...),
    kind: str = Form("submission"),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    from fastapi import HTTPException
    from app.models.task_document import TaskDocument
    from app.services.activity_log import ActivityLogService
    from app.services.notifications import NotificationService
    from app.services.task_files import document_limits, limit_instruction_uploads, read_instruction_upload, read_submission_upload

    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if kind not in {"instruction", "submission"}:
        raise HTTPException(status_code=422, detail="Choose instruction or submission")
    _byte_limit, max_files = document_limits(db)
    existing = db.query(TaskDocument).filter(TaskDocument.task_id == task.id, TaskDocument.kind == kind).count()
    if existing >= max_files:
        raise HTTPException(status_code=400, detail=f"A task can have up to {max_files} {kind} files")
    limit_instruction_uploads(admin.id)
    saved = await (read_instruction_upload if kind == "instruction" else read_submission_upload)(task.id, file, db)
    doc = TaskDocument(task_id=task.id, uploaded_by_user_id=admin.id, **saved)
    db.add(doc)
    db.flush()
    ActivityLogService(db).document_uploaded(admin, task, doc)
    notes = NotificationService(db)
    if kind == "instruction":
        notes.notify_employee(task.assigned_employee_id, "New task instructions", f"An instruction file was added to {task.title}.", "document", "/employee/tasks")
    else:
        notes.notify_employee(task.assigned_employee_id, "Task file uploaded", f"A file was added to {task.title}.", "document", "/employee/tasks")
        if task.assigned_by_id and task.assigned_by_id != admin.id:
            assigner = db.get(User, task.assigned_by_id)
            if assigner and assigner.is_active:
                link = "/admin/tasks" if assigner.role == "admin" else "/employee/team"
                notes.create(assigner.id, "Task file uploaded", f"A file was added to {task.title}.", "document", link, to_account=True)
    db.commit()
    db.refresh(doc)
    return {"id": doc.id, "original_name": doc.original_name, "kind": doc.kind, "download_path": f"/api/media/tasks/{doc.stored_name}"}


@router.post("/tasks", response_model=TaskOut)
def create_task(payload: TaskCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    task = TaskService(db).create_task(payload.model_dump(), admin)
    db.commit()
    db.refresh(task)
    return TaskService(db).present(task)


@router.put("/tasks/{task_id}", response_model=TaskOut)
def update_task(task_id: int, payload: TaskUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    task = TaskService(db).update_task(task_id, payload.model_dump(exclude_unset=True), admin)
    db.commit()
    return TaskService(db).present(task)


@router.post("/tasks/{task_id}/approve", response_model=TaskOut)
def approve_task(task_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    task = TaskService(db).approve_task(task_id, admin)
    db.commit()
    return TaskService(db).present(task)


@router.post("/tasks/{task_id}/reject", response_model=TaskOut)
def reject_task(task_id: int, payload: TaskReject, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    task = TaskService(db).reject_task(task_id, admin, payload.reason)
    db.commit()
    return TaskService(db).present(task)


@router.get("/schedules")
def list_schedules(
    employee_id: int | None = None,
    week_start: date | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from app.models.work_schedule import WorkSchedule
    names = _employee_map(db)
    q = db.query(WorkSchedule)
    if employee_id:
        q = q.filter(WorkSchedule.employee_id == employee_id)
    if week_start:
        q = q.filter(WorkSchedule.week_start == week_start)
    rows = q.order_by(WorkSchedule.week_start.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "employee_id": r.employee_id,
            "employee_name": names.get(r.employee_id),
            "week_start": r.week_start,
            "day_of_week": r.day_of_week,
            "is_working_day": r.is_working_day,
            "start_time": r.start_time,
            "end_time": r.end_time,
            "break_minutes": r.break_minutes,
            "status": r.status,
            "notes": r.notes,
        }
        for r in rows
    ]


@router.post("/schedules/lock")
def lock_schedules(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    locked = ScheduleService(db).lock_expired_schedules()
    db.commit()
    return {"locked_count": len(locked)}


@router.get("/schedule-changes", response_model=list[ScheduleChangeOut])
def list_schedule_changes(
    status: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    names = _employee_map(db)
    q = db.query(ScheduleChangeRequest)
    if status:
        q = q.filter(ScheduleChangeRequest.status == status)
    rows = q.order_by(ScheduleChangeRequest.created_at.desc()).limit(100).all()
    result = []
    for row in rows:
        out = ScheduleChangeOut.model_validate(row)
        out.employee_name = names.get(row.employee_id)
        result.append(out)
    return result


@router.post("/schedule-changes/{request_id}/review")
def review_schedule_change(
    request_id: int,
    payload: ScheduleChangeReview,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    record = ScheduleService(db).review_change(request_id, admin, payload.status, payload.admin_response)
    db.commit()
    return ScheduleChangeOut.model_validate(record)


@router.post("/jobs/daily")
def run_daily_jobs(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    from app.services.attendance_jobs import AttendanceJobService
    from app.models.system_setting import SystemSetting

    result = AttendanceJobService(db).run_daily_jobs()
    last = result.get("last_pkt_date")
    if last:
        row = db.query(SystemSetting).filter(SystemSetting.key == "daily_jobs_last_pkt_date").one_or_none()
        if row is None:
            db.add(SystemSetting(key="daily_jobs_last_pkt_date", value=last, description="Last Pakistan date the daily jobs completed"))
        else:
            row.value = last
    db.commit()
    return result


@router.get("/reports")
def hrm_reports(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from datetime import timedelta

    from sqlalchemy import func

    from app.models.attendance_record import AttendanceRecord
    from app.models.performance_score import PerformanceScore

    today = today_pkt()
    week_ago = today - timedelta(days=7)
    task_stats = TaskService(db).dashboard_stats()
    employee_count = db.query(func.count(Employee.id)).filter(Employee.status == "active").scalar() or 0
    from sqlalchemy import case

    trend_rows = (
        db.query(
            AttendanceRecord.work_date,
            func.sum(case((AttendanceRecord.check_in_at.isnot(None), 1), else_=0)),
        )
        .filter(AttendanceRecord.work_date >= week_ago, AttendanceRecord.work_date <= today)
        .group_by(AttendanceRecord.work_date)
        .order_by(AttendanceRecord.work_date)
        .all()
    )
    scores = db.query(PerformanceScore).order_by(PerformanceScore.created_at.desc()).limit(20).all()
    return {
        "attendance_trend": [{"date": str(d), "present": int(present)} for d, present in trend_rows],
        "task_stats": task_stats,
        "employee_count": employee_count,
        "recent_scores": [
            {"employee_id": s.employee_id, "total_score": s.total_score, "period_end": str(s.period_end)}
            for s in scores
        ],
    }
