import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-round-trip-budget.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient
from sqlalchemy import func

from app.core.auth_cache import clear_auth_cache
from app.core.summary_cache import invalidate_summaries
from app.core.time import now_utc, today_pkt, week_start_pkt
from app.database import Base, SessionLocal, engine
from app.models.chat import ChatConversation, ChatMessage, ChatParticipant
from app.models.department import Department
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.task import Task
from app.models.task_checklist_item import TaskChecklistItem
from app.models.user import User
from app.services.attendance import AttendanceService
from app.services.auth import create_access_token, hash_password
from app.services.chat import ChatService
from app.services.notifications import NotificationService
from app.services.settings_service import SettingsService, clear_settings_cache
from app.services.task_lateness import is_overdue
from app.services.tasks import TaskService
from app.services.weekly_schedule import WeeklyScheduleService
import app.models  # noqa: F401


def counted(response):
    timing = response.headers.get("server-timing") or ""
    for part in timing.split(","):
        if part.strip().startswith("queries;"):
            return int(part.split("=", 1)[-1].strip().strip('"'))
    raise AssertionError(timing)


def legacy_conversations(db, user_id: int) -> list[dict]:
    conv_ids = [
        p.conversation_id
        for p in db.query(ChatParticipant).filter(ChatParticipant.user_id == user_id).all()
    ]
    if not conv_ids:
        return []
    conversations = (
        db.query(ChatConversation)
        .filter(ChatConversation.id.in_(conv_ids))
        .order_by(ChatConversation.updated_at.desc())
        .all()
    )
    participants = (
        db.query(ChatParticipant.conversation_id, ChatParticipant.user_id)
        .filter(ChatParticipant.conversation_id.in_(conv_ids))
        .all()
    )
    participants_by_conv: dict[int, set[int]] = {}
    user_ids: set[int] = set()
    for conv_id, uid in participants:
        participants_by_conv.setdefault(conv_id, set()).add(uid)
        user_ids.add(uid)
    users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()}
    employee_ids = {u.employee_id for u in users.values() if u.employee_id}
    employees = (
        {e.id: e.name for e in db.query(Employee).filter(Employee.id.in_(employee_ids)).all()}
        if employee_ids
        else {}
    )
    recent_msgs = (
        db.query(ChatMessage)
        .filter(ChatMessage.conversation_id.in_(conv_ids))
        .order_by(ChatMessage.conversation_id, ChatMessage.created_at.desc())
        .all()
    )
    last_msg_map: dict[int, ChatMessage] = {}
    for msg in recent_msgs:
        if msg.conversation_id not in last_msg_map:
            last_msg_map[msg.conversation_id] = msg
    unread_rows = (
        db.query(ChatMessage.conversation_id, func.count(ChatMessage.id))
        .filter(
            ChatMessage.conversation_id.in_(conv_ids),
            ChatMessage.sender_id != user_id,
            ChatMessage.read_at.is_(None),
        )
        .group_by(ChatMessage.conversation_id)
        .all()
    )
    unread_map = {cid: count for cid, count in unread_rows}
    result = []
    for conv in conversations:
        participant_ids = participants_by_conv.get(conv.id, set())
        last_msg = last_msg_map.get(conv.id)
        members = []
        for uid in participant_ids:
            user = users.get(uid)
            if not user:
                continue
            name = employees.get(user.employee_id) if user.employee_id else user.email
            members.append({"user_id": uid, "name": name, "role": user.role})
        others = [uid for uid in participant_ids if uid != user_id]
        title = conv.title
        if not title:
            if len(others) == 1:
                other = users.get(others[0])
                if other and other.employee_id:
                    title = employees.get(other.employee_id, other.email)
                else:
                    title = other.email if other else "Conversation"
            else:
                title = "Group chat"
        result.append(
            {
                "id": conv.id,
                "title": title,
                "participants": members,
                "last_message": last_msg.body if last_msg else None,
                "last_message_at": last_msg.created_at.isoformat() if last_msg else None,
                "unread_count": unread_map.get(conv.id, 0),
            }
        )
    return result


def comparable_conversations(rows: list[dict]) -> list[dict]:
    cleaned = []
    for row in rows:
        item = dict(row)
        item["participants"] = sorted(item["participants"], key=lambda member: member["user_id"])
        cleaned.append(item)
    return cleaned


class RoundTripBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        department = Department(name="Ops")
        db.add(department)
        db.flush()
        admin_employee = Employee(
            name="Admin Person",
            email="admin-round@example.com",
            role="admin",
            status="active",
            department_id=department.id,
        )
        worker = Employee(
            name="Worker Person",
            email="worker-round@example.com",
            role="employee",
            status="active",
            department_id=department.id,
        )
        other = Employee(
            name="Other Person",
            email="other-round@example.com",
            role="employee",
            status="active",
            department_id=department.id,
        )
        db.add_all([admin_employee, worker, other])
        db.flush()
        admin = User(
            email="admin-round@example.com",
            hashed_password=hash_password("admin123"),
            role="admin",
            employee_id=admin_employee.id,
            is_active=True,
            token_version=0,
        )
        worker_user = User(
            email="worker-round@example.com",
            hashed_password=hash_password("employee123"),
            role="employee",
            employee_id=worker.id,
            is_active=True,
            token_version=0,
        )
        other_user = User(
            email="other-round@example.com",
            hashed_password=hash_password("employee123"),
            role="employee",
            employee_id=other.id,
            is_active=True,
            token_version=0,
        )
        db.add_all([admin, worker_user, other_user])
        db.flush()
        conv = ChatConversation(title=None)
        db.add(conv)
        db.flush()
        db.add_all(
            [
                ChatParticipant(conversation_id=conv.id, user_id=admin.id),
                ChatParticipant(conversation_id=conv.id, user_id=worker_user.id),
            ]
        )
        earlier = now_utc() - timedelta(minutes=5)
        later = now_utc()
        db.add(
            ChatMessage(
                conversation_id=conv.id,
                sender_id=worker_user.id,
                body="First note",
                created_at=earlier,
            )
        )
        db.add(
            ChatMessage(
                conversation_id=conv.id,
                sender_id=worker_user.id,
                body="Latest note",
                created_at=later,
            )
        )
        task = Task(
            title="Budget task",
            assigned_employee_id=worker.id,
            due_date=today_pkt() - timedelta(days=1),
            status="in_progress",
        )
        db.add(task)
        db.flush()
        db.add(TaskChecklistItem(task_id=task.id, label="Step one", sort_order=0))
        db.add(
            Notification(
                user_id=admin.id,
                title="Budget note",
                message="Unread item",
                notification_type="system",
            )
        )
        SettingsService(db).set("schedule_gate_enabled", "false")
        db.commit()
        cls.admin_id = admin.id
        cls.worker_id = worker.id
        cls.worker_user_id = worker_user.id
        cls.admin_email = admin.email
        cls.worker_email = worker_user.email
        db.close()

    def setUp(self):
        clear_auth_cache()
        invalidate_summaries()
        clear_settings_cache()
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def _client(self):
        from app.main import app

        return TestClient(app)

    def _admin_headers(self):
        token = create_access_token(self.admin_email, "admin", None, 0)
        return {"Authorization": f"Bearer {token}"}

    def _worker_headers(self):
        user = self.db.query(User).filter(User.email == self.worker_email).one()
        token = create_access_token(user.email, user.role, user.employee_id, user.token_version or 0)
        return {"Authorization": f"Bearer {token}"}

    def test_chat_conversations_stay_within_query_budget(self):
        expected = comparable_conversations(legacy_conversations(self.db, self.admin_id))
        self.assertEqual(
            comparable_conversations(ChatService(self.db).list_conversations(self.admin_id)),
            expected,
        )
        with self._client() as client:
            time.sleep(0.2)
            headers = self._admin_headers()
            cold = client.get("/api/chat/conversations", headers=headers)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertGreaterEqual(counted(cold), 1, cold.headers.get("server-timing"))
            self.assertLessEqual(counted(cold), 3, cold.headers.get("server-timing"))
            self.assertEqual(comparable_conversations(cold.json()), expected)
            warm = client.get("/api/chat/conversations", headers=headers)
            self.assertEqual(comparable_conversations(warm.json()), expected)
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

    def test_employees_stay_within_query_budget(self):
        expected = []
        for emp in self.db.query(Employee).order_by(Employee.name).all():
            expected.append(
                {
                    "id": emp.id,
                    "name": emp.name,
                    "department_name": emp.department.name if emp.department else None,
                    "sales_access": bool(emp.user.sales_access) if emp.user else False,
                    "can_review_tasks": bool(emp.user.can_review_tasks) if emp.user else False,
                }
            )
        with self._client() as client:
            time.sleep(0.2)
            headers = self._admin_headers()
            cold = client.get("/api/admin/employees", headers=headers)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertGreaterEqual(counted(cold), 1, cold.headers.get("server-timing"))
            self.assertLessEqual(counted(cold), 3, cold.headers.get("server-timing"))
            got = [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "department_name": row["department_name"],
                    "sales_access": row["sales_access"],
                    "can_review_tasks": row["can_review_tasks"],
                }
                for row in cold.json()
            ]
            self.assertEqual(got, expected)
            warm = client.get("/api/admin/employees", headers=headers)
            self.assertEqual(warm.json(), cold.json())
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

    def test_login_stays_within_query_budget(self):
        with self._client() as client:
            time.sleep(0.2)
            response = client.post(
                "/api/auth/login",
                json={"email": self.admin_email, "password": "admin123"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertGreaterEqual(counted(response), 1, response.headers.get("server-timing"))
            self.assertLessEqual(counted(response), 2, response.headers.get("server-timing"))
            body = response.json()
            self.assertEqual(body["email"], self.admin_email)
            self.assertEqual(body["role"], "admin")
            self.assertEqual(body["name"], "Admin Person")
            self.assertTrue(body["leads_team"])
            self.assertTrue(body["access_token"])

    def test_chat_unread_stays_within_query_budget(self):
        expected = ChatService(self.db).unread_total(self.admin_id)
        legacy = (
            self.db.query(func.count(ChatMessage.id))
            .filter(
                ChatMessage.conversation_id.in_(
                    [
                        row.conversation_id
                        for row in self.db.query(ChatParticipant).filter(ChatParticipant.user_id == self.admin_id)
                    ]
                ),
                ChatMessage.sender_id != self.admin_id,
                ChatMessage.read_at.is_(None),
            )
            .scalar()
        )
        self.assertEqual(expected, int(legacy or 0))
        with self._client() as client:
            time.sleep(0.2)
            headers = self._admin_headers()
            cold = client.get("/api/chat/unread-count", headers=headers)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertGreaterEqual(counted(cold), 1, cold.headers.get("server-timing"))
            self.assertLessEqual(counted(cold), 2, cold.headers.get("server-timing"))
            self.assertEqual(cold.json()["count"], expected)
            warm = client.get("/api/chat/unread-count", headers=headers)
            self.assertEqual(warm.json()["count"], expected)
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

    def test_tasks_stay_within_query_budget(self):
        tasks = TaskService(self.db).list_tasks()
        expected = []
        for task in tasks:
            presented = TaskService(self.db).present(task)
            expected.append(
                {
                    "id": presented.id,
                    "title": presented.title,
                    "overdue": presented.overdue,
                    "checklist": [item.label for item in presented.checklist_items],
                }
            )
            self.assertEqual(presented.overdue, is_overdue(task, today_pkt()))
        with self._client() as client:
            time.sleep(0.2)
            headers = self._admin_headers()
            cold = client.get("/api/hrm/tasks", headers=headers)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertGreaterEqual(counted(cold), 1, cold.headers.get("server-timing"))
            self.assertLessEqual(counted(cold), 3, cold.headers.get("server-timing"))
            got = [
                {
                    "id": row["id"],
                    "title": row["title"],
                    "overdue": row["overdue"],
                    "checklist": [item["label"] for item in row["checklist_items"]],
                }
                for row in cold.json()
            ]
            self.assertEqual(got, expected)
            warm = client.get("/api/hrm/tasks", headers=headers)
            self.assertEqual(warm.json(), cold.json())
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

    def test_notifications_stay_within_query_budget(self):
        expected_list = [
            {"id": row.id, "title": row.title, "is_read": row.is_read}
            for row in NotificationService(self.db).list_for_user(self.admin_id, days=3)
        ]
        expected_count = NotificationService(self.db).unread_count(self.admin_id, days=3)
        with self._client() as client:
            time.sleep(0.2)
            headers = self._admin_headers()
            cold = client.get("/api/notifications?days=3", headers=headers)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertGreaterEqual(counted(cold), 1, cold.headers.get("server-timing"))
            self.assertLessEqual(counted(cold), 2, cold.headers.get("server-timing"))
            got = [{"id": row["id"], "title": row["title"], "is_read": row["is_read"]} for row in cold.json()]
            self.assertEqual(got, expected_list)
            warm = client.get("/api/notifications?days=3", headers=headers)
            self.assertEqual(warm.json(), cold.json())
            self.assertLessEqual(counted(warm), 1, warm.headers.get("server-timing"))

            unread = client.get("/api/notifications/unread-count?days=3", headers=headers)
            self.assertEqual(unread.status_code, 200, unread.text)
            self.assertGreaterEqual(counted(unread), 1, unread.headers.get("server-timing"))
            self.assertLessEqual(counted(unread), 2, unread.headers.get("server-timing"))
            self.assertEqual(unread.json()["count"], expected_count)
            warm_unread = client.get("/api/notifications/unread-count?days=3", headers=headers)
            self.assertEqual(warm_unread.json()["count"], expected_count)
            self.assertLessEqual(counted(warm_unread), 1, warm_unread.headers.get("server-timing"))

    def test_cached_permissions_and_summaries_refresh_after_writes(self):
        with self._client() as client:
            time.sleep(0.2)
            worker_headers = self._worker_headers()
            admin_headers = self._admin_headers()

            me = client.get("/api/auth/me", headers=worker_headers)
            self.assertEqual(me.status_code, 200, me.text)
            self.assertFalse(me.json()["sales_access"])
            cached_me = client.get("/api/auth/me", headers=worker_headers)
            self.assertEqual(cached_me.json()["sales_access"], False)
            self.assertLessEqual(counted(cached_me), 1, cached_me.headers.get("server-timing"))

            updated = client.put(
                f"/api/admin/employees/{self.worker_id}",
                headers=admin_headers,
                json={"sales_access": True},
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            refreshed = client.get("/api/auth/me", headers=worker_headers)
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertTrue(refreshed.json()["sales_access"])

            role = client.put(
                f"/api/admin/employees/{self.worker_id}",
                headers=admin_headers,
                json={"role": "admin"},
            )
            self.assertEqual(role.status_code, 200, role.text)
            stale = client.get("/api/auth/me", headers=worker_headers)
            self.assertEqual(stale.status_code, 401, stale.text)

            dashboard = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertEqual(dashboard.status_code, 200, dashboard.text)
            before_present = dashboard.json()["workforce"]["present"]
            warm_dashboard = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertEqual(warm_dashboard.json(), dashboard.json())
            self.assertLessEqual(counted(warm_dashboard), 1, warm_dashboard.headers.get("server-timing"))

            worker = self.db.query(User).filter(User.email == self.worker_email).one()
            worker.role = "employee"
            worker.token_version = 0
            worker.sales_access = True
            person = self.db.get(Employee, self.worker_id)
            person.role = "employee"
            self.db.commit()
            clear_auth_cache()
            check_headers = self._worker_headers()
            checked = client.post("/api/employee/attendance/check-in", headers=check_headers)
            self.assertEqual(checked.status_code, 200, checked.text)
            after_checkin = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertEqual(after_checkin.status_code, 200, after_checkin.text)
            self.assertGreaterEqual(counted(after_checkin), 2, after_checkin.headers.get("server-timing"))
            self.assertEqual(after_checkin.json()["workforce"], AttendanceService(self.db).today_summary())
            self.assertGreaterEqual(after_checkin.json()["workforce"]["present"], before_present)

            week_start = week_start_pkt(today_pkt()) + timedelta(days=7)
            days = []
            for offset in range(7):
                current = week_start + timedelta(days=offset)
                working = offset < 5
                days.append(
                    {
                        "work_date": current.isoformat(),
                        "is_working_day": working,
                        "start_time": "09:00" if working else None,
                        "end_time": "17:00" if working else None,
                    }
                )
            employee = self.db.get(Employee, self.worker_id)
            worker = self.db.query(User).filter(User.email == self.worker_email).one()
            submitted = WeeklyScheduleService(self.db).submit(employee, worker, week_start, days)
            self.db.commit()
            cached_again = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertEqual(cached_again.status_code, 200)
            warm_again = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertLessEqual(counted(warm_again), 1, warm_again.headers.get("server-timing"))
            approved = client.post(
                f"/api/hrm/weekly-schedules/{submitted['schedule_id']}/approve",
                headers=admin_headers,
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            after_approve = client.get("/api/admin/dashboard", headers=admin_headers)
            self.assertEqual(after_approve.status_code, 200, after_approve.text)
            self.assertGreaterEqual(counted(after_approve), 2, after_approve.headers.get("server-timing"))
            self.assertEqual(after_approve.json()["workforce"], AttendanceService(self.db).today_summary())
            stats = TaskService(self.db).dashboard_stats()
            self.assertEqual(after_approve.json()["tasks"]["overdue"], stats["overdue"])
            self.assertEqual(after_approve.json()["tasks"]["total_active"], stats["total_active"])


if __name__ == "__main__":
    unittest.main()
