"""Non-essential writes that should not add a round trip to the request."""

from __future__ import annotations


def persist_last_active(user_id: int) -> None:
    from app.database import SessionLocal
    from app.models.user import User
    from app.services.activity_log import ActivityLogService

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user:
            ActivityLogService(db).touch_last_active(user)
    finally:
        db.close()


def persist_login(user_id: int) -> None:
    from app.database import SessionLocal
    from app.models.user import User
    from app.services.activity_log import ActivityLogService
    from app.services.audit import AuditService

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if not user:
            return
        AuditService(db).log("login", user)
        ActivityLogService(db).login(user)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
