from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_admin
from app.database import get_db
from app.models.project import Project
from app.models.user import User
from app.services.mailer import compose, deliver
from app.services.projects import ProjectService

router = APIRouter(prefix="/api/projects", tags=["projects"])


class ProjectWrite(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    owner_employee_id: int = Field(gt=0)
    due_at: str
    description: str | None = None
    member_ids: list[int] = Field(default_factory=list)


class ProjectUpdate(BaseModel):
    name: str | None = None
    due_at: str | None = None
    description: str | None = None
    status: str | None = None
    member_ids: list[int] | None = None


class DueDateItem(BaseModel):
    id: int = Field(gt=0)
    due_at: str


class DueDateBatch(BaseModel):
    items: list[DueDateItem] = Field(min_length=1, max_length=100)


@router.get("")
def list_projects(missing_due: bool = False, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ProjectService(db).list_projects(user, missing_due=missing_due)


@router.post("")
def create_project(payload: ProjectWrite, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    project = ProjectService(db).create(user, payload.name, payload.owner_employee_id, payload.due_at, payload.description, payload.member_ids)
    db.commit()
    db.refresh(project)
    return ProjectService(db).payload(project)


@router.get("/{project_id}")
def get_project(project_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    ProjectService(db).require_view(user, project)
    return ProjectService(db).payload(project)


@router.put("/{project_id}")
def update_project(project_id: int, payload: ProjectUpdate, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    project = ProjectService(db).update(user, project_id, payload.model_dump(exclude_unset=True))
    db.commit()
    return ProjectService(db).payload(project)


@router.post("/due-dates")
def set_due_dates(payload: DueDateBatch, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = ProjectService(db)
    saved = []
    for item in payload.items:
        project = service.update(user, item.id, {"due_at": item.due_at})
        saved.append(project.id)
    db.commit()
    return {"updated": saved}


@router.post("/reminders/run")
def run_reminders(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    sent = ProjectService(db).run()
    db.commit()
    return {"sent": sent, "requested_by": user.id}


@router.post("/reminders/test-email")
def test_project_email(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    content = compose(
        user.email.split("@", 1)[0],
        "Project reminder test",
        "This is a test of project due reminders. A real reminder includes the project name and the due time in PKT.",
        "/admin/projects",
    )
    try:
        status = deliver(user.email, user.email, content)
    except Exception:
        status = "failed"
    return {"status": status}
