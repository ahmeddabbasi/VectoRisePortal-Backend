import ipaddress
import logging
import os
import threading
from urllib.parse import urlparse

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.core.time import now_utc
from app.database import SessionLocal
from app.models.push_subscription import PushSubscription

logger = logging.getLogger(__name__)

MAX_SUBSCRIPTIONS = 10
_ALLOWED_HOSTS = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
)
_ALLOWED_SUFFIXES = (
    ".push.services.mozilla.com",
    ".notify.windows.com",
)


def validate_push_endpoint(url: str) -> str:
    if not url or len(url) > 2000:
        raise HTTPException(status_code=400, detail="That notification address is not allowed")
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="That notification address is not allowed")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="That notification address is not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast):
        raise HTTPException(status_code=400, detail="That notification address is not allowed")
    allowed = host in _ALLOWED_HOSTS or any(host.endswith(suffix) for suffix in _ALLOWED_SUFFIXES)
    if not allowed:
        raise HTTPException(status_code=400, detail="That notification address is not allowed")
    return url.strip()


def _clean_label(value: str | None, limit: int) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).replace("\n", " ").split())
    text = "".join(char for char in text if char.isprintable())[:limit].strip()
    return text or None


def save_subscription(
    db: Session,
    user_id: int,
    endpoint: str,
    p256dh: str,
    auth: str,
    user_agent: str | None,
    device_label: str | None = None,
    platform: str | None = None,
) -> PushSubscription:
    endpoint = validate_push_endpoint(endpoint)
    if not p256dh or not auth or len(p256dh) > 255 or len(auth) > 255:
        raise HTTPException(status_code=400, detail="That notification registration is incomplete")
    agent = (user_agent or "")[:300] or None
    label = _clean_label(device_label, 80)
    kind = _clean_label(platform, 40)
    if kind not in {None, "ios", "android", "desktop", "other"}:
        kind = "other"
    row = db.query(PushSubscription).filter(PushSubscription.endpoint == endpoint).first()
    if row:
        row.user_id = user_id
        row.p256dh = p256dh
        row.auth = auth
        row.user_agent = agent
        row.device_label = label
        row.platform = kind
        row.active = True
        row.last_used_at = now_utc()
        db.commit()
        return row
    active = (
        db.query(PushSubscription)
        .filter(PushSubscription.user_id == user_id, PushSubscription.active.is_(True))
        .order_by(PushSubscription.created_at.asc())
        .all()
    )
    if len(active) >= MAX_SUBSCRIPTIONS:
        db.delete(active[0])
        db.flush()
    row = PushSubscription(
        user_id=user_id,
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        user_agent=agent,
        device_label=label,
        platform=kind,
        last_used_at=now_utc(),
        active=True,
    )
    db.add(row)
    db.commit()
    return row


def deactivate_subscription(db: Session, user_id: int, endpoint: str) -> None:
    row = (
        db.query(PushSubscription)
        .filter(PushSubscription.user_id == user_id, PushSubscription.endpoint == endpoint)
        .first()
    )
    if row:
        row.active = False
        db.commit()


def deliver(subscription: PushSubscription, payload: str) -> str:
    if not settings.vapid_private_key or not settings.vapid_public_key:
        return "skipped"
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("pywebpush is not installed; push was skipped")
        return "skipped"
    try:
        webpush(
            subscription_info={"endpoint": subscription.endpoint, "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth}},
            data=payload,
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": settings.vapid_subject},
            timeout=5,
        )
        return "ok"
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in {404, 410}:
            return "gone"
        logger.info("Push was not delivered (%s)", status or "error")
        return "retry"
    except Exception:
        logger.info("Push was not delivered")
        return "retry"


def send_to_user(db: Session, user_id: int, payload: dict) -> None:
    import json

    body = json.dumps({
        "title": str(payload.get("title") or "VectoRise")[:80],
        "body": " ".join(str(payload.get("body") or "").split())[:140],
        "url": payload.get("url") if str(payload.get("url") or "").startswith("/") else "/",
        "tag": str(payload.get("tag") or "portal")[:40],
        "icon": "/v-logo.png",
    })
    rows = db.query(PushSubscription).filter(PushSubscription.user_id == user_id, PushSubscription.active.is_(True)).all()
    for row in rows:
        result = "retry"
        for _ in range(3):
            result = deliver(row, body)
            if result != "retry":
                break
        if result == "gone":
            db.delete(row)
        elif result == "ok":
            row.last_used_at = now_utc()
    db.commit()


def queue_push(payload: dict) -> None:
    def _run() -> None:
        db = SessionLocal()
        try:
            send_to_user(db, payload["user_id"], payload)
        except Exception:
            logger.info("Push could not be sent")
            db.rollback()
        finally:
            db.close()

    if os.environ.get("ENVIRONMENT") == "test":
        _run()
        return
    threading.Thread(target=_run, daemon=True).start()
