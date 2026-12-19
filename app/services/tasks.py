from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session, joinedload

from app.models.employee import Employee
from app.models.enums import ExceptionType, TaskStatus
from app.models.task import Task
from app.models.task_checklist_item import TaskChecklistItem
from app.models.task_time_log import TaskTimeLog
from app.models.user import User
from app.core.text_guard import EMPLOYEE_TASK_STATUSES
from app.core.violations import raise_violation
from app.services.audit import AuditService
from app.services.exceptions import ExceptionService
from app.services.notifications import NotificationService
from app.core.time import now_utc, today_pkt

CHECKLIST_TEMPLATES: dict[str, list[str]] = {
    "outreach": [
        "Review lead list",
        "Send initial emails",
        "Complete LinkedIn outreach",
        "Record responses",
        "Complete follow-ups",
        "Update CRM",
        "Submit daily report",
    ],
    "research": [
        "Define research scope",
        "Gather source materials",
        "Analyze findings",
        "Document conclusions",
        "Share summary with team",
    ],
    "general": [
        "Review task requirements",
        "Execute primary work",
        "Validate output",
        "Submit completion notes",
    ],
}


class TaskService:
    def __init__(self, db: Session):
        self.db = db
        self.exceptions = ExceptionService(db)
        self.audit = AuditService(db)

    def _generate_checklist(self, task: Task):
        template_key = (task.task_type or "general").lower()
        items = CHECKLIST_TEMPLATES.get(template_key, CHECKLIST_TEMPLATES["general"])
        for idx, label in enumerate(items):
            self.db.add(
                TaskChecklistItem(
                    task_id=task.id,
                    label=label,
                    sort_order=idx,
                    is_auto_generated=True,
                )
            )

    def create_task(self, data: dict, assigned_by: User | None = None) -> Task:
        employee = self.db.get(Employee, data["assigned_employee_id"])
        if not employee:
            raise HTTPException(status_code=404, detail="Choose an employee")
        task = Task(
            title=data["title"],
            description=data.get("description"),
            priority=data.get("priority", "medium"),
            assigned_employee_id=data["assigned_employee_id"],
            assigned_by_id=assigned_by.id if assigned_by else None,
            due_date=data.get("due_date"),
            estimated_minutes=data.get("estimated_minutes"),
            task_type=data.get("task_type", "general"),
            notes=data.get("notes"),
        )
        self.db.add(task)
        self.db.flush()
        if data.get("auto_checklist", True):
            self._generate_checklist(task)
        if assigned_by:
            self.audit.log("task_created", assigned_by, "task", task.id, None, {"title": task.title})
            from app.services.activity_log import ActivityLogService

            ActivityLogService(self.db).task_created(assigned_by, task)
            count = int(data.get("attachment_count") or 0)
            detail = f"You have been assigned: {task.title}"
            if count:
                detail += f" with {count} instruction file{'s' if count != 1 else ''}."
            NotificationService(self.db).notify_employee(
                task.assigned_employee_id,
                "New task assigned",
                detail,
                "task",
                "/employee/tasks",
            )
        return task

    def create_employee_task(self, employee_id: int, user: User, data: dict) -> Task:
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")
        task = Task(
            title=data["title"],
            description=data.get("description"),
            priority=data.get("priority", "medium"),
            assigned_employee_id=employee_id,
            assigned_by_id=None,
            due_date=data.get("due_date") or today_pkt(),
            task_type=data.get("task_type", "general"),
            notes=data.get("notes"),
            status=TaskStatus.PENDING_APPROVAL,
        )
        self.db.add(task)
        self.db.flush()
        from app.services.activity_log import ActivityLogService

        ActivityLogService(self.db).task_created(user, task)
        self.audit.log("task_submitted", user, "task", task.id, None, {"title": task.title})
        NotificationService(self.db).notify_admins(
            "Task approval needed",
            f"{employee.name} submitted a daily task: {task.title}",
            "task",
            "/admin/tasks",
        )
        return task

    def approve_task(self, task_id: int, admin: User) -> Task:
        task = self.db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.status != TaskStatus.PENDING_APPROVAL:
            raise HTTPException(status_code=400, detail="Task is not pending approval")
        task.status = TaskStatus.NOT_STARTED
        self.audit.log("task_approved", admin, "task", task.id, None, {"title": task.title})
        NotificationService(self.db).notify_employee(
            task.assigned_employee_id,
            "Task approved",
            f"Your task was approved: {task.title}",
            "task",
            "/employee/tasks",
        )
        return task

    def reject_task(self, task_id: int, admin: User, reason: str | None = None) -> Task:
        task = self.db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.status != TaskStatus.PENDING_APPROVAL:
            raise HTTPException(status_code=400, detail="Task is not pending approval")
        task.status = TaskStatus.REJECTED
        if reason:
            task.notes = reason
        self.audit.log("task_rejected", admin, "task", task.id, None, {"title": task.title})
        NotificationService(self.db).notify_employee(
            task.assigned_employee_id,
            "Task rejected",
            reason or f"Your task was not approved: {task.title}",
            "task",
            "/employee/tasks",
        )
        return task

    def _ensure_task_actionable(self, task: Task):
        if task.status == TaskStatus.PENDING_APPROVAL:
            raise_violation(None, "task_pending_approval", status_code=400)
        if task.status == TaskStatus.REJECTED:
            raise_violation(None, "task_rejected", status_code=400)

    def update_task(self, task_id: int, data: dict, user: User | None = None, employee_owned: bool = False) -> Task:
        task = self.db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if employee_owned:
            self._ensure_task_actionable(task)
            data.pop("progress", None)
            data.pop("estimated_minutes", None)
            if data.get("status") and data["status"] not in EMPLOYEE_TASK_STATUSES:
                raise HTTPException(status_code=400, detail="That status cannot be set on your own task")
            data.pop("assigned_employee_id", None)
        from app.services.revisions import bump_version, record_revision
        from app.services.task_lateness import is_overdue

        if task.completed_at and data.get("due_date") and data.get("due_date") != task.due_date:
            data = {**data}
        previous = {
            "status": task.status,
            "due_date": str(task.due_date) if task.due_date else None,
            "notes": task.notes,
            "title": task.title,
            "assigned_employee_id": task.assigned_employee_id,
        }
        bump_version(task, data.pop("version", None))
        delay_reason = data.pop("delay_reason", None)
        if not employee_owned and data.get("assigned_employee_id"):
            task.assigned_employee_id = data.pop("assigned_employee_id")
        for field in ["title", "description", "priority", "due_date", "estimated_minutes", "status", "progress", "notes"]:
            if field in data and data[field] is not None:
                setattr(task, field, data[field])
        if data.get("status") == TaskStatus.IN_PROGRESS and not task.started_at:
            task.started_at = now_utc()
        completing = data.get("status") == TaskStatus.COMPLETED and not task.completed_at
        if data.get("status") == TaskStatus.COMPLETED:
            if not task.completed_at:
                task.completed_at = now_utc()
                task.due_date_at_completion = task.due_date
                task.completed_late = bool(task.due_date and today_pkt() > task.due_date)
                if delay_reason:
                    task.delay_reason = str(delay_reason)[:500]
            task.status = TaskStatus.COMPLETED
            task.progress = 100
        elif task.status not in {TaskStatus.COMPLETED, TaskStatus.CANCELLED} and is_overdue(task):
            task.status = TaskStatus.OVERDUE
            self.exceptions.create(
                task.assigned_employee_id,
                ExceptionType.OVERDUE_TASK,
                f"Overdue task: {task.title}",
                f"Task was due on {task.due_date.isoformat()}",
                "task",
                task.id,
            )
        if user:
            task.edited_at = now_utc()
            task.edited_by_id = user.id
            self.audit.log("task_updated", user, "task", task.id, {"status": previous["status"]}, {"status": task.status, "progress": task.progress})
            from app.services.activity_log import ActivityLogService

            ActivityLogService(self.db).task_changes(user, task, previous)
            record_revision(
                self.db,
                user,
                "task",
                task.id,
                task.version,
                previous,
                {
                    "status": task.status,
                    "due_date": str(task.due_date) if task.due_date else None,
                    "notes": task.notes,
                    "title": task.title,
                    "assigned_employee_id": task.assigned_employee_id,
                },
            )
            if completing and task.completed_late:
                self._notify_late(task, user)
        return task

    def _notify_late(self, task: Task, user: User) -> None:
        notes = NotificationService(self.db)
        label = task.title
        notes.notify_admins("Task completed late", f"{label} was completed after its due date.", "task", "/admin/tasks")
        if task.assigned_by_id and task.assigned_by_id != user.id:
            notes.create(task.assigned_by_id, "Task completed late", f"{label} was completed after its due date.", "task", "/employee/team")

    def toggle_checklist_item(self, item_id: int, completed: bool, user: User | None = None, task_id: int | None = None):
        item = self.db.get(TaskChecklistItem, item_id)
        if not item or (task_id is not None and item.task_id != task_id):
            raise HTTPException(status_code=404, detail="Checklist item not found")
        task = self.db.get(Task, item.task_id)
        if task:
            self._ensure_task_actionable(task)
        item.is_completed = completed
        item.completed_at = now_utc() if completed else None
        task = self.db.get(Task, item.task_id)
        if task:
            items = self.db.query(TaskChecklistItem).filter(TaskChecklistItem.task_id == task.id).all()
            if items:
                task.progress = int(sum(1 for i in items if i.is_completed) / len(items) * 100)
        return item

    def start_timer(self, task_id: int, employee_id: int) -> TaskTimeLog:
        task = self.db.get(Task, task_id)
        if not task or task.assigned_employee_id != employee_id:
            raise HTTPException(status_code=404, detail="Task not found")
        self._ensure_task_actionable(task)
        log = TaskTimeLog(task_id=task_id, employee_id=employee_id, started_at=now_utc())
        self.db.add(log)
        if task.status == TaskStatus.NOT_STARTED:
            task.status = TaskStatus.IN_PROGRESS
            task.started_at = now_utc()
        return log

    def stop_timer(self, log_id: int, employee_id: int | None = None) -> TaskTimeLog:
        log = self.db.get(TaskTimeLog, log_id)
        if not log or log.ended_at:
            raise_violation(None, "invalid_time_log", status_code=400)
        if employee_id is not None and log.employee_id != employee_id:
            raise_violation(None, "not_your_time_log", status_code=403)
        now = now_utc()
        log.ended_at = now
        log.duration_minutes = int((now - log.started_at).total_seconds() // 60)
        task = self.db.get(Task, log.task_id)
        if task:
            total = (
                self.db.query(func.coalesce(func.sum(TaskTimeLog.duration_minutes), 0))
                .filter(TaskTimeLog.task_id == task.id, TaskTimeLog.ended_at.isnot(None))
                .scalar()
                or 0
            )
            task.actual_minutes = int(total) + (log.duration_minutes or 0)
        return log

    def list_tasks(self, employee_id: int | None = None, status: str | None = None, limit: int | None = 500):
        stmt = select(Task).options(joinedload(Task.checklist_items))
        if employee_id:
            stmt = stmt.where(Task.assigned_employee_id == employee_id)
        if status:
            stmt = stmt.where(Task.status == status)
        stmt = stmt.order_by(Task.due_date.asc().nullslast(), Task.created_at.desc())
        if limit:
            stmt = stmt.limit(limit)
        return list(self.db.scalars(stmt).unique().all())

    def present(self, task: Task):
        from app.schemas.hrm import ChecklistItemOut, TaskOut
        from app.services.task_lateness import task_timing

        out = TaskOut.model_validate(task)
        timing = task_timing(task)
        out.overdue = timing["overdue"]
        out.completed_late = timing["completed_late"]
        out.late_label = timing["late_label"]
        out.display_status = timing["display_status"]
        out.delay_reason = timing["delay_reason"]
        out.version = timing["version"]
        items = sorted(task.checklist_items or [], key=lambda item: item.sort_order)
        out.checklist_items = [ChecklistItemOut.model_validate(item) for item in items]
        return out

    def list_tasks_due_today(self, employee_id: int, limit: int = 10) -> list[Task]:
        today = today_pkt()
        active_statuses = [
            TaskStatus.NOT_STARTED,
            TaskStatus.IN_PROGRESS,
            TaskStatus.BLOCKED,
            TaskStatus.OVERDUE,
        ]
        priority_order = case(
            (Task.priority == "urgent", 0),
            (Task.priority == "high", 1),
            (Task.priority == "medium", 2),
            else_=3,
        )
        return (
            self.db.query(Task)
            .filter(
                Task.assigned_employee_id == employee_id,
                Task.due_date == today,
                Task.status.in_(active_statuses),
            )
            .order_by(priority_order, Task.created_at.asc())
            .limit(limit)
            .all()
        )

    def dashboard_stats(self, employee_id: int | None = None) -> dict:
        today = today_pkt()
        closed = [TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.PENDING_APPROVAL, TaskStatus.REJECTED]
        q = self.db.query(
            func.count(Task.id),
            func.sum(case((
                and_(
                    Task.status.notin_(closed),
                    Task.due_date.isnot(None),
                    Task.completed_at.is_(None),
                    Task.due_date < today,
                ),
                1,
            ), else_=0)),
            func.sum(case((Task.status.notin_(closed), 1), else_=0)),
            func.sum(case((and_(Task.completed_at.isnot(None), func.date(Task.completed_at) == today), 1), else_=0)),
            func.sum(case((Task.status == TaskStatus.COMPLETED, 1), else_=0)),
            func.sum(case((Task.status == TaskStatus.IN_PROGRESS, 1), else_=0)),
        )
        if employee_id:
            q = q.filter(Task.assigned_employee_id == employee_id)
        total, overdue, active, completed_today, completed, in_progress = q.one()
        return {
            "total": int(total or 0),
            "completed": int(completed or 0),
            "overdue": int(overdue or 0),
            "total_active": int(active or 0),
            "completed_today": int(completed_today or 0),
            "in_progress": int(in_progress or 0),
        }

    def task_summary(self, employee_id: int) -> dict:
        today = today_pkt()
        row = (
            self.db.query(
                func.count(Task.id),
                func.sum(case((Task.status == TaskStatus.COMPLETED, 1), else_=0)),
                func.sum(case((Task.status.in_([TaskStatus.NOT_STARTED, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED]), 1), else_=0)),
                func.sum(case((Task.status == TaskStatus.OVERDUE, 1), else_=0)),
                func.sum(case((and_(Task.due_date == today, Task.status != TaskStatus.COMPLETED), 1), else_=0)),
            )
            .filter(Task.assigned_employee_id == employee_id)
            .one()
        )
        total, completed, pending, overdue, due_today = row
        return {
            "total": int(total or 0),
            "completed": int(completed or 0),
            "pending": int(pending or 0),
            "overdue": self._overdue_count(employee_id),
            "due_today": int(due_today or 0),
        }

    def _overdue_count(self, employee_id: int | None = None) -> int:
        from app.services.task_lateness import is_overdue

        query = self.db.query(Task)
        if employee_id:
            query = query.filter(Task.assigned_employee_id == employee_id)
        return sum(1 for task in query.all() if is_overdue(task))
