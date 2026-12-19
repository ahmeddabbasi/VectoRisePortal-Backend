from datetime import date, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.deps import require_employee
from app.core.violations import raise_violation
from app.database import get_db
from app.models.employee import Employee
from app.models.task import Task
from app.models.task_checklist_item import TaskChecklistItem
from app.models.user import User
from app.schemas.hrm import (
    AttendanceRecordOut,
    ChecklistItemOut,
    EmployeeOut,
    ExceptionExplain,
    ExceptionOut,
    NotificationOut,
    PerformanceScoreOut,
    ProfileUpdate,
    ScheduleChangeIn,
    ScheduleSubmit,
    EmployeeTaskCreate,
    TaskOut,
    TaskUpdate,
)
from app.services.attendance import AttendanceService
from app.services.audit import AuditService
from app.services.exceptions import ExceptionService
from app.services.notifications import NotificationService
from app.services.performance import PerformanceService, presented_breakdown, scored_total
from app.services.schedule import ScheduleService
from app.services.tasks import TaskService
from app.core.time import today_pkt

router = APIRouter(prefix="/api/employee", tags=["employee"])


def _require_employee_record(user: User, db: Session) -> Employee:
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="No employee profile linked")
    employee = db.get(Employee, user.employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    return employee


def _checkout_block(attendance_svc, employee_id: int, today: date):
    previous = attendance_svc.previous_open_checkout(employee_id, today)
    if not previous:
        return None
    from app.core.time import format_pkt

    return {
        "code": "CHECKOUT_REQUIRED_FIRST",
        "work_date": previous.work_date.isoformat(),
        "checked_in_at": format_pkt(previous.check_in_at),
        "message": f"You have an open check-in from {format_pkt(previous.check_in_at)}. Please check out first.",
    }


def _presence_snapshot(db: Session, employee: Employee, user: User):
    from app.services.presence import PresenceService

    return PresenceService(db).snapshot(employee, user=user)


@router.get("/dashboard")
def employee_dashboard(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    attendance_svc = AttendanceService(db)
    task_svc = TaskService(db)
    schedule_svc = ScheduleService(db)
    today = today_pkt()
    open_record = attendance_svc.open_check_in(employee.id)
    record = open_record or attendance_svc._get_record(employee.id, today)
    gate = attendance_svc.gate_view(employee.id)
    described = attendance_svc.describe(record)
    week_start = today - timedelta(days=today.weekday())
    schedules = schedule_svc.get_week_schedules(employee.id, week_start + timedelta(days=7))
    task_summary = task_svc.task_summary(employee.id)
    tasks_today = task_svc.list_tasks_due_today(employee.id)
    notifications = NotificationService(db).list_for_user(user.id, unread_only=True, limit=5, days=3)
    payload = {
        "date": today.isoformat(),
        "employee": {
            "id": employee.id,
            "name": employee.name,
            "job_title": employee.job_title,
            "profile_photo_url": employee.profile_photo_url,
        },
        "attendance": AttendanceRecordOut.model_validate(record) if record else None,
        "attendance_text": described["headline"] if record and record.check_in_at else gate["message"],
        "attendance_detail": described["detail"],
        "scheduled_label": described["scheduled"] or (f"Scheduled {gate['scheduled_label']}" if gate.get("scheduled_label") else None),
        "hours_label": described["hours_label"],
        "schedule_state": gate,
        "is_checked_in": bool(open_record),
        "checkout_block": _checkout_block(attendance_svc, employee.id, today),
        "presence": _presence_snapshot(db, employee, user),
        "tasks": task_summary,
        "tasks_today": [TaskService(db).present(task) for task in tasks_today],
        "schedule_submitted": len(schedules) > 0,
        "notifications": [NotificationOut.model_validate(n) for n in notifications],
        "latest_evaluation": __import__("app.services.evaluations", fromlist=["latest_for_employee"]).latest_for_employee(db, employee.id),
        "weekly_tasks_completed": task_summary["completed"],
    }
    db.commit()
    return payload


@router.get("/profile", response_model=EmployeeOut)
def get_profile(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    from app.models.department import Department
    dept = db.get(Department, employee.department_id) if employee.department_id else None
    return EmployeeOut(
        id=employee.id,
        employee_code=employee.employee_code,
        name=employee.name,
        email=employee.email,
        notification_email=employee.notification_email,
        phone=employee.phone,
        job_title=employee.job_title,
        department_id=employee.department_id,
        role=employee.role,
        status=employee.status,
        joining_date=employee.joining_date,
        profile_photo_url=employee.profile_photo_url,
        department_name=dept.name if dept else None,
    )


@router.put("/profile", response_model=EmployeeOut)
def update_profile(payload: ProfileUpdate, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    if "notification_email" in payload.model_fields_set:
        employee.notification_email = payload.notification_email
    if "phone" in payload.model_fields_set:
        employee.phone = payload.phone
    AuditService(db).log("profile_updated", user, "employee", employee.id)
    db.commit()
    return get_profile(user, db)


@router.post("/attendance/check-in")
def check_in(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    result = AttendanceService(db).check_in(employee, user)
    db.commit()
    return {
        "status": result["status"],
        "record": AttendanceRecordOut.model_validate(result["record"]),
        "notice": result.get("notice"),
        "headline": result.get("headline"),
        "detail": result.get("detail"),
        "scheduled": result.get("scheduled"),
        "hours_label": result.get("hours_label"),
    }


@router.post("/attendance/check-out")
def check_out(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    result = AttendanceService(db).check_out(employee, user)
    db.commit()
    return {
        "status": result["status"],
        "record": AttendanceRecordOut.model_validate(result["record"]),
        "notice": result.get("notice"),
        "headline": result.get("headline"),
        "detail": result.get("detail"),
        "scheduled": result.get("scheduled"),
        "hours_label": result.get("hours_label"),
    }


@router.get("/attendance", response_model=list[AttendanceRecordOut])
def my_attendance(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    service = AttendanceService(db)
    records = service.list_records(employee.id, start=today_pkt() - timedelta(days=90))
    result = []
    for record in records:
        out = AttendanceRecordOut.model_validate(record)
        copy = service.describe(record)
        out.hours_label = copy["hours_label"]
        out.attendance_text = copy["headline"]
        out.attendance_detail = copy["detail"]
        out.scheduled_label = copy["scheduled"]
        result.append(out)
    return result


@router.post("/schedule/submit")
def submit_schedule(payload: ScheduleSubmit, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    ScheduleService(db).submit_week(employee, payload.week_start, [d.model_dump() for d in payload.days], user)
    db.commit()
    return {"status": "submitted", "week_start": payload.week_start.isoformat()}


@router.get("/schedule")
def get_schedule(week_start: date, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    schedules = ScheduleService(db).get_week_schedules(employee.id, week_start)
    return schedules


@router.post("/schedule/change-request")
def schedule_change(payload: ScheduleChangeIn, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    request = ScheduleService(db).request_change(employee, payload.schedule_id, payload.reason, payload.proposed_changes)
    db.commit()
    return {"status": "pending", "id": request.id}


@router.get("/tasks", response_model=list[TaskOut])
def my_tasks(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    tasks = TaskService(db).list_tasks(employee.id)
    return [TaskService(db).present(task) for task in tasks]


@router.post("/tasks", response_model=TaskOut)
def create_my_task(payload: EmployeeTaskCreate, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    task = TaskService(db).create_employee_task(employee.id, user, payload.model_dump())
    db.commit()
    db.refresh(task)
    return TaskService(db).present(task)


@router.post("/tasks/with-documents", response_model=TaskOut)
async def create_my_task_with_documents(
    title: str = Form(...),
    description: str | None = Form(None),
    priority: str = Form("medium"),
    task_type: str | None = Form("general"),
    due_date: str | None = Form(None),
    notes: str | None = Form(None),
    files: list[UploadFile] = File(...),
    user: User = Depends(require_employee),
    db: Session = Depends(get_db),
):
    from app.models.task_document import TaskDocument
    from app.services.activity_log import ActivityLogService
    from app.services.task_files import document_limits, limit_instruction_uploads, read_submission_upload

    employee = _require_employee_record(user, db)
    parsed_due = None
    if due_date:
        try:
            parsed_due = date.fromisoformat(due_date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Choose a valid due date") from exc
    try:
        payload = EmployeeTaskCreate(
            title=title,
            description=description or None,
            priority=priority or "medium",
            due_date=parsed_due,
            task_type=task_type or "general",
            notes=notes or None,
        )
    except ValidationError as exc:
        message = exc.errors()[0].get("msg", "Check the task details")
        raise HTTPException(status_code=422, detail=str(message)) from exc
    _byte_limit, max_files = document_limits(db)
    uploads = [item for item in files if item.filename]
    if not uploads or len(uploads) > max_files:
        raise HTTPException(status_code=400, detail=f"Attach between 1 and {max_files} files")
    limit_instruction_uploads(user.id)
    prepared = []
    for upload in uploads:
        prepared.append(await read_submission_upload(0, upload, db))
    try:
        task = TaskService(db).create_employee_task(employee.id, user, payload.model_dump())
        rows = []
        for item in prepared:
            item["stored_name"] = f"{task.id}_{item['stored_name'].split('_', 1)[-1]}"
            row = TaskDocument(task_id=task.id, uploaded_by_user_id=user.id, **item)
            db.add(row)
            rows.append(row)
        db.flush()
        log = ActivityLogService(db)
        for row in rows:
            log.document_uploaded(user, task, row)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=400, detail="The task and its documents were not saved")
    db.refresh(task)
    return TaskService(db).present(task)


@router.put("/tasks/{task_id}")
def update_my_task(task_id: int, payload: TaskUpdate, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    task = db.get(Task, task_id)
    if not task or task.assigned_employee_id != employee.id:
        raise_violation(db, "task_not_found", status_code=404)
    updated = TaskService(db).update_task(
        task_id, payload.model_dump(exclude_unset=True), user, employee_owned=True
    )
    db.commit()
    return TaskService(db).present(updated)


@router.post("/tasks/{task_id}/checklist/{item_id}/toggle")
def toggle_checklist(task_id: int, item_id: int, completed: bool = True, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    task = db.get(Task, task_id)
    if not task or task.assigned_employee_id != employee.id:
        raise_violation(db, "task_not_found", status_code=404)
    item = TaskService(db).toggle_checklist_item(item_id, completed, user, task_id)
    db.commit()
    task = db.get(Task, task_id)
    return {"status": "ok", "id": item.id, "is_completed": item.is_completed, "progress": task.progress if task else 0}


@router.post("/tasks/{task_id}/timer/start")
def start_timer(task_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    log = TaskService(db).start_timer(task_id, employee.id)
    db.commit()
    return {"id": log.id, "started_at": log.started_at.isoformat()}


@router.post("/tasks/timer/{log_id}/stop")
def stop_timer(log_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    log = TaskService(db).stop_timer(log_id, employee.id)
    db.commit()
    return {"id": log.id, "duration_minutes": log.duration_minutes}


@router.post("/profile/photo")
async def upload_profile_photo(
    file: UploadFile = File(...),
    user: User = Depends(require_employee),
    db: Session = Depends(get_db),
):
    employee = _require_employee_record(user, db)
    content = await file.read()
    from app.services.profile_photo import save_portrait

    url = save_portrait(employee, content)
    AuditService(db).log("profile_photo_uploaded", user, "employee", employee.id)
    db.commit()
    return {"profile_photo_url": url}


@router.get("/exceptions", response_model=list[ExceptionOut])
def my_exceptions(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    return ExceptionService(db).list_exceptions(employee.id)


@router.post("/exceptions/{exception_id}/explain")
def explain_exception(exception_id: int, payload: ExceptionExplain, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    from app.models.exception_record import ExceptionRecord
    employee = _require_employee_record(user, db)
    record = db.get(ExceptionRecord, exception_id)
    if not record or record.employee_id != user.employee_id:
        raise_violation(db, "exception_not_found", status_code=404)
    record.employee_explanation = payload.explanation
    record.status = "under_review"
    NotificationService(db).notify_admins(
        f"Exception explanation: {record.title}",
        f"{employee.name} submitted an explanation for review.",
        "exception",
        "/admin/exceptions",
    )
    db.commit()
    return {"status": "ok"}


@router.get("/notifications", response_model=list[NotificationOut])
def my_notifications(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    return NotificationService(db).list_for_user(user.id, days=3)


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    NotificationService(db).mark_read(notification_id, user.id)
    db.commit()
    return {"status": "ok"}


@router.get("/performance")
def my_performance(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _require_employee_record(user, db)
    end = today_pkt()
    start = end - timedelta(days=30)
    metrics = PerformanceService(db).employee_metrics(employee.id, start, end)
    from app.models.performance_score import PerformanceScore
    from app.models.hr_evaluation import HREvaluation
    scores = (
        db.query(PerformanceScore)
        .filter(PerformanceScore.employee_id == employee.id)
        .order_by(PerformanceScore.created_at.desc())
        .limit(10)
        .all()
    )
    evaluations = (
        db.query(HREvaluation)
        .filter(HREvaluation.employee_id == employee.id)
        .order_by(HREvaluation.created_at.desc())
        .limit(5)
        .all()
    )
    return {
        **metrics,
        "score_history": [
            {"period_end": str(s.period_end), "total_score": scored_total(s), "breakdown": presented_breakdown(s)}
            for s in scores
        ],
        "evaluations": __import__("app.services.evaluations", fromlist=["history"]).history(db, employee.id, private=False),
    }


def _document_payload(doc, task: Task, employee_name: str | None):
    return {
        "id": doc.id,
        "task_id": task.id,
        "task_title": task.title,
        "employee_name": employee_name,
        "original_name": doc.original_name,
        "size_bytes": doc.size_bytes,
        "created_at": doc.created_at,
        "expires_at": doc.expires_at,
        "kind": getattr(doc, "kind", "submission"),
        "download_path": f"/api/media/tasks/{doc.stored_name}",
    }


def _drop_expired_documents(db: Session) -> None:
    from app.services.task_files import purge_expired_task_documents

    if purge_expired_task_documents(db):
        db.commit()


@router.get("/tasks/{task_id}/documents")
def list_my_task_documents(task_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    from app.services.hierarchy import HierarchyService

    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not HierarchyService(db).can_view_task(user, task):
        raise HTTPException(status_code=403, detail="You cannot view documents for that task")
    from app.models.task_document import TaskDocument

    _drop_expired_documents(db)
    docs = db.query(TaskDocument).filter(TaskDocument.task_id == task.id).order_by(TaskDocument.id.desc()).all()
    assignee = db.get(Employee, task.assigned_employee_id)
    return [_document_payload(doc, task, assignee.name if assignee else None) for doc in docs]


@router.post("/tasks/{task_id}/documents")
async def upload_task_document(
    task_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_employee),
    db: Session = Depends(get_db),
):
    employee = _require_employee_record(user, db)
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.assigned_employee_id != employee.id:
        raise HTTPException(status_code=403, detail="Only the assigned employee can upload documents")
    from app.models.task_document import TaskDocument
    from app.services.notifications import NotificationService
    from app.services.task_files import document_limits, limit_instruction_uploads, read_submission_upload

    _byte_limit, max_files = document_limits(db)
    existing = db.query(TaskDocument).filter(TaskDocument.task_id == task.id, TaskDocument.kind == "submission").count()
    if existing >= max_files:
        raise HTTPException(status_code=400, detail=f"A task can have up to {max_files} employee files")
    limit_instruction_uploads(user.id)
    saved = await read_submission_upload(task.id, file, db)
    doc = TaskDocument(
        task_id=task.id,
        uploaded_by_user_id=user.id,
        original_name=saved["original_name"],
        stored_name=saved["stored_name"],
        content_type=saved["content_type"],
        size_bytes=saved["size_bytes"],
        content=saved["content"],
        expires_at=saved["expires_at"],
    )
    db.add(doc)
    db.flush()
    AuditService(db).log("task_document_uploaded", user, "task", task.id, None, {"name": saved["original_name"]})
    from app.services.activity_log import ActivityLogService

    ActivityLogService(db).document_uploaded(user, task, doc)
    NotificationService(db).notify_admins(
        "Task file uploaded",
        f"{employee.name} uploaded {saved['original_name']} for {task.title}.",
        "document",
        "/admin/tasks",
    )
    if task.assigned_by_id:
        assigner = db.get(User, task.assigned_by_id)
        if assigner and assigner.is_active and assigner.role != "admin":
            NotificationService(db).create(
                assigner.id,
                "Task file uploaded",
                f"{employee.name} uploaded {saved['original_name']} for {task.title}.",
                "document",
                "/employee/team",
                to_account=True,
            )
    db.commit()
    db.refresh(doc)
    return _document_payload(doc, task, employee.name)


@router.get("/reviews/documents")
def review_documents(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    if not user.can_review_tasks:
        raise HTTPException(status_code=403, detail="Task review access required")
    from app.models.task_document import TaskDocument

    _drop_expired_documents(db)
    rows = (
        db.query(TaskDocument, Task, Employee)
        .join(Task, Task.id == TaskDocument.task_id)
        .join(Employee, Employee.id == Task.assigned_employee_id)
        .order_by(TaskDocument.id.desc())
        .limit(200)
        .all()
    )
    return [_document_payload(doc, task, employee.name) for doc, task, employee in rows]
