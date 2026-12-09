"""Projects, due times in PKT, and reminder catch-up. A reminder row is the record that it was sent."""

import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.text_guard import optional_text, require_text
from app.core.time import as_utc, format_pkt, now_utc, to_pkt
from app.models.employee import Employee
from app.models.project import Project, ProjectMember, ProjectReminder
from app.models.user import User
from app.services.activity_log import ActivityLogService
from app.services.hierarchy import HierarchyService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

OPEN = {"active"}
CLOSED = {"completed", "cancelled"}


def parse_pkt_due(value: str) -> datetime:
    text = (value or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="A due date and time is required")
    try:
        if text.endswith("Z") or "+" in text[10:]:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Enter a due date and time") from exc
    from app.core.time import PKT

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PKT)
    return as_utc(parsed)


class ProjectService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)
        self.hierarchy = HierarchyService(db)

    def _names(self) -> dict[int, str]:
        return {row.id: row.name for row in self.db.query(Employee).all()}

    def _visible_ids(self, user: User) -> set[int] | None:
        if user.role == "admin":
            return None
        if not user.employee_id:
            return set()
        reports = set(self.hierarchy.report_ids(user.employee_id))
        return {user.employee_id, *reports}

    def can_view(self, user: User, project: Project) -> bool:
        visible = self._visible_ids(user)
        if visible is None:
            return True
        member_ids = {row.employee_id for row in project.members}
        member_ids.add(project.owner_employee_id)
        return bool(member_ids & visible)

    def require_view(self, user: User, project: Project) -> None:
        if not self.can_view(user, project):
            raise HTTPException(status_code=403, detail="You cannot view that project")

    def list_projects(self, user: User, missing_due: bool = False) -> list[dict]:
        rows = self.db.query(Project).order_by(Project.due_at.is_(None).desc(), Project.due_at.asc(), Project.id.desc()).all()
        names = self._names()
        result = []
        for project in rows:
            if not self.can_view(user, project):
                continue
            if missing_due and project.due_at is not None:
                continue
            result.append(self.payload(project, names))
        return result

    def payload(self, project: Project, names: dict[int, str] | None = None) -> dict:
        names = names or self._names()
        due = as_utc(project.due_at) if project.due_at else None
        overdue = bool(due and project.status in OPEN and due < now_utc())
        return {
            "id": project.id,
            "name": project.name,
            "description": project.description,
            "owner_employee_id": project.owner_employee_id,
            "owner_name": names.get(project.owner_employee_id),
            "member_ids": [row.employee_id for row in project.members],
            "member_names": [names.get(row.employee_id) for row in project.members],
            "due_at": due.isoformat().replace("+00:00", "Z") if due else None,
            "due_label": format_pkt(due) if due else None,
            "overdue": overdue,
            "status": project.status,
        }

    def create(self, user: User, name: str, owner_employee_id: int, due_at: str, description: str | None, member_ids: list[int]) -> Project:
        if user.role != "admin":
            raise HTTPException(status_code=403, detail="Only an admin can create a project")
        due = parse_pkt_due(due_at)
        if due <= now_utc():
            raise HTTPException(status_code=422, detail="The due time must be in the future")
        if not self.db.get(Employee, owner_employee_id):
            raise HTTPException(status_code=404, detail="Choose a project owner")
        project = Project(
            name=require_text(name, max_length=160, allow_newlines=False),
            description=optional_text(description, max_length=2000),
            owner_employee_id=owner_employee_id,
            due_at=due,
            status="active",
            created_by_user_id=user.id,
        )
        self.db.add(project)
        self.db.flush()
        self._set_members(project, member_ids, owner_employee_id)
        return project

    def update(self, user: User, project_id: int, changes: dict) -> Project:
        if user.role != "admin":
            raise HTTPException(status_code=403, detail="Only an admin can edit a project")
        project = self.db.get(Project, project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        if "due_at" in changes and changes["due_at"]:
            due = parse_pkt_due(changes["due_at"])
            previous = as_utc(project.due_at) if project.due_at else None
            if previous != due:
                ActivityLogService(self.db).record(
                    action_type="project_due_changed",
                    entity_type="project",
                    entity_id=project.id,
                    actor_id=user.id,
                    target_employee_id=project.owner_employee_id,
                    metadata={"old_due": previous.isoformat() if previous else None, "new_due": due.isoformat(), "name": project.name},
                )
                self.db.query(ProjectReminder).filter(ProjectReminder.project_id == project.id).delete(synchronize_session=False)
                project.due_at = due
        if "status" in changes and changes["status"]:
            if changes["status"] not in {"active", "completed", "cancelled"}:
                raise HTTPException(status_code=422, detail="Choose active, completed, or cancelled")
            project.status = changes["status"]
        if "name" in changes and changes["name"]:
            project.name = require_text(changes["name"], max_length=160, allow_newlines=False)
        if "description" in changes:
            project.description = optional_text(changes["description"], max_length=2000)
        if "member_ids" in changes and changes["member_ids"] is not None:
            self._set_members(project, changes["member_ids"], project.owner_employee_id)
        return project

    def _set_members(self, project: Project, member_ids: list[int], owner_id: int) -> None:
        unique = []
        for employee_id in member_ids:
            if employee_id == owner_id or employee_id in unique:
                continue
            if not self.db.get(Employee, employee_id):
                raise HTTPException(status_code=404, detail="Choose a project member")
            unique.append(employee_id)
        self.db.query(ProjectMember).filter(ProjectMember.project_id == project.id).delete(synchronize_session=False)
        for employee_id in unique:
            self.db.add(ProjectMember(project_id=project.id, employee_id=employee_id))
        self.db.flush()

    def _offsets(self) -> list[int]:
        raw = self.settings.get("project_reminder_offsets", "4320,1440,180,0")
        values = []
        for part in raw.split(","):
            try:
                minutes = int(part.strip())
            except ValueError:
                continue
            if 0 <= minutes <= 43200:
                values.append(minutes)
        return values or [4320, 1440, 180, 0]

    def _kinds_due(self, project: Project, now: datetime) -> list[str]:
        if project.status in CLOSED or not project.due_at:
            return []
        due = as_utc(project.due_at)
        kinds = []
        for minutes in self._offsets():
            if now >= due - timedelta(minutes=minutes):
                kinds.append(f"before_{minutes}")
        if self.settings.get_bool("project_overdue_daily", True) and now >= due:
            cap = self.settings.get_int("project_overdue_cap", 14)
            start = to_pkt(due).date()
            today = to_pkt(now).date()
            day = start
            sent_days = 0
            while day <= today and sent_days < cap:
                kinds.append(f"overdue_{day.isoformat()}")
                sent_days += 1
                day += timedelta(days=1)
        return kinds

    def _recipients(self, project: Project) -> list[User]:
        employee_ids = set()
        if self.settings.get_bool("project_remind_owner", True):
            employee_ids.add(project.owner_employee_id)
        if self.settings.get_bool("project_remind_members", True):
            employee_ids.update(row.employee_id for row in project.members)
        users = self.db.query(User).filter(User.employee_id.in_(employee_ids), User.is_active.is_(True)).all() if employee_ids else []
        found = {user.id: user for user in users}
        if self.settings.get_bool("project_remind_lead", True):
            lead_ids = set()
            for employee_id in employee_ids:
                lead_ids.update(self.hierarchy.lead_ids(employee_id))
            if lead_ids:
                leads = self.db.query(User).filter(User.employee_id.in_(lead_ids), User.is_active.is_(True)).all()
                for lead in leads:
                    found[lead.id] = lead
        return list(found.values())

    def run(self, now: datetime | None = None) -> int:
        from app.services.notifications import NotificationService

        moment = now or now_utc()
        sent = 0
        notes = NotificationService(self.db)
        for project in self.db.query(Project).filter(Project.status == "active", Project.due_at.is_not(None)).all():
            due_key = as_utc(project.due_at).replace(microsecond=0).isoformat()
            due_label = format_pkt(as_utc(project.due_at))
            for kind in self._kinds_due(project, moment):
                overdue = kind.startswith("overdue_")
                title = f"Project overdue: {project.name}" if overdue else f"Project due: {project.name}"
                message = f"{project.name} is due {due_label}. Please open your portal."
                for user in self._recipients(project):
                    if self.db.query(ProjectReminder).filter(
                        ProjectReminder.project_id == project.id,
                        ProjectReminder.kind == kind,
                        ProjectReminder.recipient_user_id == user.id,
                        ProjectReminder.due_key == due_key,
                    ).first():
                        continue
                    link = "/admin/projects" if user.role == "admin" else "/employee/projects"
                    try:
                        with self.db.begin_nested():
                            self.db.add(ProjectReminder(
                                project_id=project.id,
                                kind=kind,
                                recipient_user_id=user.id,
                                due_key=due_key,
                            ))
                            self.db.flush()
                            notes.create(user.id, title, message, "project", link, to_account=True)
                        sent += 1
                    except IntegrityError:
                        logger.info("Project reminder was already recorded")
                    except Exception:
                        logger.info("Project reminder could not be sent")
        return sent
