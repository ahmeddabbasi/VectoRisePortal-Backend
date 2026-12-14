from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.notification import Notification
from app.models.user import User
from app.core.time import now_utc


class NotificationService:
    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        user_id: int,
        title: str,
        message: str,
        notification_type: str = "system",
        link: str | None = None,
        to_account: bool = False,
    ):
        note = Notification(
            user_id=user_id,
            notification_type=notification_type,
            title=title,
            message=message,
            link=link,
        )
        self.db.add(note)
        self._queue_push(user_id, title, message, notification_type, link)
        self._queue_email(user_id, title, message, link, to_account, notification_type)
        return note

    def _queue_push(self, user_id: int, title: str, message: str, notification_type: str, link: str | None) -> None:
        from sqlalchemy import event

        from app.services.push import queue_push

        url = link if link and link.startswith("/") and "\\" not in link else "/"
        payload = {
            "user_id": user_id,
            "title": title,
            "body": message,
            "url": url,
            "tag": notification_type or "portal",
        }
        pending = self.db.info.setdefault("push_pending", [])
        pending.append(payload)
        if self.db.info.get("push_hook"):
            return
        self.db.info["push_hook"] = True

        @event.listens_for(self.db, "after_commit", once=True)
        def _after(session):
            items = list(session.info.pop("push_pending", []))
            session.info["push_hook"] = False
            for item in items:
                queue_push(item)

    def _queue_email(self, user_id: int, title: str, message: str, link: str | None, to_account: bool = False, notification_type: str = "system") -> None:
        from uuid import uuid4

        from sqlalchemy import event

        from app.services.mailer import queue_notification_email

        pending = self.db.info.setdefault("email_pending", [])
        pending.append({
            "user_id": user_id,
            "title": title,
            "message": message,
            "link": link,
            "to_account": to_account,
            "category": notification_type,
            "dedupe_key": uuid4().hex,
        })
        if self.db.info.get("email_hook"):
            return
        self.db.info["email_hook"] = True

        @event.listens_for(self.db, "after_commit", once=True)
        def _after(session):
            items = list(session.info.pop("email_pending", []))
            session.info["email_hook"] = False
            for item in items:
                queue_notification_email(item)

    def list_for_user(self, user_id: int, unread_only: bool = False, limit: int = 50, days: int | None = None):
        q = self.db.query(Notification).filter(Notification.user_id == user_id)
        if days:
            cutoff = now_utc() - timedelta(days=days)
            q = q.filter(Notification.created_at >= cutoff)
        if unread_only:
            q = q.filter(Notification.is_read.is_(False))
        return q.order_by(Notification.created_at.desc()).limit(limit).all()

    def unread_count(self, user_id: int, days: int | None = 3) -> int:
        q = self.db.query(func.count(Notification.id)).filter(
            Notification.user_id == user_id,
            Notification.is_read.is_(False),
        )
        if days:
            cutoff = now_utc() - timedelta(days=days)
            q = q.filter(Notification.created_at >= cutoff)
        return int(q.scalar() or 0)

    def mark_read(self, notification_id: int, user_id: int):
        note = (
            self.db.query(Notification)
            .filter(Notification.id == notification_id, Notification.user_id == user_id)
            .first()
        )
        if note:
            note.is_read = True
        return note

    def mark_all_read(self, user_id: int) -> int:
        return (
            self.db.query(Notification)
            .filter(Notification.user_id == user_id, Notification.is_read.is_(False))
            .update({Notification.is_read: True}, synchronize_session=False)
        )

    def notify_admins(self, title: str, message: str, notification_type: str = "system", link: str | None = None):
        admins = self.db.query(User).filter(User.role == "admin", User.is_active.is_(True)).all()
        for admin in admins:
            self.create(admin.id, title, message, notification_type, link)

    def notify_employee(self, employee_id: int, title: str, message: str, notification_type: str = "system", link: str | None = None):
        user = self.db.query(User).filter(User.employee_id == employee_id).first()
        if user:
            self.create(user.id, title, message, notification_type, link)
