from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.text_guard import optional_text
from app.database import get_db
from app.models.hr_evaluation import HREvaluation
from app.models.task import Task
from app.models.task_document import TaskDocument
from app.models.task_review import TaskReview
from app.models.user import User
from app.schemas.hrm import HREvaluationIn, TaskCreate, TaskOut
from app.services.audit import AuditService
from app.services.hierarchy import HierarchyService
from app.services.task_files import purge_expired_task_documents
from app.services.tasks import TaskService
from app.core.time import today_pkt

router = APIRouter(prefix="/api/team", tags=["team"])


class TaskReviewIn(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    comments: str | None = None
    status: str

    @field_validator("status")
    @classmethod
    def clean_status(cls, value: str) -> str:
        if value not in {"approved", "needs_changes"}:
            raise ValueError("Choose approved or needs changes")
        return value

    @field_validator("comments")
    @classmethod
    def clean_comments(cls, value: str | None) -> str | None:
        return optional_text(value, max_length=4000)


@router.get("/me")
def my_team(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.employee_id:
        return {"team_leads": [], "direct_reports": []}
    return HierarchyService(db).summary(user.employee_id)


@router.get("/people/{employee_id}")
def person_profile(employee_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.employee import Employee

    employee = db.get(Employee, employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    hierarchy = HierarchyService(db)
    if not hierarchy.can_view_person(user, employee_id):
        raise HTTPException(status_code=403, detail="You cannot view that profile")
    return hierarchy.visible_profile(user, employee)


@router.get("/reports/{employee_id}/tasks", response_model=list[TaskOut])
def report_tasks(employee_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    HierarchyService(db).require_leads(user, employee_id)
    tasks = TaskService(db).list_tasks(employee_id)
    return [TaskOut.model_validate(task) for task in tasks]


@router.post("/reports/{employee_id}/tasks", response_model=TaskOut)
def assign_task(
    employee_id: int,
    payload: TaskCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    HierarchyService(db).require_leads(user, employee_id)
    data = payload.model_dump()
    data["assigned_employee_id"] = employee_id
    task = TaskService(db).create_task(data, user)
    db.commit()
    db.refresh(task)
    return TaskOut.model_validate(task)


@router.post("/reports/{employee_id}/tasks/with-instructions")
async def assign_task_with_instructions(
    employee_id: int,
    title: str = Form(...),
    due_date: str | None = Form(None),
    description: str | None = Form(None),
    priority: str = Form("medium"),
    task_type: str | None = Form("general"),
    estimated_minutes: int | None = Form(None),
    notes: str | None = Form(None),
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.activity_log import ActivityLogService
    from app.services.task_files import document_limits, limit_instruction_uploads, read_instruction_upload

    HierarchyService(db).require_leads(user, employee_id)
    parsed_due = None
    if due_date:
        try:
            parsed_due = date.fromisoformat(due_date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Choose a valid due date") from exc
    try:
        payload = TaskCreate(
            title=title,
            description=description or None,
            priority=priority or "medium",
            assigned_employee_id=employee_id,
            due_date=parsed_due,
            estimated_minutes=estimated_minutes,
            task_type=task_type or "general",
            notes=notes or None,
        )
    except ValidationError as exc:
        message = exc.errors()[0].get("msg", "Check the task details")
        raise HTTPException(status_code=422, detail=str(message)) from exc
    _byte_limit, max_files = document_limits(db)
    uploads = [item for item in files if item.filename]
    if not uploads or len(uploads) > max_files:
        raise HTTPException(status_code=400, detail=f"Attach between 1 and {max_files} instruction files")
    limit_instruction_uploads(user.id)
    prepared = []
    for upload in uploads:
        prepared.append(await read_instruction_upload(0, upload, db))
    try:
        data = payload.model_dump()
        data["attachment_count"] = len(prepared)
        task = TaskService(db).create_task(data, user)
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
        raise HTTPException(status_code=400, detail="The task and its instruction files were not saved")
    db.refresh(task)
    return TaskOut.model_validate(task)


@router.post("/tasks/{task_id}/instructions")
async def add_instructions(
    task_id: int,
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.activity_log import ActivityLogService
    from app.services.task_files import document_limits, limit_instruction_uploads, read_instruction_upload

    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    hierarchy = HierarchyService(db)
    if not hierarchy.can_change_instruction(user, task):
        raise HTTPException(status_code=403, detail="Only the person who assigned this task can add instructions")
    existing = db.query(TaskDocument).filter(TaskDocument.task_id == task.id, TaskDocument.kind == "instruction").count()
    uploads = [item for item in files if item.filename]
    _byte_limit, max_files = document_limits(db)
    if not uploads or existing + len(uploads) > max_files:
        raise HTTPException(status_code=400, detail=f"A task can have up to {max_files} instruction files")
    limit_instruction_uploads(user.id)
    saved = []
    try:
        for upload in uploads:
            saved.append(await read_instruction_upload(task.id, upload, db))
        rows = []
        for item in saved:
            row = TaskDocument(task_id=task.id, uploaded_by_user_id=user.id, **item)
            db.add(row)
            rows.append(row)
        db.flush()
        log = ActivityLogService(db)
        for row in rows:
            log.document_uploaded(user, task, row)
        from app.services.notifications import NotificationService

        NotificationService(db).notify_employee(
            task.assigned_employee_id,
            "New task instructions",
            f"{len(rows)} instruction file{'s' if len(rows) != 1 else ''} added to {task.title}.",
            "document",
            "/employee/tasks",
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=400, detail="The task was kept, but the instruction files could not be saved")
    return {"saved": len(saved)}


@router.delete("/tasks/{task_id}/instructions/{document_id}")
def remove_instruction(
    task_id: int,
    document_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.activity_log import ActivityLogService

    task = db.get(Task, task_id)
    document = db.get(TaskDocument, document_id)
    if not task or not document or document.task_id != task.id or document.kind != "instruction":
        raise HTTPException(status_code=404, detail="That instruction file was not found")
    if not HierarchyService(db).can_delete_document(user, task, document):
        raise HTTPException(status_code=403, detail="You cannot remove that file")
    ActivityLogService(db).document_removed(task, document.id, document.original_name, "removed", user)
    db.delete(document)
    db.commit()
    return {"status": "removed"}


@router.delete("/tasks/{task_id}/documents/{document_id}")
def remove_document(task_id: int, document_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.activity_log import ActivityLogService

    task = db.get(Task, task_id)
    document = db.get(TaskDocument, document_id)
    if not task or not document or document.task_id != task.id:
        raise HTTPException(status_code=404, detail="That file was not found")
    if not HierarchyService(db).can_delete_document(user, task, document):
        raise HTTPException(status_code=403, detail="You cannot remove that file")
    ActivityLogService(db).document_removed(task, document.id, document.original_name, "removed", user)
    db.delete(document)
    db.commit()
    return {"status": "removed"}


@router.get("/tasks/{task_id}/documents")
def report_task_documents(task_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not HierarchyService(db).can_view_task(user, task):
        raise HTTPException(status_code=403, detail="You cannot view documents for that task")
    if purge_expired_task_documents(db):
        db.commit()
    from app.models.employee import Employee

    docs = db.query(TaskDocument).filter(TaskDocument.task_id == task.id).order_by(TaskDocument.id.desc()).all()
    hierarchy = HierarchyService(db)
    uploaders = {row.id: row for row in db.query(User).filter(User.id.in_({doc.uploaded_by_user_id for doc in docs} or {0})).all()}
    employees = {row.id: row.name for row in db.query(Employee).all()} if docs else {}
    result = []
    for doc in docs:
        uploader = uploaders.get(doc.uploaded_by_user_id)
        uploader_name = employees.get(uploader.employee_id) if uploader and uploader.employee_id else (uploader.email if uploader else "Unknown")
        result.append({
            "id": doc.id,
            "task_id": task.id,
            "original_name": doc.original_name,
            "content_type": doc.content_type,
            "size_bytes": doc.size_bytes,
            "created_at": doc.created_at,
            "expires_at": doc.expires_at,
            "kind": getattr(doc, "kind", "submission"),
            "uploaded_by_name": uploader_name,
            "can_delete": hierarchy.can_delete_document(user, task, doc),
            "download_path": f"/api/media/tasks/{doc.stored_name}",
        })
    return result


@router.post("/tasks/{task_id}/reviews")
def review_task(
    task_id: int,
    payload: TaskReviewIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    HierarchyService(db).require_leads(user, task.assigned_employee_id)
    review = TaskReview(
        task_id=task.id,
        reviewer_user_id=user.id,
        rating=payload.rating,
        comments=payload.comments,
        status=payload.status,
    )
    db.add(review)
    db.flush()
    AuditService(db).log("task_reviewed", user, "task", task.id, None, {"status": payload.status})
    from app.services.activity_log import ActivityLogService

    ActivityLogService(db).task_review(user, task, review)
    db.commit()
    return {"id": review.id, "status": review.status}


@router.post("/reports/{employee_id}/evaluations")
def review_performance(
    employee_id: int,
    payload: HREvaluationIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    HierarchyService(db).require_leads(user, employee_id)
    if payload.period_end < payload.period_start:
        raise HTTPException(status_code=400, detail="The review period end is before the start")
    evaluation = HREvaluation(
        employee_id=employee_id,
        evaluator_id=user.id,
        period_start=payload.period_start,
        period_end=payload.period_end,
        score=payload.score,
        comments=payload.comments,
        evidence=payload.evidence,
    )
    db.add(evaluation)
    db.flush()
    AuditService(db).log("hr_evaluation_created", user, "hr_evaluation", employee_id, None, {"score": payload.score})
    from app.services.activity_log import ActivityLogService

    ActivityLogService(db).performance_review(user, evaluation)
    db.commit()
    return {"id": evaluation.id, "period_end": str(evaluation.period_end or today_pkt())}
