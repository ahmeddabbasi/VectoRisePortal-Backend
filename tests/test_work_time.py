import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-work-time-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi import HTTPException

from app.core.time import PKT, pkt_datetime
from app.database import Base, SessionLocal, engine
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.models.work_presence import WorkSegment
from app.services.attendance import AttendanceService
from app.services.auth import hash_password
from app.services.presence import PresenceService
from app.services.work_time import period_summary, record_breakdown
from app.api.time_routes import _require_person, time_summary
import app.models  # noqa: F401


def _pkt(day, hour, minute=0):
    return pkt_datetime(day, datetime.strptime(f"{hour:02d}:{minute:02d}", "%H:%M").time())


class WorkTimeTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.employee = Employee(name="Night", email="night@example.com", role="employee", status="active")
        self.other = Employee(name="Other", email="other@example.com", role="employee", status="active")
        self.db.add_all([self.employee, self.other])
        self.db.flush()
        self.user = User(email="night@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.employee.id, is_active=True)
        self.lead = User(email="lead@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.other.id, is_active=True)
        self.admin = User(email="admin@example.com", hashed_password=hash_password("secret123"), role="admin", is_active=True)
        self.db.add_all([self.user, self.lead, self.admin])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _record(self, start, end, schedule=("09:00", "17:00"), stored=0):
        row = AttendanceRecord(
            employee_id=self.employee.id,
            work_date=start.astimezone(PKT).date(),
            status="on_time",
            check_in_at=start,
            check_out_at=end,
            scheduled_start_time=schedule[0],
            scheduled_end_time=schedule[1],
            total_minutes=stored,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def _segment(self, record, kind, start, end):
        self.db.add(WorkSegment(
            employee_id=record.employee_id,
            attendance_record_id=record.id,
            work_date=record.work_date,
            kind=kind,
            started_at=start,
            ended_at=end,
        ))
        self.db.commit()

    def test_overnight_eight_hours_even_when_stored_total_is_zero(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        record = self._record(_pkt(day, 19), _pkt(day + timedelta(days=1), 3), ("19:00", "03:00"), stored=0)
        breakdown = record_breakdown(self.db, record)
        self.assertEqual(breakdown["elapsed_minutes"], 8 * 60)
        self.assertEqual(breakdown["worked_minutes"] + breakdown["break_minutes"] + breakdown["idle_minutes"], breakdown["elapsed_minutes"])
        self.assertTrue(breakdown["checkout_label"].endswith("+1 day"))
        self.assertFalse(breakdown["unusually_long"])
        described = AttendanceService(self.db).describe(record)
        self.assertEqual(described["hours_label"], "8h 0m")

    def test_twenty_hour_shift_is_flagged_and_not_capped(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        record = self._record(_pkt(day, 19), _pkt(day + timedelta(days=1), 15), ("19:00", "03:00"), stored=0)
        breakdown = record_breakdown(self.db, record)
        self.assertEqual(breakdown["elapsed_minutes"], 20 * 60)
        self.assertTrue(breakdown["unusually_long"])
        self.assertEqual(breakdown["review_label"], "Unusually long shift, review")

    def test_day_shift_and_evening_shift(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        morning = self._record(_pkt(day, 9), _pkt(day, 17))
        self.assertEqual(record_breakdown(self.db, morning)["elapsed_minutes"], 8 * 60)
        evening = AttendanceRecord(
            employee_id=self.other.id,
            work_date=day,
            status="on_time",
            check_in_at=_pkt(day, 17),
            check_out_at=_pkt(day + timedelta(days=1), 1),
            scheduled_start_time="17:00",
            scheduled_end_time="01:00",
            total_minutes=0,
        )
        self.db.add(evening)
        self.db.commit()
        self.assertEqual(record_breakdown(self.db, evening)["elapsed_minutes"], 8 * 60)

    def test_segments_are_clipped_and_the_parts_add_up(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        start = _pkt(day, 19)
        end = _pkt(day + timedelta(days=1), 3)
        record = self._record(start, end, ("19:00", "03:00"))
        self._segment(record, "work", start - timedelta(hours=1), start + timedelta(hours=2))
        self._segment(record, "idle", _pkt(day + timedelta(days=1), 0), _pkt(day + timedelta(days=1), 1))
        self._segment(record, "break", _pkt(day + timedelta(days=1), 1), _pkt(day + timedelta(days=1), 1, 20))
        self._segment(record, "work", _pkt(day + timedelta(days=1), 1, 20), end + timedelta(hours=2))
        breakdown = record_breakdown(self.db, record)
        self.assertEqual(breakdown["idle_minutes"], 60)
        self.assertEqual(breakdown["break_minutes"], 20)
        self.assertEqual(breakdown["worked_minutes"], 8 * 60 - 80)
        self.assertEqual(breakdown["worked_minutes"] + breakdown["break_minutes"] + breakdown["idle_minutes"], breakdown["elapsed_minutes"])
        self.assertTrue(any(item["started_pkt"].endswith("+1 day") or item["ended_pkt"].endswith("+1 day") for item in breakdown["segments"]))

    def test_open_shift_across_midnight_stays_working(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        record = AttendanceRecord(
            employee_id=self.employee.id,
            work_date=day,
            status="on_time",
            check_in_at=_pkt(day, 23, 40),
            scheduled_start_time="19:00",
            scheduled_end_time="03:00",
        )
        self.db.add(record)
        self.db.commit()
        PresenceService(self.db).on_check_in(self.employee, record, record.check_in_at)
        self.db.commit()
        snapshot = PresenceService(self.db).snapshot(self.employee, _pkt(day + timedelta(days=1), 0, 10))
        self.assertTrue(snapshot["checked_in"])
        self.assertEqual(snapshot["status"], "working")
        self.assertEqual(snapshot["work_date"], day.isoformat())
        self.assertGreaterEqual(snapshot["worked_seconds"], 30 * 60)

    def test_naive_sqlite_datetimes_keep_the_utc_instant(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        start = _pkt(day, 19).replace(tzinfo=None)
        end = _pkt(day + timedelta(days=1), 3).replace(tzinfo=None)
        record = self._record(start, end, ("19:00", "03:00"), stored=0)
        self.assertEqual(record_breakdown(self.db, record)["elapsed_minutes"], 480)

    def test_permissions(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        _require_person(self.db, self.admin, self.employee.id)
        _require_person(self.db, self.user, self.employee.id)
        with self.assertRaises(HTTPException) as denied:
            _require_person(self.db, self.user, self.other.id)
        self.assertEqual(denied.exception.status_code, 403)
        self.db.add(TeamLeadAssignment(team_lead_id=self.other.id, employee_id=self.employee.id))
        self.db.commit()
        _require_person(self.db, self.lead, self.employee.id)
        summary = time_summary(self.employee.id, day, day, self.admin, self.db)
        self.assertEqual(summary["employee_id"], self.employee.id)
        with self.assertRaises(HTTPException) as other:
            time_summary(self.other.id, day, day, self.user, self.db)
        self.assertEqual(other.exception.status_code, 403)

    def test_period_summary_matches_day_breakdown(self):
        day = datetime(2026, 12, 18, tzinfo=PKT).date()
        record = self._record(_pkt(day, 19), _pkt(day + timedelta(days=1), 3), ("19:00", "03:00"))
        summary = period_summary(self.db, self.employee.id, day, day)
        breakdown = record_breakdown(self.db, record)
        self.assertEqual(summary["worked_minutes"], breakdown["worked_minutes"])
        self.assertEqual(summary["elapsed_minutes"], 480)


if __name__ == "__main__":
    unittest.main()
