import hashlib
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.time import now_utc
from app.database import get_db
from app.models.email_outbox import EmailOutbox, EmailVerification
from app.models.user import User
from app.services.mailer import compose, deliver

router = APIRouter(prefix="/api/account/notification-email", tags=["account"])
_PREFS = {"tasks", "schedules", "attendance", "reviews", "reports", "system"}


class EmailIn(BaseModel):
    email: str


class CodeIn(BaseModel):
    code: str


class PrefsIn(BaseModel):
    categories: list[str]


def _view(user: User) -> dict:
    prefs = (user.notification_prefs or "tasks,schedules,attendance,reviews,reports,system").split(",")
    return {
        "email": user.verified_notification_email,
        "verified": bool(user.notification_email_verified_at and user.verified_notification_email),
        "verified_at": user.notification_email_verified_at.isoformat() if user.notification_email_verified_at else None,
        "categories": [item for item in prefs if item in _PREFS],
    }


@router.get("")
def read_email(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _view(user)


@router.post("/request")
def request_code(payload: EmailIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if "@" not in email or len(email) > 255 or any(char in email for char in " \t\r\n"):
        raise HTTPException(status_code=400, detail="Enter a valid email address")
    since = now_utc() - timedelta(hours=1)
    recent = db.query(EmailVerification).filter(EmailVerification.user_id == user.id, EmailVerification.created_at >= since).count()
    if recent >= 5:
        raise HTTPException(status_code=429, detail="Wait before requesting another code")
    code = f"{secrets.randbelow(1000000):06d}"
    db.add(EmailVerification(
        user_id=user.id,
        email=email,
        code_hash=hashlib.sha256(code.encode()).hexdigest(),
        expires_at=now_utc() + timedelta(minutes=20),
    ))
    db.commit()
    content = compose("there", "Confirm your notification email", f"Your code is {code}. It expires in 20 minutes.", "/admin/settings" if user.role == "admin" else "/employee/profile")
    deliver(email, email.split("@", 1)[0], content)
    return {"sent": True}


@router.post("/confirm")
def confirm_code(payload: CodeIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    code = payload.code.strip()
    digest = hashlib.sha256(code.encode()).hexdigest()
    row = (
        db.query(EmailVerification)
        .filter(EmailVerification.user_id == user.id, EmailVerification.code_hash == digest, EmailVerification.expires_at >= now_utc())
        .order_by(EmailVerification.id.desc())
        .first()
    )
    if not row:
        raise HTTPException(status_code=400, detail="That code is not valid")
    user.verified_notification_email = row.email
    user.notification_email_verified_at = now_utc()
    if not user.notification_prefs:
        user.notification_prefs = "tasks,schedules,attendance,reviews,reports,system"
    db.commit()
    return _view(user)


@router.put("/preferences")
def save_prefs(payload: PrefsIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chosen = [item for item in payload.categories if item in _PREFS]
    user.notification_prefs = ",".join(chosen)
    db.commit()
    return _view(user)


@router.post("/test")
def send_test(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    view = _view(user)
    if not view["verified"] or not user.verified_notification_email:
        raise HTTPException(status_code=400, detail="Verify an email before sending a test")
    content = compose("there", "Test email", "This is a test from your notification settings.", "/admin/settings" if user.role == "admin" else "/employee/profile")
    result = deliver(user.verified_notification_email, user.verified_notification_email.split("@", 1)[0], content)
    db.add(EmailOutbox(
        user_id=user.id,
        recipient=user.verified_notification_email,
        subject="Test email",
        body="This is a test from your notification settings.",
        category="system",
        status="sent" if result == "ok" else "failed",
        dedupe_key=f"test-{user.id}-{now_utc().timestamp()}",
        sent_at=now_utc() if result == "ok" else None,
        last_error=None if result == "ok" else "The email provider did not accept this message",
    ))
    db.commit()
    return {"status": "sent" if result == "ok" else "failed"}


@router.get("/log")
def delivery_log(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can view the email log")
    rows = db.query(EmailOutbox).order_by(EmailOutbox.id.desc()).limit(50).all()
    return [
        {
            "id": row.id,
            "recipient": row.recipient,
            "subject": row.subject,
            "status": row.status,
            "attempts": row.attempts,
            "last_error": row.last_error,
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
        }
        for row in rows
    ]
