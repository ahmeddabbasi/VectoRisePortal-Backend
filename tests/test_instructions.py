import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-instruction-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.task import Task
from app.models.task_document import TaskDocument
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.services.auth import create_access_token, hash_password


def _headers(person: dict) -> dict[str, str]:
    token = create_access_token(person["email"], person["role"], person["employee_id"], person["token_version"])
    return {"Authorization": f"Bearer {token}"}


def _pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"


def _docx() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", "<Types></Types>")
        package.writestr("word/document.xml", "<w:document/>")
    return buffer.getvalue()


class InstructionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.admin = _user(db, "Admin", "EMP9101", "admin@instructions.test", "admin")
            cls.lead = _user(db, "Lead", "EMP9102", "lead@instructions.test", "employee")
            cls.worker = _user(db, "Worker", "EMP9103", "worker@instructions.test", "employee")
            cls.other = _user(db, "Other", "EMP9104", "other@instructions.test", "employee")
            db.add(TeamLeadAssignment(team_lead_id=cls.lead.employee_id, employee_id=cls.worker.employee_id, created_by=cls.admin.id))
            db.commit()
            cls.people = {
                name: {"email": user.email, "role": user.role, "employee_id": user.employee_id, "token_version": user.token_version, "id": user.id}
                for name, user in {"admin": cls.admin, "lead": cls.lead, "worker": cls.worker, "other": cls.other}.items()
            }
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_valid_pdf_and_downloads(self):
        created = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions",
            headers=_headers(self.people["lead"]),
            data={"title": "Read the brief"},
            files={"files": ("brief.pdf", _pdf(), "application/pdf")},
        )
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["id"]
        db = SessionLocal()
        try:
            document = db.query(TaskDocument).filter(TaskDocument.task_id == task_id).one()
            self.assertEqual(document.kind, "instruction")
            self.assertIsNone(document.expires_at)
            self.assertTrue(document.stored_name.startswith(f"{task_id}_"))
            note = db.query(Notification).filter(Notification.message.contains("Read the brief")).one()
            self.assertIn("1 instruction file", note.message)
            stored = document.stored_name
        finally:
            db.close()
        for name, expected in {"lead": 200, "worker": 200, "admin": 200, "other": 403}.items():
            response = self.client.get(f"/api/media/tasks/{stored}", headers=_headers(self.people[name]))
            self.assertEqual(response.status_code, expected, name)
            if expected == 200:
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertIn("attachment", response.headers["content-disposition"])

    def test_rejects_spoof_path_and_size(self):
        url = f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions"
        headers = _headers(self.people["lead"])
        spoof = self.client.post(url, headers=headers, data={"title": "Spoof"}, files={"files": ("notes.pdf", b"hello", "application/pdf")})
        self.assertEqual(spoof.status_code, 400)
        path = self.client.post(url, headers=headers, data={"title": "Path"}, files={"files": ("../../secret.pdf", _pdf(), "application/pdf")})
        self.assertEqual(path.status_code, 400)
        huge = b"%PDF-" + b"a" * (10 * 1024 * 1024 + 1)
        over = self.client.post(url, headers=headers, data={"title": "Huge"}, files={"files": ("huge.pdf", huge, "application/pdf")})
        self.assertEqual(over.status_code, 400)
        db = SessionLocal()
        try:
            self.assertEqual(db.query(Task).filter(Task.title.in_(["Spoof", "Path", "Huge"])).count(), 0)
        finally:
            db.close()

    def test_rollback_when_one_file_is_invalid(self):
        response = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions",
            headers=_headers(self.people["lead"]),
            data={"title": "Mixed files"},
            files=[
                ("files", ("good.pdf", _pdf(), "application/pdf")),
                ("files", ("bad.pdf", b"not-a-pdf", "application/pdf")),
            ],
        )
        self.assertEqual(response.status_code, 400)
        db = SessionLocal()
        try:
            self.assertIsNone(db.query(Task).filter(Task.title == "Mixed files").first())
            self.assertEqual(db.query(TaskDocument).filter(TaskDocument.original_name.in_(["good.pdf", "bad.pdf"])).count(), 0)
        finally:
            db.close()

    def test_docx_and_cross_task_delete(self):
        created = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions",
            headers=_headers(self.people["lead"]),
            data={"title": "Docx brief"},
            files={"files": ("brief.docx", _docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        self.assertEqual(created.status_code, 200, created.text)
        other = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks",
            headers=_headers(self.people["lead"]),
            json={"title": "Plain", "assigned_employee_id": self.people["worker"]["employee_id"], "priority": "medium"},
        )
        self.assertEqual(other.status_code, 200, other.text)
        db = SessionLocal()
        try:
            document = db.query(TaskDocument).filter(TaskDocument.original_name == "brief.docx").one()
            document_id = document.id
            task_id = document.task_id
        finally:
            db.close()
        stolen = self.client.delete(
            f"/api/team/tasks/{other.json()['id']}/instructions/{document_id}",
            headers=_headers(self.people["lead"]),
        )
        self.assertEqual(stolen.status_code, 404)
        removed = self.client.delete(
            f"/api/team/tasks/{task_id}/instructions/{document_id}",
            headers=_headers(self.people["worker"]),
        )
        self.assertEqual(removed.status_code, 403)


def _user(db, name: str, code: str, email: str, role: str) -> User:
    employee = None
    if role != "admin":
        employee = Employee(name=name, employee_code=code, email=email, role=role, status="active")
        db.add(employee)
        db.flush()
    user = User(
        email=email,
        hashed_password=hash_password("pass1234"),
        role=role,
        employee_id=employee.id if employee else None,
        token_version=0,
    )
    db.add(user)
    db.flush()
    return user


if __name__ == "__main__":
    unittest.main()
