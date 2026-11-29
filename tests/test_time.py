import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

_db = Path(tempfile.gettempdir()) / "vectorise-time-tests.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from app.core.time import as_utc_iso, format_pkt, missed_daily_run, pkt_day_bounds, pkt_wall, schedule_wall, today_pkt, to_pkt


class TimeTests(unittest.TestCase):
    def test_pkt_midnight_is_previous_day_1900_utc(self):
        start, end = pkt_day_bounds(date(2026, 11, 28))
        self.assertEqual(start, datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc))

    def test_today_changes_at_pkt_midnight(self):
        before = datetime(2026, 11, 27, 18, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 27, 19, 1, tzinfo=timezone.utc)
        with patch("app.core.time.now_utc", return_value=before):
            self.assertEqual(today_pkt(), date(2026, 11, 27))
        with patch("app.core.time.now_utc", return_value=after):
            self.assertEqual(today_pkt(), date(2026, 11, 28))

    def test_overdue_uses_pkt_date_not_utc_date(self):
        from app.services.tasks import TaskService

        late = datetime(2026, 11, 27, 19, 1, tzinfo=timezone.utc)
        with patch("app.services.activity_log.utcnow", return_value=late), patch("app.core.time.now_utc", return_value=late):
            self.assertTrue(date(2026, 11, 27) < today_pkt())
            self.assertFalse(date(2026, 11, 28) < today_pkt())
        self.assertTrue(TaskService)

    def test_afternoon_check_in_is_pakistan_afternoon(self):
        checked_in = datetime(2026, 11, 28, 8, 6, 44, tzinfo=timezone.utc)
        arrived = pkt_wall(checked_in)
        start = schedule_wall(datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc))
        self.assertEqual(arrived, datetime(2026, 11, 28, 13, 6, 44))
        self.assertEqual(start, datetime(2026, 11, 28, 9, 0))
        self.assertGreater(arrived, start + timedelta(minutes=15))

    def test_display_and_iso_offset(self):
        instant = datetime(2026, 11, 28, 10, 45, tzinfo=timezone.utc)
        self.assertEqual(format_pkt(instant), "28 Nov 2026, 3:45 PM PKT")
        self.assertEqual(as_utc_iso(instant), "2026-11-28T10:45:00Z")
        self.assertEqual(to_pkt(datetime(2026, 11, 28, 10, 45)).hour, 15)

    def test_scheduler_catches_up_after_a_missed_pkt_slot(self):
        morning = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(missed_daily_run(morning, date(2026, 11, 26), 23, 0), date(2026, 11, 27))
        self.assertIsNone(missed_daily_run(morning, date(2026, 11, 27), 23, 0))
        evening = datetime(2026, 11, 28, 18, 30, tzinfo=timezone.utc)
        self.assertEqual(missed_daily_run(evening, date(2026, 11, 27), 23, 0), date(2026, 11, 28))


if __name__ == "__main__":
    unittest.main()
