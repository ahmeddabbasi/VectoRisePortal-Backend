import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-interaction-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi import HTTPException

from app.database import Base, SessionLocal, engine
from app.models.chat import ChatConversation, ChatMessage, ChatParticipant
from app.models.employee import Employee
from app.models.enums import TaskStatus
from app.models.hr_evaluation import HREvaluation
from app.models.notification import Notification
from app.models.task import Task
from app.models.user import User
from app.schemas.hrm import HREvaluationIn, HREvaluationUpdate
from app.services.auth import hash_password
from app.services.chat import ChatService
from app.services.evaluations import create_evaluation, evaluation_view, update_evaluation
from app.services.task_lateness import is_completed_late, is_overdue, late_label
from app.services.tasks import TaskService
import app.models  # noqa: F401


class InteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)

    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.employee = Employee(name="Worker Edit", email="worker-edit@example.com", role="employee", status="active")
        self.other = Employee(name="Other Edit", email="other-edit@example.com", role="employee", status="active")
        self.db.add_all([self.employee, self.other])
        self.db.flush()
        self.admin = User(email="admin-edit@example.com", hashed_password=hash_password("admin123"), role="admin", is_active=True)
        self.employee_user = User(email="worker-edit@example.com", hashed_password=hash_password("employee123"), role="employee", employee_id=self.employee.id, is_active=True)
        self.other_user = User(email="other-edit@example.com", hashed_password=hash_password("employee123"), role="employee", employee_id=self.other.id, is_active=True)
        self.db.add_all([self.admin, self.employee_user, self.other_user])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_overdue_task_can_be_completed_late_and_due_date_edit_does_not_change_it(self):
        task = Task(
            title="Late pack",
            assigned_employee_id=self.employee.id,
            due_date=date(2020, 1, 1),
            status=TaskStatus.OVERDUE,
        )
        self.db.add(task)
        self.db.commit()
        self.assertTrue(is_overdue(task, today=date(2026, 12, 19)))
        updated = TaskService(self.db).update_task(task.id, {"status": "completed", "delay_reason": "Waiting on files"}, self.employee_user, employee_owned=True)
        self.db.commit()
        self.assertEqual(updated.status, TaskStatus.COMPLETED)
        self.assertTrue(updated.completed_late)
        self.assertEqual(updated.due_date_at_completion, date(2020, 1, 1))
        self.assertTrue(is_completed_late(updated))
        self.assertTrue(late_label(updated))
        TaskService(self.db).update_task(task.id, {"due_date": date(2026, 12, 30)}, self.admin)
        self.db.commit()
        self.db.refresh(updated)
        self.assertTrue(updated.completed_late)
        self.assertEqual(updated.due_date_at_completion, date(2020, 1, 1))
        self.assertFalse(is_overdue(updated))

    def test_pkt_boundary_uses_the_pakistan_calendar_day(self):
        task = Task(title="Boundary", assigned_employee_id=self.employee.id, due_date=date(2026, 12, 18), status=TaskStatus.COMPLETED)
        task.completed_at = datetime(2026, 12, 18, 18, 59, tzinfo=timezone.utc)  # 11:59 PM PKT
        task.due_date_at_completion = date(2026, 12, 18)
        task.completed_late = False
        self.assertFalse(is_completed_late(task))
        task.completed_at = datetime(2026, 12, 18, 19, 1, tzinfo=timezone.utc)  # 12:01 AM PKT on the 19th
        task.completed_late = True
        self.assertTrue(is_completed_late(task))

    def test_chat_edit_window_and_other_person_cannot_edit(self):
        conv = ChatConversation(title="Direct")
        self.db.add(conv)
        self.db.flush()
        self.db.add_all([
            ChatParticipant(conversation_id=conv.id, user_id=self.employee_user.id),
            ChatParticipant(conversation_id=conv.id, user_id=self.other_user.id),
        ])
        self.db.flush()
        msg = ChatService(self.db).send_message(conv.id, self.employee_user, "Hello")
        self.db.commit()
        edited = ChatService(self.db).edit_message(msg.id, self.employee_user, "Hello again", msg.version)
        self.assertEqual(edited.body, "Hello again")
        with self.assertRaises(HTTPException) as denied:
            ChatService(self.db).edit_message(msg.id, self.other_user, "Nope")
        self.assertEqual(denied.exception.status_code, 403)
        msg.created_at = datetime.now(timezone.utc) - timedelta(minutes=16)
        self.db.commit()
        with self.assertRaises(HTTPException) as expired:
            ChatService(self.db).delete_message(msg.id, self.employee_user)
        self.assertEqual(expired.exception.status_code, 403)

    def test_evaluation_edit_notifies_on_score_change_and_hides_private_notes(self):
        row = create_evaluation(
            self.db,
            self.admin,
            HREvaluationIn(employee_id=self.employee.id, period_start=date(2026, 12, 1), period_end=date(2026, 12, 7), score=80, comments="Clear", private_notes="Secret"),
        )
        self.db.commit()
        before = self.db.query(Notification).filter(Notification.user_id == self.employee_user.id).count()
        update_evaluation(self.db, self.admin, row.id, HREvaluationUpdate(evidence="Typo fix only", version=row.version))
        self.db.commit()
        self.assertEqual(self.db.query(Notification).filter(Notification.user_id == self.employee_user.id).count(), before)
        update_evaluation(self.db, self.admin, row.id, HREvaluationUpdate(score=84, version=row.version))
        self.db.commit()
        notes = self.db.query(Notification).filter(Notification.user_id == self.employee_user.id).all()
        self.assertEqual(len(notes), before + 1)
        self.assertNotIn("84", notes[-1].message)
        self.assertNotIn("Secret", notes[-1].message)
        view = evaluation_view(self.db, row, private=False)
        self.assertNotIn("private_notes", view)
        with self.assertRaises(HTTPException) as conflict:
            update_evaluation(self.db, self.admin, row.id, HREvaluationUpdate(score=90, version=1))
        self.assertEqual(conflict.exception.status_code, 409)

    def test_other_employee_cannot_edit_someone_elses_evaluation(self):
        row = HREvaluation(employee_id=self.employee.id, evaluator_id=self.admin.id, period_start=date(2026, 12, 1), period_end=date(2026, 12, 7), score=70)
        self.db.add(row)
        self.db.commit()
        with self.assertRaises(HTTPException) as denied:
            update_evaluation(self.db, self.other_user, row.id, HREvaluationUpdate(score=10))
        self.assertEqual(denied.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
