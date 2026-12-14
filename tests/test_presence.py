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

    def _visit(self, at):
        return self.service.engage(self.employee, True, True, True, at)

    def test_idle_starts_at_45_minutes_and_the_window_counts_as_work(self):
        at_forty_four = self.service.snapshot(self.employee, self.now + timedelta(minutes=44))
        self.assertEqual(at_forty_four["status"], "working")
        self.assertGreater(at_forty_four["worked_seconds"], 43 * 60)
        at_forty_five = self.service.snapshot(self.employee, self.now + timedelta(minutes=45))
        self.assertEqual(at_forty_five["status"], "idle")
        self.assertGreaterEqual(at_forty_five["worked_seconds"], 44 * 60)
        self.assertLess(at_forty_five["idle_seconds"], 90)

    def test_the_reminder_fires_once_and_a_visit_clears_it(self):
        from app.models.notification import Notification

        self.service.snapshot(self.employee, self.now + timedelta(minutes=40))
        self.service.snapshot(self.employee, self.now + timedelta(minutes=41))
        self.db.commit()
        notes = self.db.query(Notification).filter(Notification.user_id == self.user.id).all()
        self.assertEqual(len(notes), 1)
        self._visit(self.now + timedelta(minutes=42))
        self.service.snapshot(self.employee, self.now + timedelta(minutes=82))
        self.db.commit()
        self.assertEqual(self.db.query(Notification).filter(Notification.user_id == self.user.id).count(), 2)

    def test_leaving_during_confirmation_keeps_idle_and_a_full_return_ends_it(self):
        self.service.snapshot(self.employee, self.now + timedelta(minutes=45))
        early = self._visit(self.now + timedelta(minutes=50))
        self.assertEqual(early["status"], "idle")
        left = self._visit(self.now + timedelta(minutes=54))
        self.assertEqual(left["status"], "idle")
        self._visit(self.now + timedelta(minutes=60))
        self._visit(self.now + timedelta(minutes=61))
        done = self._visit(self.now + timedelta(minutes=62))
        self.assertEqual(done["status"], "working")
        self.assertGreater(done["next_visit_seconds"], 40 * 60)

    def test_a_hidden_tab_does_not_count_and_a_closed_tab_becomes_idle(self):
        hidden = self.service.engage(self.employee, False, False, True, self.now + timedelta(minutes=10))
        self.assertEqual(hidden["status"], "working")
        later = self.service.snapshot(self.employee, self.now + timedelta(minutes=46))
        self.assertEqual(later["status"], "idle")

    def test_a_rapid_or_forged_ping_cannot_extend_worked_time(self):
        payload = HeartbeatIn.model_validate({"activity": True, "at": "1999-01-01T00:00:00Z", "worked_seconds": 99999})
        self.assertFalse(hasattr(payload, "at"))
        first = self._visit(self.now + timedelta(minutes=10))
        second = self._visit(self.now + timedelta(minutes=10, seconds=10))
        self.assertAlmostEqual(first["next_visit_seconds"] - second["next_visit_seconds"], 10, delta=2)
        beat = self.service.heartbeat(self.employee, True, self.now + timedelta(minutes=56))
        self.assertEqual(beat["status"], "idle")
        self.assertLess(beat["worked_seconds"], 56 * 60)
        self.assertGreater(beat["worked_seconds"], 54 * 60)

    def test_a_manual_break_pauses_idle_and_restarts_the_visit_window(self):
        self.service.start_break(self.employee, self.user, self.now + timedelta(minutes=10))
        during = self.service.snapshot(self.employee, self.now + timedelta(minutes=20))
        self.assertEqual(during["status"], "on_break")
        self.assertEqual(during["idle_seconds"], 0)
        ended = self.service.end_break(self.employee, self.user, self.now + timedelta(minutes=20))
        self.assertEqual(ended["status"], "working")
        self.assertGreater(ended["next_visit_seconds"], 40 * 60)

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
        self.assertIn("legacy_minutes", pack["summary"])
        self.assertEqual(pack["summary"]["idle_minutes"], 0)

    def test_an_open_overnight_check_in_stays_on_the_check_in_date(self):
        later = self.now + timedelta(hours=8)
        snap = self.service.snapshot(self.employee, later)
        self.assertEqual(snap["status"], "idle")
        self.assertEqual(self.record.work_date, today_pkt())
        self.assertGreaterEqual(snap["worked_seconds"], 44 * 60)
        self.assertLess(snap["worked_seconds"], 46 * 60)
        self.assertGreater(snap["idle_seconds"], 6 * 3600)

    def test_images_and_upload_routes_use_the_shared_module(self):
        from io import BytesIO

        from fastapi import HTTPException
        from PIL import Image

        from app.core.uploads import clean_stored_image, safe_upload_name

        image = Image.new("RGB", (16, 16), "red")
        raw = BytesIO()
        image.save(raw, format="JPEG", quality=85)
        payload = raw.getvalue()
        self.assertTrue(payload.startswith(b"\xff\xd8\xff"))
        stored = clean_stored_image(payload, "jpg")
        self.assertTrue(stored.startswith(b"\xff\xd8\xff"))
        self.assertNotIn(b"GPS", stored)
        with self.assertRaises(HTTPException):
            clean_stored_image(b"\xff\xd8\xff" + b"not-a-jpeg", "jpg")
        with self.assertRaises(HTTPException):
            safe_upload_name("../secret.jpg", {"jpg"})
        with self.assertRaises(HTTPException):
            safe_upload_name("notes.pdf.jpg", {"jpg", "pdf"})
        root = Path(__file__).resolve().parents[1] / "app" / "api"
        for path in root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "UploadFile" not in text:
                continue
            self.assertTrue(
                "read_instruction_upload" in text or "read_submission_upload" in text or "save_portrait" in text,
                path.name,
            )

    def test_svg_is_rejected_and_keepalive_stays_off_in_tests(self):
        from fastapi import HTTPException

        from app.core.uploads import clean_stored_image
        from app.services.keepalive import interval_seconds, public_health_url
        from app.config import settings

        with self.assertRaises(HTTPException):
            clean_stored_image(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "png")
        self.assertFalse(settings.keepalive_on)
        self.assertGreaterEqual(interval_seconds(), 5 * 60)
        self.assertLessEqual(interval_seconds(), 14 * 60)
        self.assertEqual(public_health_url(), "")
        import tempfile

        from app.services import keepalive

        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.close()
        os.remove(handle.name)
        os.environ["KEEPALIVE_LOCK"] = handle.name
        self.assertTrue(keepalive._acquire_once())
        self.assertFalse(keepalive._acquire_once())
        keepalive._release()
        os.environ.pop("KEEPALIVE_LOCK", None)
        os.environ["KEEPALIVE_URL"] = "http://127.0.0.1:8000"
        self.assertEqual(public_health_url(), "")
        os.environ["KEEPALIVE_URL"] = "https://vectoriseportal-backend.onrender.com"
        self.assertEqual(public_health_url(), "https://vectoriseportal-backend.onrender.com/health")
        os.environ["KEEPALIVE_INTERVAL_MINUTES"] = "1"
        self.assertEqual(interval_seconds(), 5 * 60)
        os.environ["KEEPALIVE_INTERVAL_MINUTES"] = "30"
        self.assertEqual(interval_seconds(), 14 * 60)
        os.environ.pop("KEEPALIVE_URL", None)
        os.environ.pop("KEEPALIVE_INTERVAL_MINUTES", None)


if __name__ == "__main__":
    unittest.main()
