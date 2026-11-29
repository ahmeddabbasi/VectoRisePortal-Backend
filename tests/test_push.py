import os
import tempfile
import unittest
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-push-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"
os.environ["VAPID_PUBLIC_KEY"] = "test-public-key"
os.environ["VAPID_PRIVATE_KEY"] = "test-private-key"
os.environ["VAPID_SUBJECT"] = "mailto:admin@vectoriseinc.dev"

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.push_subscription import PushSubscription
from app.models.user import User
from app.services.auth import create_access_token, hash_password
from app.services.notifications import NotificationService
from app.services import push as push_service


def _headers(person: dict) -> dict[str, str]:
    token = create_access_token(person["email"], person["role"], person["employee_id"], person["token_version"])
    return {"Authorization": f"Bearer {token}"}


ENDPOINT = "https://fcm.googleapis.com/fcm/send/device-1"
BODY = {"endpoint": ENDPOINT, "keys": {"p256dh": "p256", "auth": "authkey"}}


class PushTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.ada = _user(db, "Ada", "EMP9201", "ada@push.test")
            cls.ben = _user(db, "Ben", "EMP9202", "ben@push.test")
            db.commit()
            cls.ada_auth = {"email": cls.ada.email, "role": cls.ada.role, "employee_id": cls.ada.employee_id, "token_version": cls.ada.token_version, "id": cls.ada.id}
            cls.ben_auth = {"email": cls.ben.email, "role": cls.ben.role, "employee_id": cls.ben.employee_id, "token_version": cls.ben.token_version, "id": cls.ben.id}
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_subscribe_unsubscribe_and_reassign(self):
        saved = self.client.post("/api/push/subscribe", headers=_headers(self.ada_auth), json=BODY)
        self.assertEqual(saved.status_code, 200, saved.text)
        key = self.client.get("/api/push/public-key", headers=_headers(self.ada_auth))
        self.assertEqual(key.status_code, 200)
        self.assertEqual(key.json()["public_key"], "test-public-key")
        moved = self.client.post("/api/push/subscribe", headers=_headers(self.ben_auth), json=BODY)
        self.assertEqual(moved.status_code, 200, moved.text)
        db = SessionLocal()
        try:
            row = db.query(PushSubscription).filter(PushSubscription.endpoint == ENDPOINT).one()
            self.assertEqual(row.user_id, self.ben_auth["id"])
            self.assertTrue(row.active)
        finally:
            db.close()
        gone = self.client.post("/api/push/unsubscribe", headers=_headers(self.ben_auth), json={"endpoint": ENDPOINT})
        self.assertEqual(gone.status_code, 200)
        db = SessionLocal()
        try:
            row = db.query(PushSubscription).filter(PushSubscription.endpoint == ENDPOINT).one()
            self.assertFalse(row.active)
        finally:
            db.close()

    def test_rejects_private_and_unknown_endpoints(self):
        headers = _headers(self.ada_auth)
        for endpoint in (
            "http://fcm.googleapis.com/fcm/send/x",
            "https://127.0.0.1/push",
            "https://10.0.0.5/push",
            "https://169.254.169.254/latest",
            "https://evil.example/push",
        ):
            response = self.client.post("/api/push/subscribe", headers=headers, json={"endpoint": endpoint, "keys": BODY["keys"]})
            self.assertEqual(response.status_code, 400, endpoint)

    def test_push_follows_a_notification_and_a_failure_does_not_block_it(self):
        self.client.post("/api/push/subscribe", headers=_headers(self.ada_auth), json={**BODY, "endpoint": "https://updates.push.services.mozilla.com/wpush/v2/ada"})
        sent = []

        def ok(subscription, payload):
            sent.append(payload)
            return "ok"

        original = push_service.deliver
        push_service.deliver = ok
        try:
            db = SessionLocal()
            try:
                NotificationService(db).create(self.ada_auth["id"], "Task update", "A task is ready for you", "task", "/employee/tasks")
                db.commit()
            finally:
                db.close()
        finally:
            push_service.deliver = original
        self.assertEqual(len(sent), 1)
        self.assertIn("Task update", sent[0])
        self.assertIn("/employee/tasks", sent[0])

        def boom(subscription, payload):
            raise RuntimeError("push down")

        push_service.deliver = boom
        try:
            db = SessionLocal()
            try:
                NotificationService(db).create(self.ada_auth["id"], "Still saved", "This notification is saved", "task", "/employee/tasks")
                db.commit()
                saved = db.query(Notification).filter(Notification.title == "Still saved").one()
                self.assertEqual(saved.user_id, self.ada_auth["id"])
            finally:
                db.close()
        finally:
            push_service.deliver = original

    def test_stale_subscription_is_removed(self):
        endpoint = "https://wns2-example.notify.windows.com/push/ada"
        self.client.post("/api/push/subscribe", headers=_headers(self.ada_auth), json={**BODY, "endpoint": endpoint})

        def gone(subscription, payload):
            return "gone"

        original = push_service.deliver
        push_service.deliver = gone
        try:
            db = SessionLocal()
            try:
                NotificationService(db).create(self.ada_auth["id"], "Cleanup", "Remove the old device", "task", "/employee/tasks")
                db.commit()
            finally:
                db.close()
        finally:
            push_service.deliver = original
        db = SessionLocal()
        try:
            self.assertIsNone(db.query(PushSubscription).filter(PushSubscription.endpoint == endpoint).first())
        finally:
            db.close()


    def test_device_label_is_listed_and_a_test_stays_on_that_device(self):
        endpoint = "https://web.push.apple.com/device-ada"
        saved = self.client.post(
            "/api/push/subscribe",
            headers=_headers(self.ada_auth),
            json={**BODY, "endpoint": endpoint, "device_label": "iPhone", "platform": "ios"},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.addCleanup(lambda: self.client.post("/api/push/unsubscribe", headers=_headers(self.ada_auth), json={"endpoint": endpoint}))
        listed = self.client.get("/api/push/subscriptions", headers=_headers(self.ada_auth))
        self.assertEqual(listed.status_code, 200, listed.text)
        match = next(row for row in listed.json() if row["endpoint"] == endpoint)
        self.assertEqual(match["device_label"], "iPhone")
        self.assertEqual(match["platform"], "ios")
        self.assertTrue(match["last_used_at"])
        hidden = self.client.get("/api/push/subscriptions", headers=_headers(self.ben_auth))
        self.assertFalse(any(row["endpoint"] == endpoint for row in hidden.json()))
        policy = self.client.get("/api/push/install-policy")
        self.assertEqual(policy.status_code, 200)
        self.assertFalse(policy.json()["require_home_screen"])

        sent = []
        original = push_service.deliver
        push_service.deliver = lambda subscription, payload: sent.append(subscription.endpoint) or "ok"
        try:
            tested = self.client.post("/api/push/test", headers=_headers(self.ada_auth), json={"endpoint": endpoint})
        finally:
            push_service.deliver = original
        self.assertEqual(tested.status_code, 200, tested.text)
        self.assertEqual(sent, [endpoint])
        missing = self.client.post("/api/push/test", headers=_headers(self.ben_auth), json={"endpoint": endpoint})
        self.assertEqual(missing.status_code, 404)


def _user(db, name: str, code: str, email: str) -> User:
    employee = Employee(name=name, employee_code=code, email=email, role="employee", status="active")
    db.add(employee)
    db.flush()
    user = User(email=email, hashed_password=hash_password("pass1234"), role="employee", employee_id=employee.id, token_version=0)
    db.add(user)
    db.flush()
    return user


if __name__ == "__main__":
    unittest.main()
