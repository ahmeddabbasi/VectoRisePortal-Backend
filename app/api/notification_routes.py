from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.hrm import NotificationOut
from app.services.notifications import NotificationService

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("", response_model=list[NotificationOut])
def list_notifications(request: Request, days: int = 3, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/notifications", request.url.query)
    if cached is not None:
        return cached
    payload = [
        NotificationOut.model_validate(row).model_dump(mode="json")
        for row in NotificationService(db).list_for_user(user.id, days=days)
    ]
    store_summary(user.id, "/api/notifications", request.url.query, payload)
    return payload


@router.get("/unread-count")
def notification_unread_count(request: Request, days: int = 3, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/notifications/unread-count", request.url.query)
    if cached is not None:
        return cached
    payload = {"count": NotificationService(db).unread_count(user.id, days=days)}
    store_summary(user.id, "/api/notifications/unread-count", request.url.query, payload)
    return payload


@router.post("/read-all")
def mark_all_notifications_read(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    updated = NotificationService(db).mark_all_read(user.id)
    db.commit()
    return {"status": "ok", "updated": updated}


@router.post("/{notification_id}/read")
def mark_notification_read(notification_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    NotificationService(db).mark_read(notification_id, user.id)
    db.commit()
    return {"status": "ok"}
