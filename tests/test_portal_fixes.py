import io
import os
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-portal-fixes.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient

from app.core.time import today_pkt, week_start_pkt
from app.database import SessionLocal
from app.main import app
from app.models.employee import Employee
from app.models.performance_score import PerformanceScore
from app.models.task import Task
from app.models.task_document import TaskDocument
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.services.auth import create_access_token, hash_password
from app.services.weekly_report import render_pdf


def _headers(person: dict) -> dict[str, str]:
    token = create_access_token(person["email"], person["role"], person["employee_id"], person["token_version"])
    return {"Authorization": f"Bearer {token}"}


def _pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"


class PortalFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.admin = _user(db, "Ada Admin", "EMP9201", "admin@fixes.test", "admin", with_employee=True)
            cls.worker = _user(db, "Bea Worker", "EMP9202", "worker@fixes.test", "employee")
            cls.lead = _user(db, "Cara Lead", "EMP9203", "lead@fixes.test", "employee")
            cls.other = _user(db, "Dan Other", "EMP9204", "other@fixes.test", "employee")
            db.add(TeamLeadAssignment(team_lead_id=cls.lead.employee_id, employee_id=cls.worker.employee_id, created_by=cls.admin.id))
            db.commit()
            cls.people = {
                name: {"email": user.email, "role": user.role, "employee_id": user.employee_id, "token_version": user.token_version, "id": user.id}
                for name, user in {"admin": cls.admin, "worker": cls.worker, "lead": cls.lead, "other": cls.other}.items()
            }
        finally:
            db.close()
        cls.week = week_start_pkt(today_pkt() - timedelta(days=7)).isoformat()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_weekly_pdf_is_available_outside_the_old_window(self):
        response = self.client.get(
            f"/api/reports/weekly?employee_id={self.people['worker']['employee_id']}&week={self.week}",
            headers=_headers(self.people["admin"]),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertIn("attachment", response.headers["content-disposition"])
        self.assertIn(self.week, response.headers["content-disposition"])
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertTrue(response.content.startswith(b"%PDF"))
        text = _pdf_text(response.content)
        self.assertIn("No tasks in this week", text)
        self.assertIn("No projects", text)
        self.assertIn("No attendance in this week", text)

    def test_weekly_permissions_and_zip(self):
        worker = self.people["worker"]["employee_id"]
        denied = self.client.get(f"/api/reports/weekly?employee_id={worker}&week={self.week}", headers=_headers(self.people["other"]))
        self.assertEqual(denied.status_code, 403)
        own = self.client.get(
            f"/api/reports/weekly?employee_id={self.people['other']['employee_id']}&week={self.week}",
            headers=_headers(self.people["other"]),
        )
        self.assertEqual(own.status_code, 200)
        lead = self.client.get(f"/api/reports/weekly?employee_id={worker}&week={self.week}", headers=_headers(self.people["lead"]))
        self.assertEqual(lead.status_code, 200, lead.text)
        outsider = self.client.get(
            f"/api/reports/weekly?employee_id={self.people['other']['employee_id']}&week={self.week}",
            headers=_headers(self.people["lead"]),
        )
        self.assertEqual(outsider.status_code, 403)
        future = week_start_pkt(today_pkt() + timedelta(days=14)).isoformat()
        blocked = self.client.get(f"/api/reports/weekly?employee_id={worker}&week={future}", headers=_headers(self.people["admin"]))
        self.assertEqual(blocked.status_code, 400)
        bundle = self.client.get(f"/api/reports/weekly.zip?week={self.week}", headers=_headers(self.people["admin"]))
        self.assertEqual(bundle.status_code, 200, bundle.text)
        self.assertEqual(bundle.headers["content-type"], "application/zip")
        self.assertEqual(bundle.headers["x-report-failures"], "0")
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            names = archive.namelist()
        self.assertTrue(any(name.endswith(".pdf") for name in names))
        team_zip = self.client.get(f"/api/reports/weekly.zip?week={self.week}", headers=_headers(self.people["worker"]))
        self.assertEqual(team_zip.status_code, 403)

    def test_scores_are_stable_for_the_same_period(self):
        start = self.week
        end = week_start_pkt(today_pkt() - timedelta(days=7)) + timedelta(days=6)
        body = {"period_start": start, "period_end": end.isoformat(), "employee_ids": [self.people["worker"]["employee_id"]]}
        first = self.client.post("/api/admin/performance/calculate", headers=_headers(self.people["admin"]), json=body)
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post("/api/admin/performance/calculate", headers=_headers(self.people["admin"]), json=body)
        self.assertEqual(second.status_code, 200, second.text)
        worker_id = self.people["worker"]["employee_id"]

        def pick(payload):
            return next(row for row in payload["scores"] if row["employee_id"] == worker_id)

        self.assertEqual(pick(first.json())["final_score"], pick(second.json())["final_score"])
        self.assertEqual(pick(first.json())["id"], pick(second.json())["id"])
        self.assertEqual(len(db_rows(worker_id)), 1)
        listed = self.client.get(f"/api/admin/performance/scores?period_start={start}&period_end={end.isoformat()}", headers=_headers(self.people["admin"]))
        self.assertEqual(listed.status_code, 200, listed.text)
        again = self.client.get(f"/api/admin/performance/scores?period_start={start}&period_end={end.isoformat()}", headers=_headers(self.people["admin"]))
        self.assertEqual(
            next(row for row in listed.json() if row["employee_id"] == worker_id)["final_score"],
            next(row for row in again.json() if row["employee_id"] == worker_id)["final_score"],
        )
        self.assertEqual(len(db_rows(worker_id)), 1)

    def test_unrecorded_schedule_and_evaluation_keep_full_score(self):
        worker_id = self.people["worker"]["employee_id"]
        start, end = "2024-01-01", "2024-01-07"
        calculated = self.client.post(
            "/api/admin/performance/calculate",
            headers=_headers(self.people["admin"]),
            json={"period_start": start, "period_end": end, "employee_ids": [worker_id]},
        )
        self.assertEqual(calculated.status_code, 200, calculated.text)
        row = next(item for item in calculated.json()["scores"] if item["employee_id"] == worker_id)
        scores = {item["key"]: item["score"] for item in row["components"]}
        self.assertEqual(scores["schedule"], 100)
        self.assertEqual(scores["evaluation"], 100)
        reviewed = self.client.post(
            "/api/admin/evaluations",
            headers=_headers(self.people["admin"]),
            json={"employee_id": worker_id, "period_start": start, "period_end": end, "score": 40, "comments": "Recorded review"},
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        again = self.client.post(
            "/api/admin/performance/calculate",
            headers=_headers(self.people["admin"]),
            json={"period_start": start, "period_end": end, "employee_ids": [worker_id]},
        )
        self.assertEqual(again.status_code, 200, again.text)
        updated = next(item for item in again.json()["scores"] if item["employee_id"] == worker_id)
        updated_scores = {item["key"]: item["score"] for item in updated["components"]}
        self.assertEqual(updated_scores["schedule"], 100)
        self.assertEqual(updated_scores["evaluation"], 40)
        from datetime import date

        db = SessionLocal()
        try:
            db.add(PerformanceScore(
                employee_id=worker_id,
                period_start=date.fromisoformat("2024-03-04"),
                period_end=date.fromisoformat("2024-03-10"),
                period_type="weekly",
                total_score=40,
                penalties_applied=0,
                attendance_score=40,
                task_completion_score=0,
                deadline_score=0,
                schedule_score=0,
                evaluation_score=0,
                breakdown=(
                    '{"scores": {"attendance": {"detail": {"total_days": 1}, "score": 40}, '
                    '"deadline": {"detail": {}, "score": 0}, "evaluation": {"detail": {"count": 0}, "score": 0}, '
                    '"schedule": {"detail": {"expected_weeks": 1, "submitted_weeks": 0}, "score": 0}, '
                    '"task_completion": {"detail": {"assigned": 0}, "score": 0}}, '
                    '"weights": {"attendance": 25, "deadline": 20, "evaluation": 10, "schedule": 15, "task_completion": 30}}'
                ),
            ))
            db.commit()
        finally:
            db.close()
        stored = self.client.get(
            f"/api/admin/performance/scores?employee_id={worker_id}&period_start=2024-03-04&period_end=2024-03-10",
            headers=_headers(self.people["admin"]),
        )
        self.assertEqual(stored.status_code, 200, stored.text)
        kept = next(item for item in stored.json() if item["employee_id"] == worker_id)
        kept_scores = {item["key"]: item["score"] for item in kept["components"]}
        self.assertEqual(kept_scores["schedule"], 100)
        self.assertEqual(kept_scores["evaluation"], 100)
        self.assertEqual(kept_scores["attendance"], 40)
        self.assertEqual(kept["auto_score"], 65)
        self.assertEqual(kept["final_score"], 65)

    def test_acknowledgement_persists_for_the_policy_version(self):
        before = self.client.get("/api/auth/me", headers=_headers(self.people["worker"]))
        self.assertEqual(before.status_code, 200, before.text)
        self.assertFalse(before.json()["presence_acknowledged"])
        saved = self.client.post("/api/employee/presence/acknowledge", headers=_headers(self.people["worker"]))
        self.assertEqual(saved.status_code, 200, saved.text)
        after = self.client.get("/api/auth/me", headers=_headers(self.people["worker"]))
        self.assertTrue(after.json()["presence_acknowledged"])

    def test_team_lead_instruction_upload_and_stranger_forbidden(self):
        created = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions",
            headers=_headers(self.people["lead"]),
            data={"title": "Brief the work", "priority": "high", "description": "Read this"},
            files={"files": ("brief.pdf", _pdf(), "application/pdf")},
        )
        self.assertEqual(created.status_code, 200, created.text)
        denied = self.client.post(
            f"/api/team/reports/{self.people['worker']['employee_id']}/tasks/with-instructions",
            headers=_headers(self.people["other"]),
            data={"title": "Not allowed"},
            files={"files": ("brief.pdf", _pdf(), "application/pdf")},
        )
        self.assertEqual(denied.status_code, 403)
        db = SessionLocal()
        try:
            self.assertIsNone(db.query(Task).filter(Task.title == "Not allowed").first())
            document = db.query(TaskDocument).filter(TaskDocument.original_name == "brief.pdf").one()
            self.assertTrue(document.stored_name.startswith(f"{created.json()['id']}_"))
        finally:
            db.close()

    def test_pdf_figures_match_week_stats_and_stored_score(self):
        from datetime import date

        week = date.fromisoformat(self.week)
        end = week + timedelta(days=6)
        db = SessionLocal()
        try:
            db.add(PerformanceScore(
                employee_id=self.people["worker"]["employee_id"],
                period_start=week,
                period_end=end,
                period_type="weekly",
                total_score=73.5,
                penalties_applied=3.5,
                attendance_score=80,
                task_completion_score=70,
                deadline_score=70,
                schedule_score=60,
                evaluation_score=50,
                breakdown=(
                    '{"scores": {"attendance": {"detail": {}, "score": 80}, "deadline": {"detail": {}, "score": 70}, '
                    '"evaluation": {"detail": {}, "score": 50}, "schedule": {"detail": {}, "score": 60}, '
                    '"task_completion": {"detail": {"assigned": 0, "completed": 0}, "score": 70}}, '
                    '"weights": {"attendance": 25, "deadline": 20, "evaluation": 10, "schedule": 15, "task_completion": 30}}'
                ),
            ))
            db.commit()
        finally:
            db.close()
        stats = self.client.get(
            f"/api/attendance/week-stats?employee_id={self.people['worker']['employee_id']}&week={self.week}",
            headers=_headers(self.people["admin"]),
        )
        self.assertEqual(stats.status_code, 200, stats.text)
        listed = self.client.get(
            f"/api/admin/performance/scores?employee_id={self.people['worker']['employee_id']}&period_start={self.week}&period_end={end.isoformat()}",
            headers=_headers(self.people["admin"]),
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        row = listed.json()[0]
        pdf = self.client.get(
            f"/api/reports/weekly?employee_id={self.people['worker']['employee_id']}&week={self.week}",
            headers=_headers(self.people["admin"]),
        )
        self.assertEqual(pdf.status_code, 200, pdf.text)
        text = _pdf_text(pdf.content)
        self.assertEqual(row["final_score"], 70)
        self.assertEqual(row["auto_score"], 73.5)
        self.assertEqual(row["deductions"], 3.5)
        self.assertIn("70", text)
        self.assertIn("73.5", text)
        self.assertIn("3.5", text)
        self.assertIn(stats.json()["employee_name"], text)
        self.assertIsNone(stats.json()["summary"]["punctuality"])
        self.assertIn("No punctuality data", text)
        self.assertEqual(stats.json()["tasks"]["assigned"], 0)
        self.assertIn("No tasks in this week", text)
        self.assertIn(self.week, pdf.headers["content-disposition"])

    def test_zip_continues_after_one_failure(self):
        from unittest.mock import patch

        from app.services.weekly_report import WeeklyReportService

        real = WeeklyReportService.pdf_for
        worker_id = self.people["worker"]["employee_id"]

        def flaky(service, user, employee_id, week):
            if employee_id == worker_id:
                raise RuntimeError("boom")
            return real(service, user, employee_id, week)

        with patch.object(WeeklyReportService, "pdf_for", flaky):
            bundle = self.client.get(f"/api/reports/weekly.zip?week={self.week}", headers=_headers(self.people["admin"]))
        self.assertEqual(bundle.status_code, 200, bundle.text)
        self.assertGreater(int(bundle.headers["x-report-failures"]), 0)
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            self.assertIn("failures.txt", archive.namelist())
            self.assertTrue(any(name.endswith(".pdf") for name in archive.namelist()))
            self.assertIn("could not be built", archive.read("failures.txt").decode())

    def test_empty_pack_still_renders(self):
        content = render_pdf({
            "employee_name": "Empty",
            "job_title": "Employee",
            "team": "—",
            "week_start": self.week,
            "week_end": self.week,
            "days": [{"date": self.week, "shift": "—", "check_in": "—", "check_out": "—", "worked_minutes": 0, "break_minutes": 0, "idle_minutes": 0, "status": "no_schedule", "minutes_late": 0, "minutes_short": 0}],
            "summary": {"present": 0, "late": 0, "absent": 0, "on_leave": 0, "early": 0, "worked_minutes": 0, "idle_minutes": 0, "break_minutes": 0, "punctuality": None},
            "tasks": {"assigned": 0, "completed": 0, "on_time": 0, "overdue": 0, "reviews": []},
            "projects": [],
        })
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertIn("No tasks in this week", _pdf_text(content))


    def test_admin_recorded_checkout_unblocks_check_in(self):
        from datetime import datetime, timezone

        day = today_pkt() - timedelta(days=1)
        db = SessionLocal()
        try:
            record = __import__("app.models.attendance_record", fromlist=["AttendanceRecord"]).AttendanceRecord(
                employee_id=self.people["worker"]["employee_id"],
                work_date=day,
                check_in_at=datetime(day.year, day.month, day.day, 4, 5, tzinfo=timezone.utc),
                status="incomplete",
                scheduled_start_time="09:00",
                scheduled_end_time="17:00",
            )
            db.add(record)
            db.commit()
            record_id = record.id
        finally:
            db.close()
        blocked = self.client.post("/api/employee/attendance/check-in", headers=_headers(self.people["worker"]))
        self.assertEqual(blocked.status_code, 403)
        self.assertIn(day.isoformat(), blocked.json()["detail"]["message"])
        saved = self.client.put(
            f"/api/hrm/attendance/{record_id}/correct",
            headers=_headers(self.people["admin"]),
            json={
                "check_out_at": f"{day.isoformat()}T17:00:00+05:00",
                "status": "on_time",
                "reason": "Recorded the missing check-out",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["check_out_at"])
        self.assertNotEqual(saved.json()["status"], "incomplete")
        again = self.client.post("/api/employee/attendance/check-in", headers=_headers(self.people["worker"]))
        detail = again.json().get("detail") if again.headers.get("content-type", "").startswith("application/json") else {}
        message = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        self.assertNotIn(day.isoformat(), message)

    def test_employee_can_attach_a_document_when_creating_a_task(self):
        created = self.client.post(
            "/api/employee/tasks/with-documents",
            headers=_headers(self.people["worker"]),
            data={"title": "Notes with a file", "priority": "medium"},
            files=[("files", ("notes.pdf", _pdf(), "application/pdf"))],
        )
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["id"]
        listed = self.client.get(f"/api/employee/tasks/{task_id}/documents", headers=_headers(self.people["worker"]))
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()), 1)
        self.assertEqual(listed.json()[0]["kind"], "submission")
        self.assertEqual(listed.json()[0]["original_name"], "notes.pdf")

    def test_profile_photo_is_stored_and_printed(self):
        from PIL import Image
        from PIL.ExifTags import Base

        from app.services.profile_photo import normalize_portrait

        sideways = Image.new("RGB", (80, 20), (20, 90, 180))
        exif = sideways.getexif()
        exif[Base.Orientation] = 6
        raw = io.BytesIO()
        sideways.save(raw, format="JPEG", exif=exif)
        upright = Image.open(io.BytesIO(normalize_portrait(raw.getvalue())))
        self.assertGreater(upright.height, upright.width)
        uploaded = self.client.post(
            "/api/employee/profile/photo",
            headers=_headers(self.people["worker"]),
            files={"file": ("face.jpg", raw.getvalue(), "image/jpeg")},
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        url = uploaded.json()["profile_photo_url"]
        fetched = self.client.get(url, headers=_headers(self.people["worker"]))
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.headers["content-type"], "image/jpeg")
        self.assertTrue(fetched.content.startswith(b"\xff\xd8"))
        hidden = self.client.get(url, headers=_headers(self.people["other"]))
        self.assertEqual(hidden.status_code, 404)
        pack = {
            "employee_name": "Bea Worker",
            "job_title": "Employee",
            "team": "—",
            "week_start": self.week,
            "week_end": self.week,
            "days": [{"date": self.week, "shift": "—", "check_in": "—", "check_out": "—", "worked_minutes": 0, "break_minutes": 0, "idle_minutes": 0, "status": "no_schedule", "minutes_late": 0, "minutes_short": 0}],
            "summary": {"present": 0, "late": 0, "absent": 0, "on_leave": 0, "early": 0, "worked_minutes": 0, "idle_minutes": 0, "break_minutes": 0, "punctuality": None},
            "tasks": {"assigned": 0, "completed": 0, "on_time": 0, "overdue": 0, "reviews": []},
            "projects": [],
        }
        plain = render_pdf(pack)
        with_photo = render_pdf({**pack, "photo": fetched.content})
        self.assertGreater(len(with_photo), len(plain))
        self.assertIn("Bea Worker", _pdf_text(with_photo))


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def db_rows(employee_id: int) -> list[PerformanceScore]:
    db = SessionLocal()
    try:
        return db.query(PerformanceScore).filter(PerformanceScore.employee_id == employee_id).all()
    finally:
        db.close()


def _user(db, name: str, code: str, email: str, role: str, with_employee: bool = False) -> User:
    employee = None
    if role != "admin" or with_employee:
        employee = Employee(name=name, employee_code=code, email=email, role=role, status="active")
        db.add(employee)
        db.flush()
    user = User(email=email, hashed_password=hash_password("pass1234"), role=role, employee_id=employee.id if employee else None, token_version=0, is_active=True)
    db.add(user)
    db.flush()
    return user


if __name__ == "__main__":
    unittest.main()
