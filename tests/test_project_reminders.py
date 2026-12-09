import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

_db = Path(tempfile.gettempdir()) / "vectorise-project-reminder-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"
os.environ["BREVO_API_KEY"] = ""

from app.core.time import now_utc
from app.database import Base, SessionLocal, engine
from app.models.employee import Employee
from app.models.project import ProjectReminder
from app.models.user import User
from app.services.auth import hash_password
from app.services.projects import ProjectService
import app.models  # noqa: F401


class ProjectReminderTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.owner = Employee(name="Project Ada", email="project.ada@example.com", role="employee", status="active")
        self.db.add(self.owner)
        self.db.flush()
        self.user = User(email="project.ada@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.owner.id, is_active=True)
        self.admin = User(email="project.admin@example.com", hashed_password=hash_password("secret123"), role="admin", is_active=True)
        self.db.add_all([self.user, self.admin])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _project(self, hours=2, status="active"):
        due = (now_utc() + timedelta(hours=hours)).replace(microsecond=0).isoformat()
        project = ProjectService(self.db).create(self.admin, "Portal rebuild", self.owner.id, due, None, [])
        project.status = status
        self.db.commit()
        return project

    def test_each_offset_sends_once_and_a_rerun_does_not_duplicate(self):
        project = self._project(hours=2)
        service = ProjectService(self.db)
        first = service.run()
        self.db.commit()
        second = service.run()
        self.db.commit()
        rows = self.db.query(ProjectReminder).filter(ProjectReminder.project_id == project.id).all()
        self.assertGreaterEqual(first, 3)
        self.assertEqual(second, 0)
        self.assertEqual(len(rows), first)
        self.assertEqual(len({row.kind for row in rows}), first)

    def test_missed_run_catches_up_and_a_new_due_date_resets(self):
        project = self._project(hours=2)
        service = ProjectService(self.db)
        service.run()
        self.db.commit()
        later = (now_utc() + timedelta(days=20)).replace(microsecond=0).isoformat()
        service.update(self.admin, project.id, {"due_at": later})
        self.db.commit()
        self.assertEqual(self.db.query(ProjectReminder).filter(ProjectReminder.project_id == project.id).count(), 0)
        self.assertEqual(service.run(), 0)

    def test_completed_projects_send_nothing(self):
        self._project(status="completed")
        self.assertEqual(ProjectService(self.db).run(), 0)

    def test_email_failure_does_not_break_the_run(self):
        project = self._project()
        with patch("app.services.notifications.NotificationService.create", side_effect=RuntimeError("mail down")):
            sent = ProjectService(self.db).run()
        self.db.commit()
        self.assertEqual(sent, 0)
        self.assertIsNotNone(self.db.get(type(project), project.id))


if __name__ == "__main__":
    unittest.main()
