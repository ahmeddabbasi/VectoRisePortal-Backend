from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.deps import require_admin
from app.database import get_db
from app.models.audit_log import AuditLog
from app.models.department import Department
from app.models.employee import Employee
from app.models.user import User
from app.schemas.hrm import (
    AnnouncementCreate,
    AnnouncementOut,
    DepartmentCreate,
    DepartmentOut,
    DepartmentUpdate,
    EmployeeCreate,
    EmployeeOut,
    EmployeeUpdate,
    HREvaluationIn,
    PerformanceScoreOut,
    SettingsUpdate,
)
from app.services.announcements import AnnouncementService
from app.services.attendance import AttendanceService
from app.services.audit import AuditService
from app.services.employee_admin import delete_employee as remove_employee
from app.services.auth import hash_password
from app.services.performance import PerformanceService, final_of, score_view, scored_total
from app.services.settings_service import DEFAULT_SETTINGS, SettingsService
from app.services.tasks import TaskService
from app.core.time import today_pkt

router = APIRouter(prefix="/api/admin", tags=["admin"])


class TeamAssignmentIn(BaseModel):
    team_lead_id: int = Field(gt=0)
    employee_id: int = Field(gt=0)


def _next_employee_code(db: Session) -> str:
    highest = 0
    for (code,) in db.query(Employee.employee_code).all():
        if code and code.startswith("EMP") and code[3:].isdigit():
            highest = max(highest, int(code[3:]))
    return f"EMP{highest + 1:04d}"


def _employee_out(emp: Employee) -> EmployeeOut:
    dept = emp.department
    user = emp.user
    return EmployeeOut(
        id=emp.id,
        employee_code=emp.employee_code,
        name=emp.name,
        email=emp.email,
        phone=emp.phone,
        job_title=emp.job_title,
        department_id=emp.department_id,
        role=emp.role,
        status=emp.status,
        joining_date=emp.joining_date,
        profile_photo_url=emp.profile_photo_url,
        department_name=dept.name if dept else None,
        sales_access=bool(user.sales_access) if user else False,
        can_review_tasks=bool(user.can_review_tasks) if user else False,
    )


@router.get("/dashboard")
def admin_dashboard(db: Session = Depends(get_db), user: User = Depends(require_admin)):
    from app.core.parallel import run_parallel, with_session
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/admin/dashboard", "")
    if cached is not None:
        return cached

    def load_workforce():
        return with_session(lambda session: AttendanceService(session).today_summary_merged())

    def load_tasks():
        from app.services.tasks import TaskService

        return with_session(lambda session: TaskService(session).dashboard_stats())

    attendance, task_stats = run_parallel([load_workforce, load_tasks])
    payload = {
        "workforce": attendance,
        "tasks": {
            "completed_today": task_stats["completed_today"],
            "overdue": task_stats["overdue"],
            "total_active": task_stats["total_active"],
        },
    }
    store_summary(user.id, "/api/admin/dashboard", "", payload)
    return payload


@router.get("/employees", response_model=list[EmployeeOut])
def list_employees(db: Session = Depends(get_db), user: User = Depends(require_admin)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/admin/employees", "")
    if cached is not None:
        return cached
    employees = (
        db.query(Employee)
        .options(joinedload(Employee.department), joinedload(Employee.user))
        .order_by(Employee.name)
        .all()
    )
    payload = [_employee_out(e) for e in employees]
    store_summary(user.id, "/api/admin/employees", "", payload)
    return payload


@router.post("/employees", response_model=EmployeeOut)
def create_employee(payload: EmployeeCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=400, detail="Email already exists")
    employee = Employee(
        name=payload.name,
        email=payload.email,
        phone=payload.phone,
        job_title=payload.job_title,
        department_id=payload.department_id,
        role=payload.role,
        joining_date=payload.joining_date,
        employee_code=_next_employee_code(db),
    )
    db.add(employee)
    db.flush()
    user = User(
        email=payload.email,
        hashed_password=hash_password(payload.password),
        role=payload.role,
        employee_id=employee.id,
        sales_access=payload.sales_access,
        can_review_tasks=payload.can_review_tasks,
    )
    db.add(user)
    AuditService(db).log("employee_created", admin, "employee", employee.id, None, {"name": employee.name})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="An employee with that name or email already exists")
    db.refresh(employee)
    return _employee_out(employee)


@router.get("/team-assignments")
def list_team_assignments(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from app.models.team_lead import TeamLeadAssignment
    from app.services.hierarchy import HierarchyService

    rows = db.query(TeamLeadAssignment).order_by(TeamLeadAssignment.id.desc()).all()
    ids = list({row.team_lead_id for row in rows} | {row.employee_id for row in rows})
    names = {person["id"]: person["name"] for person in HierarchyService(db).people(ids)}
    return [
        {
            "id": row.id,
            "team_lead_id": row.team_lead_id,
            "team_lead_name": names.get(row.team_lead_id),
            "employee_id": row.employee_id,
            "employee_name": names.get(row.employee_id),
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.post("/team-assignments")
def create_team_assignment(payload: TeamAssignmentIn, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    from app.services.hierarchy import HierarchyService

    row = HierarchyService(db).assign(payload.team_lead_id, payload.employee_id, admin.id)
    db.commit()
    return {"id": row.id, "team_lead_id": row.team_lead_id, "employee_id": row.employee_id}


@router.delete("/team-assignments")
def delete_team_assignment(
    team_lead_id: int,
    employee_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    from app.services.hierarchy import HierarchyService

    HierarchyService(db).remove(team_lead_id, employee_id, admin)
    db.commit()
    return {"status": "removed"}


@router.put("/employees/{employee_id}", response_model=EmployeeOut)
def update_employee(employee_id: int, payload: EmployeeUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    employee = db.get(Employee, employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    previous = {"name": employee.name, "status": employee.status, "email": employee.email}
    data = payload.model_dump(exclude_unset=True)
    sales_access = data.pop("sales_access", None)
    can_review_tasks = data.pop("can_review_tasks", None)
    user = db.query(User).filter(User.employee_id == employee.id).first()
    if "email" in data and data["email"]:
        existing = db.query(User).filter(User.email == data["email"]).first()
        if existing and existing.employee_id != employee.id:
            raise HTTPException(status_code=400, detail="Email already in use")
        if user:
            user.email = data["email"]
    for field, value in data.items():
        setattr(employee, field, value)
    if user and ("role" in data or "status" in data):
        if "role" in data and data["role"]:
            user.role = data["role"]
        if "status" in data and data["status"]:
            user.is_active = data["status"] == "active"
        user.token_version = int(user.token_version or 0) + 1
    if user and sales_access is not None:
        user.sales_access = sales_access
    if user and can_review_tasks is not None:
        user.can_review_tasks = can_review_tasks
    AuditService(db).log("employee_updated", admin, "employee", employee.id, previous, data)
    db.commit()
    db.refresh(employee)
    from app.core.auth_cache import invalidate_user

    if user:
        invalidate_user(user.email, user.id)
    return _employee_out(employee)


@router.delete("/employees/{employee_id}")
def delete_employee(employee_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    remove_employee(db, employee_id, admin)
    return {"status": "deleted"}


@router.get("/departments", response_model=list[DepartmentOut])
def list_departments(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.query(Department).order_by(Department.name).all()


@router.post("/departments", response_model=DepartmentOut)
def create_department(payload: DepartmentCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    if db.query(Department).filter(Department.name == payload.name).first():
        raise HTTPException(status_code=400, detail="Department already exists")
    dept = Department(name=payload.name, description=payload.description)
    db.add(dept)
    AuditService(db).log("department_created", admin, "department", None, None, {"name": payload.name})
    db.commit()
    db.refresh(dept)
    return dept


@router.put("/departments/{department_id}", response_model=DepartmentOut)
def update_department(department_id: int, payload: DepartmentUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    dept = db.get(Department, department_id)
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    if payload.name and payload.name != dept.name:
        if db.query(Department).filter(Department.name == payload.name).first():
            raise HTTPException(status_code=400, detail="Department name already exists")
        dept.name = payload.name
    if payload.description is not None:
        dept.description = payload.description
    AuditService(db).log("department_updated", admin, "department", dept.id)
    db.commit()
    db.refresh(dept)
    return dept


@router.delete("/departments/{department_id}")
def delete_department(department_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    dept = db.get(Department, department_id)
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    assigned = db.query(Employee).filter(Employee.department_id == department_id).count()
    if assigned:
        raise HTTPException(status_code=400, detail=f"Cannot delete — {assigned} employees assigned")
    db.delete(dept)
    AuditService(db).log("department_deleted", admin, "department", department_id)
    db.commit()
    return {"status": "ok"}


@router.get("/settings")
def get_settings(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return SettingsService(db).get_all()


@router.put("/settings")
def update_settings(payload: SettingsUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    service = SettingsService(db)
    for key, value in payload.settings.items():
        if key not in DEFAULT_SETTINGS:
            continue
        service.set(key, value)
    AuditService(db).log("settings_updated", admin, "system_settings", None, None, payload.settings)
    db.commit()
    return service.get_all()


@router.get("/audit-logs")
def audit_logs(limit: int = Query(100, le=500), db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.query(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit).all()


@router.post("/evaluations")
def create_evaluation(payload: HREvaluationIn, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    from app.models.hr_evaluation import HREvaluation
    from app.services.evaluations import create_evaluation as save_evaluation

    evaluation = save_evaluation(db, admin, payload)
    AuditService(db).log("hr_evaluation_created", admin, "hr_evaluation", payload.employee_id, None, {"score": payload.score})
    db.commit()
    return {"status": "ok", "id": evaluation.id}


def _score_table(db: Session, period_start: date, period_end: date, employee_id: int | None = None) -> list[dict]:
    from app.models.performance_score import PerformanceScore

    people = db.query(Employee).options(joinedload(Employee.department)).filter(Employee.status == "active")
    if employee_id:
        people = people.filter(Employee.id == employee_id)
    employees = people.order_by(Employee.name).all()
    stored = (
        db.query(PerformanceScore)
        .filter(PerformanceScore.period_start == period_start, PerformanceScore.period_end == period_end, PerformanceScore.period_type == "weekly")
        .order_by(PerformanceScore.id.desc())
        .all()
    )
    current = {}
    for row in stored:
        current.setdefault(row.employee_id, row)
    older = (
        db.query(PerformanceScore)
        .filter(PerformanceScore.period_end < period_start)
        .order_by(PerformanceScore.period_end.desc(), PerformanceScore.id.desc())
        .all()
    )
    previous = {}
    for row in older:
        if row.employee_id not in previous:
            previous[row.employee_id] = final_of(scored_total(row), row.penalties_applied)
    return [score_view(current.get(person.id), person, previous.get(person.id), period_start, period_end) for person in employees]


class PerformanceCalculateIn(BaseModel):
    period_start: date
    period_end: date
    employee_ids: list[int] | None = None


@router.get("/performance/scores")
def list_performance_scores(
    employee_id: int | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    end = period_end or today_pkt()
    start = period_start or (end - timedelta(days=6))
    return _score_table(db, start, end, employee_id)


@router.post("/performance/calculate")
def calculate_performance_period(
    payload: PerformanceCalculateIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    if payload.period_end < payload.period_start:
        raise HTTPException(status_code=400, detail="The period end is before the start")
    people = db.query(Employee).filter(Employee.status == "active")
    if payload.employee_ids:
        people = people.filter(Employee.id.in_(payload.employee_ids))
    service = PerformanceService(db)
    for person in people.order_by(Employee.id).all():
        service.calculate_score(person.id, payload.period_start, payload.period_end)
    db.commit()
    return {"scores": _score_table(db, payload.period_start, payload.period_end)}


@router.get("/evaluations")
def list_evaluations(employee_id: int | None = None, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from app.models.hr_evaluation import HREvaluation
    q = db.query(HREvaluation)
    if employee_id:
        q = q.filter(HREvaluation.employee_id == employee_id)
    rows = q.order_by(HREvaluation.created_at.desc()).limit(100).all()
    names = {e.id: e.name for e in db.query(Employee).all()}
    return [
        {
            "id": r.id,
            "employee_id": r.employee_id,
            "employee_name": names.get(r.employee_id),
            "period_start": r.period_start,
            "period_end": r.period_end,
            "score": r.score,
            "comments": r.comments,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/announcements", response_model=list[AnnouncementOut])
def list_announcements(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    rows = AnnouncementService(db).list_all()
    users = {u.id: u.email for u in db.query(User).filter(User.id.in_({r.created_by_user_id for r in rows})).all()}
    return [
        AnnouncementOut(
            id=r.id,
            title=r.title,
            body=r.body,
            created_by_name=users.get(r.created_by_user_id),
            created_at=r.created_at,
            recipient_count=None,
        )
        for r in rows
    ]


@router.post("/announcements", response_model=AnnouncementOut)
def create_announcement(
    payload: AnnouncementCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    ann = AnnouncementService(db).broadcast(admin, payload.title, payload.body)
    db.commit()
    db.refresh(ann)
    employee_count = db.query(User).filter(User.role == "employee", User.is_active.is_(True)).count()
    return AnnouncementOut(
        id=ann.id,
        title=ann.title,
        body=ann.body,
        created_by_name=admin.email,
        created_at=ann.created_at,
        recipient_count=employee_count,
    )


@router.post("/performance/{employee_id}/calculate", response_model=PerformanceScoreOut)
def calculate_performance(
    employee_id: int,
    period_start: date | None = None,
    period_end: date | None = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    end = period_end or today_pkt()
    start = period_start or (end - timedelta(days=7))
    score = PerformanceService(db).calculate_score(employee_id, start, end)
    db.commit()
    db.refresh(score)
    return score


@router.get("/task-documents")
def list_task_documents(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from app.models.task import Task
    from app.models.task_document import TaskDocument
    from app.services.task_files import purge_expired_task_documents

    if purge_expired_task_documents(db):
        db.commit()
    rows = (
        db.query(TaskDocument, Task, Employee)
        .join(Task, Task.id == TaskDocument.task_id)
        .join(Employee, Employee.id == Task.assigned_employee_id)
        .order_by(TaskDocument.id.desc())
        .limit(200)
        .all()
    )
    return [
        {
            "id": doc.id,
            "task_id": task.id,
            "task_title": task.title,
            "employee_name": employee.name,
            "original_name": doc.original_name,
            "size_bytes": doc.size_bytes,
            "created_at": doc.created_at,
            "expires_at": doc.expires_at,
            "download_path": f"/api/media/tasks/{doc.stored_name}",
        }
        for doc, task, employee in rows
    ]


@router.get("/errors")
def list_errors(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from app.models.error_report import ErrorReport

    rows = db.query(ErrorReport).order_by(ErrorReport.id.desc()).limit(200).all()
    return [
        {
            "id": row.id,
            "created_at": row.created_at,
            "method": row.method,
            "path": row.path,
            "status_code": row.status_code,
            "message": row.message,
            "actor_email": row.actor_email,
        }
        for row in rows
    ]
