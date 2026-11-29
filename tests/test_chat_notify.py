import os
import tempfile
import unittest
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-chat-notify-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"
os.environ["BREVO_API_KEY"] = ""

from app.database import Base, SessionLocal, engine
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.user import User
from app.services.auth import hash_password
from app.services.chat import ChatService
import app.models  # noqa: F401


class ChatNotifyTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def _person(self, name: str, email: str, role: str) -> User:
        employee = None
        if role == "employee":
            employee = Employee(name=name, email=email, role="employee", status="active")
            self.db.add(employee)
            self.db.flush()
        user = User(
            email=email,
            hashed_password=hash_password("secret123"),
            role=role,
            employee_id=employee.id if employee else None,
            is_active=True,
        )
        self.db.add(user)
        self.db.flush()
        return user

    def test_a_message_notifies_the_other_employee_and_an_admin(self):
        ada = self._person("Ada Khan", "ada@example.com", "employee")
        ben = self._person("Ben Ali", "ben@example.com", "employee")
        admin = self._person("Admin", "admin@example.com", "admin")
        chat = ChatService(self.db)
        with_ben = chat.find_or_create_direct(ada.id, ben.id)
        self.db.commit()
        chat.send_message(with_ben.id, ada, "Are you free?")
        self.db.commit()
        with_admin = chat.find_or_create_direct(ada.id, admin.id)
        self.db.commit()
        chat.send_message(with_admin.id, ada, "Need a decision")
        self.db.commit()

        own = self.db.query(Notification).filter(Notification.user_id == ada.id).all()
        ben_notes = self.db.query(Notification).filter(Notification.user_id == ben.id).all()
        admin_notes = self.db.query(Notification).filter(Notification.user_id == admin.id).all()
        self.assertEqual(own, [])
        self.assertEqual(len(ben_notes), 1)
        self.assertEqual(ben_notes[0].title, "Message from Ada Khan")
        self.assertEqual(ben_notes[0].message, "You received a message from Ada Khan. Please open your portal.")
        self.assertEqual(ben_notes[0].notification_type, "message")
        self.assertEqual(ben_notes[0].link, f"/employee/chat?conversation={with_ben.id}")
        self.assertNotIn("Are you free?", ben_notes[0].message)
        self.assertEqual(len(admin_notes), 1)
        self.assertEqual(admin_notes[0].link, f"/admin/chat?conversation={with_admin.id}")
        self.assertIn("Ada Khan", admin_notes[0].message)


if __name__ == "__main__":
    unittest.main()
