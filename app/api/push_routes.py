import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import get_current_user
from app.core.time import as_utc_iso, now_utc
from app.database import get_db
from app.models.push_subscription import PushSubscription
from app.models.user import User
from app.services import push as push_service
from app.services.push import deactivate_subscription, save_subscription
from app.services.settings_service import SettingsService

router = APIRouter(prefix="/api/push", tags=["push"])


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=1, max_length=255)
    auth: str = Field(min_length=1, max_length=255)


class PushSubscribe(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2000)
    keys: PushKeys
    device_label: str | None = Field(default=None, max_length=80)
    platform: str | None = Field(default=None, max_length=40)


class PushUnsubscribe(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2000)


@router.get("/install-policy")
def install_policy(db: Session = Depends(get_db)):
    return {"require_home_screen": SettingsService(db).get_bool("ios_require_home_screen", False)}


@router.get("/public-key")
def public_key(user: User = Depends(get_current_user)):
    if not settings.vapid_public_key:
        raise HTTPException(status_code=503, detail="Notifications are not available right now")
    return {"public_key": settings.vapid_public_key}


@router.post("/subscribe")
def subscribe(data: PushSubscribe, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not settings.vapid_public_key or not settings.vapid_private_key:
        raise HTTPException(status_code=503, detail="Notifications are not available right now")
    save_subscription(
        db,
        user.id,
        data.endpoint,
        data.keys.p256dh,
        data.keys.auth,
        request.headers.get("user-agent"),
        data.device_label,
        data.platform,
    )
    return {"status": "subscribed"}


@router.get("/subscriptions")
def subscriptions(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (
        db.query(PushSubscription)
        .filter(PushSubscription.user_id == user.id, PushSubscription.active.is_(True))
        .order_by(PushSubscription.last_used_at.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "device_label": row.device_label,
            "platform": row.platform,
            "last_used_at": as_utc_iso(row.last_used_at),
            "endpoint": row.endpoint,
        }
        for row in rows
    ]


@router.post("/unsubscribe")
def unsubscribe(data: PushUnsubscribe, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    deactivate_subscription(db, user.id, data.endpoint)
    return {"status": "unsubscribed"}


@router.post("/test")
def test_notification(data: PushUnsubscribe, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = (
        db.query(PushSubscription)
        .filter(PushSubscription.user_id == user.id, PushSubscription.endpoint == data.endpoint, PushSubscription.active.is_(True))
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Notifications are not on for this device")
    result = push_service.deliver(row, json.dumps({
        "title": "VectoRise",
        "body": "Notifications are on for this device.",
        "url": "/",
        "tag": "test",
    }))
    if result != "ok":
        raise HTTPException(status_code=503, detail="The test notification could not be sent")
    row.last_used_at = now_utc()
    db.commit()
    return {"status": "sent"}
