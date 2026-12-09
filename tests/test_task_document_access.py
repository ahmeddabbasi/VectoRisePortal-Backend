import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-document-access-tests.db"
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
from app.models.task import Task
from app.models.task_document import TaskDocument
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.services.auth import create_access_token, hash_password


def _pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"


def _docx() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", "<Types></Types>")
        package.writestr("word/document.xml", "<w:document/>")
    return buffer.getvalue()


class DocumentAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.admin = _user(db, "Doc Admin", "doc.admin@example.com", "admin")
            cls.lead = _user(db, "Doc Lead", "doc.lead@example.com", "employee")
            cls.worker = _user(db, "Doc Worker", "doc.worker@example.com", "employee")
            cls.other = _user(db, "Doc Other", "doc.other@example.com", "employee")
            db.add(TeamLeadAssignment(team_lead_id=cls.lead.employee_id, employee_id=cls.worker.employee_id))
            task = Task(title="Submission task", assigned_employee_id=cls.worker.employee_id, assigned_by_id=cls.lead.id, status="not_started")
            other_task = Task(title="Other task", assigned_employee_id=cls.other.employee_id, assigned_by_id=cls.admin.id, status="not_started")
            db.add_all([task, other_task])
            db.commit()
            cls.task_id = task.id
            cls.other_task_id = other_task.id
            cls.people = {
                name: {"email": person.email, "role": person.role, "employee_id": person.employee_id, "token_version": person.token_version}
                for name, person in {"admin": cls.admin, "lead": cls.lead, "worker": cls.worker, "other": cls.other}.items()
            }
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_valid_upload_and_role_download(self):
        uploaded = self.client.post(
            f"/api/employee/tasks/{self.task_id}/documents",
            headers=_headers(self.people["worker"]),
            files={"file": ("notes.pdf", _pdf(), "application/pdf")},
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        stored = uploaded.json()["download_path"].rsplit("/", 1)[-1]
        for name, expected in {"worker": 200, "lead": 200, "admin": 200, "other": 403}.items():
            response = self.client.get(f"/api/media/tasks/{stored}", headers=_headers(self.people[name]))
            self.assertEqual(response.status_code, expected, name)
            if expected == 200:
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertIn("attachment", response.headers["content-disposition"].lower())
                self.assertEqual(response.headers["cache-control"], "private, no-store")
                self.assertEqual(response.headers["content-type"].split(";")[0], "application/pdf")
        stolen = self.client.get(f"/api/media/tasks/{stored}", headers=_headers(self.people["other"]))
        self.assertEqual(stolen.status_code, 403)

    def test_rejects_wrong_type_spoof_path_and_oversize(self):
        headers = _headers(self.people["worker"])
        url = f"/api/employee/tasks/{self.task_id}/documents"
        wrong = self.client.post(url, headers=headers, files={"file": ("notes.txt", b"hello", "text/plain")})
        self.assertEqual(wrong.status_code, 400)
        spoof = self.client.post(url, headers=headers, files={"file": ("notes.pdf", b"not a pdf", "application/pdf")})
        self.assertEqual(spoof.status_code, 400)
        path = self.client.post(url, headers=headers, files={"file": ("../../secret.pdf", _pdf(), "application/pdf")})
        self.assertEqual(path.status_code, 400)
        double = self.client.post(url, headers=headers, files={"file": ("notes.pdf.exe", _pdf(), "application/pdf")})
        self.assertEqual(double.status_code, 400)
        huge = self.client.post(url, headers=headers, files={"file": ("huge.pdf", b"%PDF-" + b"a" * (10 * 1024 * 1024 + 1), "application/pdf")})
        self.assertEqual(huge.status_code, 400)
        forbidden = self.client.post(url, headers=_headers(self.people["other"]), files={"file": ("notes.docx", _docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        self.assertEqual(forbidden.status_code, 403)
        cross = self.client.post(
            f"/api/employee/tasks/{self.other_task_id}/documents",
            headers=headers,
            files={"file": ("mine.pdf", _pdf(), "application/pdf")},
        )
        self.assertEqual(cross.status_code, 403)


def _user(db, name, email, role):
    employee = None
    if role != "admin":
        employee = Employee(name=name, email=email, role="employee", status="active")
        db.add(employee)
        db.flush()
    user = User(email=email, hashed_password=hash_password("secret123"), role=role, employee_id=employee.id if employee else None, is_active=True)
    db.add(user)
    db.flush()
    return user


def _headers(person):
    token = create_access_token(person["email"], person["role"], person["employee_id"], person["token_version"])
    return {"Authorization": f"Bearer {token}"}


if __name__ == "__main__":
    unittest.main()
