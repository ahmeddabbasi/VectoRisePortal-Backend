import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-perf-budget.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from sqlalchemy import event

from app.core.time import PKT, pkt_datetime
from app.database import Base, SessionLocal, engine
from app.models.attendance_record import AttendanceRecord
from app.models.department import Department
from app.models.employee import Employee
from app.models.system_setting import SystemSetting
from app.models.task import Task
from app.models.user import User
from app.models.work_presence import WorkSegment
from app.services.attendance import AttendanceService
from app.services.auth import create_access_token, hash_password
from app.services.settings_service import SettingsService
from app.services.task_lateness import is_overdue
from app.services.tasks import TaskService
from app.services.work_time import day_rows, record_breakdown
from app.core.time import today_pkt
import app.models  # noqa: F401

EMPLOYEES = 20
DAYS = 90


class QueryBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        department = Department(name="Ops")
        db.add(department)
        db.flush()
        db.add(SystemSetting(key="manual_break_minutes", value="25"))
        db.add(SystemSetting(key="long_shift_review_hours", value="16"))
        db.add(User(
            email="admin-perf@example.com",
            hashed_password=hash_password("admin123"),
            role="admin",
            is_active=True,
            token_version=0,
        ))
        people = []
        for index in range(EMPLOYEES):
            person = Employee(
                name=f"Person {index:02d}",
                email=f"person{index:02d}@example.com",
                role="employee",
                status="active",
                department_id=department.id,
            )
            db.add(person)
            people.append(person)
        db.flush()
        start = datetime(2026, 9, 1, tzinfo=PKT).date()
        for person in people:
            db.add(Task(title=f"Task {person.id}", assigned_employee_id=person.id, due_date=start, status="in_progress"))
            for offset in range(DAYS):
                day = start + timedelta(days=offset)
                check_in = pkt_datetime(day, datetime.strptime("09:00", "%H:%M").time())
                check_out = pkt_datetime(day, datetime.strptime("17:00", "%H:%M").time())
                record = AttendanceRecord(
                    employee_id=person.id,
                    work_date=day,
                    status="on_time",
                    check_in_at=check_in,
                    check_out_at=check_out,
                    scheduled_start_time="09:00",
                    scheduled_end_time="17:00",
                    total_minutes=480,
                )
                db.add(record)
                db.flush()
                db.add(WorkSegment(
                    employee_id=person.id,
                    attendance_record_id=record.id,
                    work_date=day,
                    kind="work",
                    started_at=check_in,
                    ended_at=check_out,
                ))
        db.commit()
        db.close()

    def setUp(self):
        self.db = SessionLocal()
        self.queries = []

        def before(conn, cursor, statement, parameters, context, executemany):
            context._started = time.perf_counter()

        def after(conn, cursor, statement, parameters, context, executemany):
            self.queries.append(" ".join(statement.split()))

        self._before = before
        self._after = after
        event.listen(engine, "before_cursor_execute", before)
        event.listen(engine, "after_cursor_execute", after)

    def tearDown(self):
        event.remove(engine, "before_cursor_execute", self._before)
        event.remove(engine, "after_cursor_execute", self._after)
        self.db.close()

    def test_work_time_board_stays_within_query_budget(self):
        start = datetime(2026, 9, 1, tzinfo=PKT).date()
        end = start + timedelta(days=DAYS - 1)
        self.queries.clear()
        rows = day_rows(self.db, None, end - timedelta(days=6), end)
        settings_queries = [sql for sql in self.queries if "system_settings" in sql.lower()]
        department_queries = [sql for sql in self.queries if "from departments" in sql.lower()]
        self.assertEqual(len(rows), EMPLOYEES * 7)
        self.assertLessEqual(len(self.queries), 3, self.queries)
        self.assertLessEqual(len(settings_queries), 1, settings_queries)
        self.assertLessEqual(len(department_queries), 1, department_queries)
        sample = rows[0]
        again = record_breakdown(self.db, self.db.get(AttendanceRecord, sample["id"]))
        self.assertEqual(sample["worked_minutes"], again["worked_minutes"])
        self.assertEqual(sample["elapsed_minutes"], again["elapsed_minutes"])
        self.assertEqual(sample["break_minutes"], again["break_minutes"])
        self.assertEqual(sample["idle_minutes"], again["idle_minutes"])

    def test_dashboard_reads_stay_within_query_budget(self):
        self.queries.clear()
        AttendanceService(self.db).today_summary_merged()
        TaskService(self.db).dashboard_stats()
        self.assertLessEqual(len(self.queries), 2, self.queries)

    def test_dashboard_figures_match_the_previous_calculation(self):
        attendance = AttendanceService(self.db)
        self.assertEqual(attendance.today_summary_merged(), attendance.today_summary())
        stats = TaskService(self.db).dashboard_stats()
        overdue = sum(1 for task in self.db.query(Task).all() if is_overdue(task, today_pkt()))
        self.assertEqual(stats["overdue"], overdue)
        start = datetime(2026, 9, 1, tzinfo=PKT).date()
        end = start + timedelta(days=6)
        rows = day_rows(self.db, None, end - timedelta(days=6), end)
        for row in rows:
            again = record_breakdown(self.db, self.db.get(AttendanceRecord, row["id"]))
            self.assertEqual(row["worked_minutes"], again["worked_minutes"])
            self.assertEqual(row["elapsed_minutes"], again["elapsed_minutes"])
            self.assertEqual(row["break_minutes"], again["break_minutes"])
            self.assertEqual(row["idle_minutes"], again["idle_minutes"])

    def test_http_dashboard_and_work_time_stay_within_query_budget(self):
        from fastapi.testclient import TestClient

        from app.core.auth_cache import clear_auth_cache
        from app.core.summary_cache import invalidate_summaries
        from app.main import app
        from app.services.settings_service import clear_settings_cache

        clear_auth_cache()
        invalidate_summaries()
        clear_settings_cache()
        token = create_access_token("admin-perf@example.com", "admin", None, 0)
        headers = {"Authorization": f"Bearer {token}"}
        def counted(response):
            timing = response.headers.get("server-timing") or ""
            for part in timing.split(","):
                if part.strip().startswith("queries;"):
                    return int(part.split("=", 1)[-1].strip().strip('"'))
            self.fail(timing)

        with TestClient(app) as client:
            time.sleep(0.4)
            dashboard = client.get("/api/admin/dashboard", headers=headers)
            self.assertEqual(dashboard.status_code, 200, dashboard.text)
            self.assertGreaterEqual(counted(dashboard), 2, dashboard.headers.get("server-timing"))
            self.assertLessEqual(counted(dashboard), 5, dashboard.headers.get("server-timing"))
            figures = dashboard.json()
            self.assertEqual(figures["workforce"], AttendanceService(self.db).today_summary())
            stats = TaskService(self.db).dashboard_stats()
            self.assertEqual(figures["tasks"]["overdue"], stats["overdue"])
            self.assertEqual(figures["tasks"]["total_active"], stats["total_active"])
            self.assertEqual(figures["tasks"]["completed_today"], stats["completed_today"])

            warm = client.get("/api/admin/dashboard", headers=headers)
            self.assertEqual(warm.status_code, 200)
            self.assertEqual(warm.json(), figures)
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

            etag = dashboard.headers.get("etag")
            self.assertTrue(etag)
            cached = client.get("/api/admin/dashboard", headers={**headers, "If-None-Match": etag})
            self.assertEqual(cached.status_code, 304)

            start = datetime(2026, 9, 1, tzinfo=PKT).date()
            end = start + timedelta(days=6)
            path = f"/api/time/board?start={start.isoformat()}&end={end.isoformat()}&search=&sort=name&group=employee&page=1&team=false"
            board = client.get(path, headers=headers)
            self.assertEqual(board.status_code, 200, board.text)
            self.assertGreaterEqual(counted(board), 2, board.headers.get("server-timing"))
            self.assertLessEqual(counted(board), 5, board.headers.get("server-timing"))
            payload = board.json()
            self.assertEqual(len(payload["days"]), EMPLOYEES * 7)
            sample = payload["days"][0]
            again = record_breakdown(self.db, self.db.get(AttendanceRecord, sample["id"]))
            self.assertEqual(sample["worked_minutes"], again["worked_minutes"])
            self.assertEqual(sample["idle_minutes"], again["idle_minutes"])

            warm_board = client.get(path, headers=headers)
            self.assertEqual(warm_board.json(), payload)
            self.assertLessEqual(counted(warm_board), 1, warm_board.headers.get("server-timing"))

            ready = client.get("/health/ready")
            self.assertEqual(ready.status_code, 200)
            ready_again = client.get("/health/ready")
            self.assertEqual(ready_again.status_code, 200)
            self.assertEqual(counted(ready_again), 0, ready_again.headers.get("server-timing"))

    def test_settings_reload_after_a_change(self):
        service = SettingsService(self.db)
        self.assertEqual(service.get_int("manual_break_minutes", 25), 25)
        service.set("manual_break_minutes", "30")
        self.db.commit()
        self.assertEqual(SettingsService(self.db).get_int("manual_break_minutes", 25), 30)

    def test_pool_does_not_pre_ping(self):
        self.assertFalse(engine.pool._pre_ping)
        self.assertEqual(engine.pool._recycle, 280)


if __name__ == "__main__":
    unittest.main()
