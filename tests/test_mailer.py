import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

_db = Path(tempfile.gettempdir()) / "vectorise-mailer-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"
os.environ["BREVO_API_KEY"] = ""
os.environ["PORTAL_PUBLIC_URL"] = "https://portal.vectorise.dev"

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models.employee import Employee
from app.models.user import User
from app.core.time import now_utc
from app.services.auth import hash_password
from app.services.mailer import compose, deliver, inbox_path, send_for_user


class MailerTests(unittest.TestCase):
    def test_inbox_link_stays_inside_the_portal(self):
        self.assertEqual(inbox_path("/employee/tasks"), "/employee/tasks")
        self.assertEqual(inbox_path("https://evil.example"), "/employee/notifications")
        self.assertEqual(inbox_path("//evil.example"), "/employee/notifications")

    def test_email_quotes_the_notification_and_opens_the_portal(self):
        content = compose("Ada <script>", "Schedule approved", "Your week was approved.", "/employee/schedule")
        self.assertIn("Schedule approved", content["text"])
        self.assertIn("Your week was approved.", content["text"])
        self.assertEqual(content["text"].count("https://portal.vectorise.dev/employee/schedule"), 1)
        self.assertEqual(content["url"], "https://portal.vectorise.dev/employee/schedule")
        self.assertNotIn("https://www.vectorise.dev", content["html"])
        self.assertNotIn("https://www.vectorise.dev", content["text"])
        self.assertIn("Ada &lt;script&gt;", content["html"])
        self.assertNotIn("<script>", content["html"])
        self.assertNotIn("#b6e23a", content["html"])
        self.assertEqual(content["html"].count("https://portal.vectorise.dev/employee/schedule"), 1)
        self.assertIn(">Open portal</a>", content["html"])

    def test_missing_key_does_not_call_brevo(self):
        settings.brevo_api_key = ""
        with patch("app.services.mailer.urlopen") as opened:
            result = deliver("ada@example.com", "Ada", compose("Ada", "Hello", "Body", None))
        self.assertEqual(result, "skipped")
        opened.assert_not_called()

    def test_deliver_posts_the_notification_without_putting_the_key_in_the_body(self):
        settings.brevo_api_key = "test-key"
        settings.brevo_sender_email = "contact@vectorise.dev"
        settings.brevo_sender_name = "VectoRise"
        content = compose("Ada", "Task update", "A task is ready for you", "/employee/notifications")

        class Response:
            status = 201

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("app.services.mailer.urlopen", return_value=Response()) as opened:
            result = deliver("ada@example.com", "Ada", content)
        self.assertEqual(result, "ok")
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(request.get_header("Api-key"), "test-key")
        body = json.loads(request.data.decode())
        self.assertEqual(body["to"][0]["email"], "ada@example.com")
        self.assertEqual(body["sender"]["email"], "contact@vectorise.dev")
        self.assertIn("A task is ready for you", body["textContent"])
        self.assertNotIn("test-key", request.data.decode())

    def test_mail_uses_the_profile_email_and_skips_the_sign_in_email(self):
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        try:
            employee = Employee(name="Ada Mail", email="ada.login@example.com", role="employee", status="active")
            db.add(employee)
            db.flush()
            user = User(
                email="ada.login@example.com",
                hashed_password=hash_password("employee123"),
                role="employee",
                employee_id=employee.id,
                is_active=True,
            )
            db.add(user)
            db.commit()
            payload = {"user_id": user.id, "title": "Hello", "message": "Body", "link": "/employee/notifications"}
            with patch("app.services.mailer.deliver") as opened:
                skipped = send_for_user(db, payload)
            self.assertEqual(skipped, "skipped")
            opened.assert_not_called()
            employee.notification_email = "ada.inbox@example.com"
            db.commit()
            with patch("app.services.mailer.deliver", return_value="ok") as opened:
                still_skipped = send_for_user(db, payload)
            self.assertEqual(still_skipped, "skipped")
            opened.assert_not_called()
            user.verified_notification_email = "ada.inbox@example.com"
            user.notification_email_verified_at = now_utc()
            db.commit()
            with patch("app.services.mailer.deliver", return_value="ok") as opened:
                sent = send_for_user(db, {**payload, "dedupe_key": "ada-verified"})
            self.assertEqual(sent, "ok")
            self.assertEqual(opened.call_args.args[0], "ada.inbox@example.com")
            admin = User(
                email="admin.mail@example.com",
                hashed_password=hash_password("admin123"),
                role="admin",
                is_active=True,
            )
            db.add(admin)
            db.commit()
            with patch("app.services.mailer.deliver", return_value="ok") as opened:
                skipped_admin = send_for_user(db, {**payload, "user_id": admin.id})
            self.assertEqual(skipped_admin, "skipped")
            opened.assert_not_called()
            with patch("app.services.mailer.deliver", return_value="ok") as opened:
                still_admin = send_for_user(db, {**payload, "user_id": admin.id, "to_account": True, "dedupe_key": "admin-unverified"})
            self.assertEqual(still_admin, "skipped")
            opened.assert_not_called()
            admin.verified_notification_email = "admin.notify@example.com"
            admin.notification_email_verified_at = now_utc()
            db.commit()
            with patch("app.services.mailer.deliver", return_value="ok") as opened:
                sent_admin = send_for_user(db, {**payload, "user_id": admin.id, "dedupe_key": "admin-verified"})
            self.assertEqual(sent_admin, "ok")
            self.assertEqual(opened.call_args.args[0], "admin.notify@example.com")
        finally:
            db.close()

    def test_brevo_rejection_does_not_raise(self):
        settings.brevo_api_key = "test-key"
        settings.brevo_sender_email = "contact@vectorise.dev"
        error = HTTPError("https://api.brevo.com/v3/smtp/email", 400, "bad", hdrs=None, fp=None)
        with patch("app.services.mailer.urlopen", side_effect=error):
            result = deliver("ada@example.com", "Ada", compose("Ada", "Hello", "Body", None))
        self.assertEqual(result, "failed")
