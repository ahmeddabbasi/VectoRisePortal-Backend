import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

_db = Path(tempfile.gettempdir()) / "vectorise-weekly-tests.db"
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
from app.models.weekly_schedule import WeeklySchedule
from app.services.attendance import AttendanceService
from app.services.attendance_jobs import AttendanceJobService
from app.services.auth import create_access_token, hash_password
from app.services.settings_service import SettingsService
from app.core.time import as_utc_iso, format_pkt

PKT = timezone(timedelta(hours=5))


def pkt(day: date, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PKT).astimezone(timezone.utc)


@contextmanager
def frozen(instant: datetime):
    targets = [
        "app.core.time.now_utc",
        "app.services.attendance.now_utc",
        "app.services.weekly_schedule.now_utc",
        "app.services.attendance_jobs.now_utc",
        "app.services.activity_log.utcnow",
    ]
    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(target, return_value=instant))
        yield


def week_days(week_start: date, tuesday: tuple[str, str] | None = None) -> list[dict]:
    days = []
    for offset in range(7):
        current = week_start + timedelta(days=offset)
        if offset >= 5:
            days.append({"work_date": current.isoformat(), "is_working_day": False, "start_time": None, "end_time": None})
            continue
        start, end = ("10:00", "19:00") if offset == 1 and tuesday else ("09:00", "17:00")
        if offset == 1 and tuesday:
            start, end = tuesday
        days.append({"work_date": current.isoformat(), "is_working_day": True, "start_time": start, "end_time": end})
    return days


class WeeklyScheduleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        db = SessionLocal()
        try:
            cls.admin = _user(db, "Week Admin", "EMP8101", "admin@week.test", "admin")
            cls.ada = _user(db, "Ada Worker", "EMP8102", "ada@week.test", "employee")
            cls.ben = _user(db, "Ben Worker", "EMP8103", "ben@week.test", "employee")
            cls.lead = _user(db, "Lea Lead", "EMP8104", "lea@week.test", "employee")
            db.add(TeamLeadAssignment(team_lead_id=cls.lead.employee_id, employee_id=cls.ada.employee_id, created_by=cls.admin.id))
            db.commit()
            cls.ids = {
                "admin": _token_user(cls.admin),
                "ada": _token_user(cls.ada),
                "ben": _token_user(cls.ben),
                "lead": _token_user(cls.lead),
            }
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        db = SessionLocal()
        try:
            SettingsService(db).set("schedule_gate_enabled", "false")
            SettingsService(db).set("early_check_in_minutes", "60")
            db.commit()
        finally:
            db.close()

    def test_deadline_and_lifecycle(self):
        week = date(2026, 11, 30)
        early = pkt(date(2026, 11, 29), 20, 59)
        late = pkt(date(2026, 11, 29), 21, 1)
        with frozen(early):
            submitted = self.client.post(
                "/api/employee/weekly-schedule",
                headers=_headers(self.ids["ada"]),
                json={"week_start": week.isoformat(), "days": week_days(week, ("10:00", "19:00"))},
            )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertFalse(submitted.json()["is_late_submission"])
        schedule_id = submitted.json()["schedule_id"]
        withdrawn = self.client.post(f"/api/employee/weekly-schedule/{schedule_id}/withdraw", headers=_headers(self.ids["ada"]))
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        with frozen(late):
            again = self.client.post(
                "/api/employee/weekly-schedule",
                headers=_headers(self.ids["ada"]),
                json={"week_start": week.isoformat(), "days": week_days(week, ("10:00", "19:00"))},
            )
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["is_late_submission"])
        own = self.client.post(f"/api/hrm/weekly-schedules/{again.json()['schedule_id']}/approve", headers=_headers(self.ids["ada"]))
        self.assertEqual(own.status_code, 403)
        rejected = self.client.post(
            f"/api/hrm/weekly-schedules/{again.json()['schedule_id']}/reject",
            headers=_headers(self.ids["admin"]),
            json={"note": "Use 9 to 5 on Monday"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "rejected")
        with frozen(late):
            resubmit = self.client.post(
                "/api/employee/weekly-schedule",
                headers=_headers(self.ids["ada"]),
                json={"week_start": week.isoformat(), "days": week_days(week, ("10:00", "19:00"))},
            )
        self.assertEqual(resubmit.status_code, 200, resubmit.text)
        approved = self.client.post(
            f"/api/hrm/weekly-schedules/{resubmit.json()['schedule_id']}/approve",
            headers=_headers(self.ids["admin"]),
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "approved")
        denied = self.client.get(f"/api/employee/weekly-schedule/read/{self.ids['ada']['employee_id']}", headers=_headers(self.ids["ben"]))
        self.assertEqual(denied.status_code, 403)
        allowed = self.client.get(f"/api/employee/weekly-schedule/read/{self.ids['ada']['employee_id']}", headers=_headers(self.ids["lead"]))
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertFalse(allowed.json()["next_week"]["editable"])
        listed = self.client.get("/api/hrm/weekly-schedules?status=all&search=Ada", headers=_headers(self.ids["admin"]))
        self.assertEqual(listed.status_code, 200, listed.text)
        body = listed.json()
        statuses = {item["schedule_id"]: item["status"] for item in body["items"]}
        self.assertEqual(statuses.get(again.json()["schedule_id"]), "rejected")
        self.assertEqual(statuses.get(resubmit.json()["schedule_id"]), "approved")
        approved_row = next(item for item in body["items"] if item["schedule_id"] == resubmit.json()["schedule_id"])
        self.assertTrue(approved_row["reviewed_at"])
        self.assertTrue(approved_row["reviewed_by"])

    def test_grace_and_tuesday_hours(self):
        self._approve("ada", date(2026, 11, 30))
        monday = date(2026, 11, 30)
        cases = [
            (pkt(monday, 8, 59), "on_time", None),
            (pkt(monday, 9, 0), "on_time", None),
            (pkt(monday, 9, 14), "on_time", None),
            (pkt(monday, 9, 15), "on_time", None),
            (pkt(monday, 9, 16), "late", 16),
        ]
        for instant, status, late in cases:
            self._clear(self.ids["ada"]["employee_id"], monday)
            with frozen(instant):
                result = self.client.post("/api/employee/attendance/check-in", headers=_headers(self.ids["ada"]))
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["status"], status)
            self.assertEqual(result.json()["record"]["minutes_late"], late)
        tuesday = date(2026, 12, 1)
        self._clear(self.ids["ada"]["employee_id"], tuesday)
        too_early = self._check("ada", pkt(tuesday, 8, 59))
        self.assertEqual(too_early.status_code, 403, too_early.text)
        self.assertEqual(too_early.json()["detail"]["code"], "CHECK_IN_TOO_EARLY")
        opened = self._check("ada", pkt(tuesday, 9, 0))
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["status"], "on_time")
        self._clear(self.ids["ada"]["employee_id"], tuesday)
        almost = self._check("ada", pkt(tuesday, 10, 15))
        self.assertEqual(almost.json()["status"], "on_time")
        self._clear(self.ids["ada"]["employee_id"], tuesday)
        late = self._check("ada", pkt(tuesday, 10, 16))
        self.assertEqual(late.json()["status"], "late")
        self.assertEqual(late.json()["record"]["minutes_late"], 16)
        self.assertIn("10:16 AM", late.json()["headline"])
        with frozen(pkt(tuesday, 18, 44)):
            left = self.client.post("/api/employee/attendance/check-out", headers=_headers(self.ids["ada"]))
        self.assertEqual(left.status_code, 200, left.text)
        self.assertEqual(left.json()["status"], "early")
        self._clear(self.ids["ada"]["employee_id"], tuesday)
        self._check("ada", pkt(tuesday, 10, 0))
        with frozen(pkt(tuesday, 19, 30)):
            done = self.client.post("/api/employee/attendance/check-out", headers=_headers(self.ids["ada"]))
        self.assertEqual(done.json()["record"]["overtime_minutes"], 30)
        self.assertEqual(done.json()["hours_label"], "9h 30m")

    def test_midnight_work_date_and_gate(self):
        self._approve("ben", date(2026, 11, 30))
        db = SessionLocal()
        try:
            SettingsService(db).set("early_check_in_minutes", "600")
            db.commit()
        finally:
            db.close()
        late_night = self._check("ben", pkt(date(2026, 11, 30), 23, 59))
        self.assertEqual(late_night.status_code, 200, late_night.text)
        self.assertEqual(late_night.json()["record"]["work_date"], "2026-11-30")
        midnight = self._check("ben", pkt(date(2026, 12, 1), 0, 0))
        self.assertEqual(midnight.json()["record"]["work_date"], "2026-12-01")
        half = self._check("ben", pkt(date(2026, 12, 1), 0, 30))
        self.assertEqual(half.status_code, 400, half.text)
        db = SessionLocal()
        try:
            SettingsService(db).set("schedule_gate_enabled", "true")
            db.commit()
        finally:
            db.close()
        blocked = self.client.post("/api/employee/attendance/check-in", headers=_headers(self.ids["lead"]))
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "SCHEDULE_NOT_APPROVED")
        db = SessionLocal()
        try:
            preview = AttendanceService(db).preview_work_date_backfill()
        finally:
            db.close()
        self.assertFalse(preview["applied"])

    def test_end_of_day_is_idempotent(self):
        self._approve("ada", date(2026, 11, 30))
        db = SessionLocal()
        try:
            AttendanceService(db).mark_on_leave(self.ids["ben"]["employee_id"], date(2026, 11, 30), self.admin, "Approved leave")
            from app.services.weekly_schedule import WeeklyScheduleService

            WeeklyScheduleService(db).add_holiday(self.admin, date(2026, 12, 2), "Founders day")
            db.commit()
            job = AttendanceJobService(db)
            monday = job.process_end_of_day(date(2026, 11, 30))
            self.assertIn(self.ids["ben"]["employee_id"], monday["skipped"])
            saturday = job.process_end_of_day(date(2026, 12, 5))
            self.assertIn(self.ids["ada"]["employee_id"], saturday["skipped"])
            holiday = job.process_end_of_day(date(2026, 12, 2))
            self.assertIn(self.ids["ada"]["employee_id"], holiday["skipped"])
            self.assertIn(self.ids["lead"]["employee_id"], monday["no_schedule"])
            self.assertIsNone(
                db.query(AttendanceRecord).filter(
                    AttendanceRecord.employee_id == self.ids["lead"]["employee_id"],
                    AttendanceRecord.work_date == date(2026, 11, 30),
                ).first()
            )
            employee = db.get(Employee, self.ids["ada"]["employee_id"])
            actor = db.query(User).filter(User.email == "ada@week.test").one()
            with frozen(pkt(date(2026, 12, 3), 10, 0)):
                AttendanceService(db).check_in(employee, actor)
            db.commit()
            open_day = job.process_end_of_day(date(2026, 12, 3))
            again = job.process_end_of_day(date(2026, 12, 3))
            self.assertGreaterEqual(open_day["exceptions_created"], 1)
            self.assertEqual(again["exceptions_created"], 0)
            record = db.query(AttendanceRecord).filter(
                AttendanceRecord.employee_id == self.ids["ada"]["employee_id"],
                AttendanceRecord.work_date == date(2026, 12, 3),
            ).one()
            self.assertEqual(record.status, "incomplete")
            with frozen(pkt(date(2026, 12, 4), 23, 59)):
                first = job.pending_days()
            self.assertTrue(first)
            db.commit()
        finally:
            db.close()

    def test_same_instant_formats_once(self):
        instant = pkt(date(2026, 11, 28), 13, 6)
        self.assertEqual(as_utc_iso(instant), "2026-11-28T08:06:00Z")
        self.assertEqual(format_pkt(instant), "28 Nov 2026, 1:06 PM PKT")

    def test_banned_clocks(self):
        root = Path(__file__).resolve().parents[1]
        for path in (root / "app").rglob("*.py"):
            if path.name == "time.py":
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("datetime.utcnow(", text, path.name)
            self.assertNotIn("date.today(", text, path.name)
            self.assertNotIn("datetime.now(", text, path.name)
        frontend = root.parent / "frontend"
        for path in list(frontend.rglob("*.tsx")) + list(frontend.rglob("*.ts")):
            if "node_modules" in path.parts or ".next" in path.parts:
                continue
            if path.name in {"time.ts", "dates.ts"}:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("toLocaleTimeString", text, str(path))
            self.assertNotIn("toLocaleDateString", text, str(path))
            if path.name != "Charts.tsx":
                self.assertNotIn("toLocaleString", text, str(path))

    def _approve(self, who: str, week: date):
        with frozen(pkt(date(2026, 11, 28), 12, 0)):
            submitted = self.client.post(
                "/api/employee/weekly-schedule",
                headers=_headers(self.ids[who]),
                json={"week_start": week.isoformat(), "days": week_days(week, ("10:00", "19:00"))},
            )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        approved = self.client.post(
            f"/api/hrm/weekly-schedules/{submitted.json()['schedule_id']}/approve",
            headers=_headers(self.ids["admin"]),
        )
        self.assertEqual(approved.status_code, 200, approved.text)

    def _check(self, who: str, instant: datetime):
        with frozen(instant):
            return self.client.post("/api/employee/attendance/check-in", headers=_headers(self.ids[who]))

    def _clear(self, employee_id: int, work_date: date):
        db = SessionLocal()
        try:
            db.query(AttendanceRecord).filter(AttendanceRecord.employee_id == employee_id, AttendanceRecord.work_date == work_date).delete()
            db.commit()
        finally:
            db.close()


def _headers(person: dict) -> dict[str, str]:
    token = create_access_token(person["email"], person["role"], person["employee_id"], person["token_version"])
    return {"Authorization": f"Bearer {token}"}


def _token_user(user: User) -> dict:
    return {"email": user.email, "role": user.role, "employee_id": user.employee_id, "token_version": user.token_version}


def _user(db, name: str, code: str, email: str, role: str) -> User:
    employee = Employee(name=name, employee_code=code, email=email, role=role, status="active")
    db.add(employee)
    db.flush()
    user = User(email=email, hashed_password=hash_password("pass1234"), role=role, employee_id=employee.id, token_version=0)
    db.add(user)
    db.flush()
    return user
