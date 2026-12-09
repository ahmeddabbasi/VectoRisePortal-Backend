import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.services.attendance_evaluation import build_views, csv_cell

_db = Path(tempfile.gettempdir()) / "vectorise-attendance-eval-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.services.auth import create_access_token, hash_password


def row(employee_id, name, work_date, bucket, worked=60, scheduled=480):
    return {
        "id": employee_id * 100 + int(work_date[-2:]),
        "employee_id": employee_id,
        "employee_name": name,
        "work_date": work_date,
        "bucket": bucket,
        "worked_minutes": worked,
        "scheduled_minutes": scheduled,
        "shift": "09:00–17:00",
        "check_in_at": None,
        "check_out_at": None,
        "status": bucket,
        "minutes_late": 10 if bucket == "late" else 0,
        "minutes_short": 0,
    }


class EvaluationMathTests(unittest.TestCase):
    def test_employee_and_day_totals_match(self):
        views = build_views([
            row(1, "Ada", "2026-12-01", "present"),
            row(1, "Ada", "2026-12-02", "late"),
            row(2, "Ben", "2026-12-01", "absent"),
            row(2, "Ben", "2026-12-02", "present"),
        ])
        for bucket in views["totals"]:
            from_people = sum(person["counts"][bucket] for person in views["employees"])
            from_days = sum(day["counts"][bucket] for day in views["days"])
            self.assertEqual(from_people, views["totals"][bucket])
            self.assertEqual(from_days, views["totals"][bucket])
        ada = next(person for person in views["employees"] if person["employee_name"] == "Ada")
        self.assertEqual(ada["punctuality"], 50.0)

    def test_csv_escapes_formulas(self):
        self.assertTrue(csv_cell("=cmd()").startswith("'"))
        self.assertEqual(csv_cell('a,b'), '"a,b"')


class EvaluationScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.lead = _person(db, "Eval Lead", "eval.lead@example.com")
            cls.report = _person(db, "Eval Report", "eval.report@example.com")
            cls.other = _person(db, "Eval Other", "eval.other@example.com")
            db.add(TeamLeadAssignment(team_lead_id=cls.lead.employee_id, employee_id=cls.report.employee_id))
            day = date(2026, 12, 1)
            next_day = day + timedelta(days=1)
            for employee_id, work_date in (
                (cls.lead.employee_id, day),
                (cls.report.employee_id, day),
                (cls.other.employee_id, next_day),
            ):
                db.add(AttendanceRecord(
                    employee_id=employee_id,
                    work_date=work_date,
                    status="on_time",
                    scheduled_start_time="09:00",
                    scheduled_end_time="17:00",
                    check_in_at=datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc),
                    check_out_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
                    total_minutes=480,
                ))
            db.commit()
            cls.other_id = cls.other.employee_id
            cls.lead_headers = _headers(cls.lead)
            cls.report_headers = _headers(cls.report)
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_pkt_date_boundary_and_team_scope(self):
        own = self.client.get("/api/attendance/evaluation?start=2026-12-01&end=2026-12-01", headers=self.report_headers)
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json()["totals"]["present"], 1)
        outside = self.client.get(
            f"/api/attendance/evaluation?employee_id={self.other_id}&start=2026-12-01&end=2026-12-02",
            headers=self.report_headers,
        )
        self.assertEqual(outside.status_code, 403)
        team = self.client.get("/api/attendance/evaluation?team=true&start=2026-12-01&end=2026-12-02", headers=self.lead_headers)
        self.assertEqual(team.status_code, 200, team.text)
        names = [item["employee_name"] for item in team.json()["employees"]["items"]]
        self.assertEqual(names, ["Eval Report"])
        next_only = self.client.get("/api/attendance/evaluation?team=true&start=2026-12-02&end=2026-12-02", headers=self.lead_headers)
        self.assertEqual(next_only.json()["totals"]["present"], 0)


def _person(db, name, email):
    employee = Employee(name=name, email=email, role="employee", status="active")
    db.add(employee)
    db.flush()
    user = User(email=email, hashed_password=hash_password("secret123"), role="employee", employee_id=employee.id, is_active=True)
    db.add(user)
    db.flush()
    return user


def _headers(user):
    token = create_access_token(user.email, user.role, user.employee_id, user.token_version)
    return {"Authorization": f"Bearer {token}"}


if __name__ == "__main__":
    unittest.main()
