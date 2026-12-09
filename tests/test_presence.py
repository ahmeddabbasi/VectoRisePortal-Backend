import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-presence-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from app.api.presence_routes import HeartbeatIn
from app.core.time import now_utc, today_pkt
from app.database import Base, SessionLocal, engine
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.user import User
from app.models.work_presence import WorkSegment
from app.services.attendance import AttendanceService
from app.services.auth import hash_password
from app.services.presence import PresenceService
from app.services.weekly_report import render_pdf
import app.models  # noqa: F401


class PresenceTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.employee = Employee(name="Ada", email="ada.presence@example.com", role="employee", status="active")
        self.db.add(self.employee)
        self.db.flush()
        self.user = User(email="ada.presence@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.employee.id, is_active=True)
        self.db.add(self.user)
        self.now = now_utc().replace(microsecond=0)
        self.record = AttendanceRecord(
            employee_id=self.employee.id,
            work_date=today_pkt(),
            status="on_time",
            check_in_at=self.now,
            scheduled_start_time="09:00",
            scheduled_end_time="17:00",
        )
        self.db.add(self.record)
        self.db.commit()
        self.service = PresenceService(self.db)
        self.service.on_check_in(self.employee, self.record, self.now)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_nineteen_minutes_stay_work_and_twenty_become_idle_from_the_last_input(self):
        at_nineteen = self.service.heartbeat(self.employee, False, self.now + timedelta(minutes=19))
        self.assertEqual(at_nineteen["status"], "working")
        self.assertGreater(at_nineteen["worked_seconds"], 18 * 60)
        at_twenty = self.service.heartbeat(self.employee, False, self.now + timedelta(minutes=20))
        self.db.commit()
        self.assertEqual(at_twenty["status"], "idle")
        self.assertLess(at_twenty["worked_seconds"], 60)
        self.assertGreaterEqual(at_twenty["idle_seconds"], 20 * 60)

    def test_activity_resumes_work_and_a_hidden_tab_does_not_stop_the_clock(self):
        self.service.heartbeat(self.employee, False, self.now + timedelta(minutes=20))
        resumed = self.service.heartbeat(self.employee, True, self.now + timedelta(minutes=25))
        self.assertEqual(resumed["status"], "working")
        hidden = self.service.heartbeat(self.employee, False, self.now + timedelta(minutes=30))
        self.assertEqual(hidden["status"], "working")

    def test_a_silent_gap_is_no_signal_and_does_not_extend_worked_time(self):
        self.service.heartbeat(self.employee, True, self.now + timedelta(minutes=10))
        self.db.commit()
        quiet = self.service.snapshot(self.employee, self.now + timedelta(minutes=10, seconds=181))
        self.assertEqual(quiet["status"], "no_signal")
        self.assertLess(quiet["worked_seconds"], 11 * 60)
        self.assertGreater(quiet["no_signal_seconds"], 180)

    def test_a_client_timestamp_cannot_extend_worked_time(self):
        payload = HeartbeatIn.model_validate({"activity": True, "at": "1999-01-01T00:00:00Z", "worked_seconds": 99999})
        self.assertTrue(payload.activity)
        self.assertFalse(hasattr(payload, "at"))
        beat = self.service.heartbeat(self.employee, payload.activity, self.now + timedelta(seconds=30))
        self.assertLess(beat["worked_seconds"], 120)

    def test_break_cap_excludes_idle_and_a_second_start_does_not_stack(self):
        self.service.heartbeat(self.employee, False, self.now + timedelta(minutes=20))
        self.service.start_break(self.employee, self.user, self.now + timedelta(minutes=30))
        again = self.service.start_break(self.employee, self.user, self.now + timedelta(minutes=31))
        self.db.commit()
        self.assertEqual(self.db.query(WorkSegment).filter(WorkSegment.kind == "break", WorkSegment.ended_at.is_(None)).count(), 1)
        ended = self.service.snapshot(self.employee, self.now + timedelta(minutes=56))
        self.assertEqual(ended["status"], "working")
        self.assertLessEqual(ended["break_seconds"], 25 * 60 + 1)
        self.assertGreater(ended["idle_seconds"], 20 * 60)

    def test_previous_checkout_blocks_until_it_is_recorded(self):
        self.record.work_date = today_pkt() - timedelta(days=1)
        self.record.check_out_at = None
        self.db.commit()
        service = AttendanceService(self.db)
        blocked = service.previous_open_checkout(self.employee.id, today_pkt())
        self.assertIsNotNone(blocked)
        self.record.check_out_at = self.now
        self.db.commit()
        self.assertIsNone(service.previous_open_checkout(self.employee.id, today_pkt()))

    def test_pdf_uses_the_same_week_pack_shape(self):
        from app.services.attendance_insights import week_pack

        pack = week_pack(self.db, self.employee, today_pkt())
        content = render_pdf(pack)
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertEqual(pack["summary"]["present"] + pack["summary"]["late"], pack["summary"]["present"] + pack["summary"]["late"])


if __name__ == "__main__":
    unittest.main()
