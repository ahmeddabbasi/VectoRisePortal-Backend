"""Company email for a portal notification. Sending never blocks the notification itself."""

import json
import logging
import os
import threading
from html import escape
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy.orm import Session

from app.config import settings
from app.core.time import as_utc, now_utc
from app.database import SessionLocal
from app.models.employee import Employee
from app.models.user import User

logger = logging.getLogger(__name__)

_BREVO_URL = "https://api.brevo.com/v3/smtp/email"


def inbox_path(link: str | None) -> str:
    if link and link.startswith("/") and not link.startswith("//") and "\\" not in link and ":" not in link:
        return link
    return "/employee/notifications"


def portal_url(link: str | None) -> str:
    base = (settings.portal_public_url or "https://portal.vectorise.dev").strip().rstrip("/")
    if not base.startswith("https://") or "\\" in base:
        base = "https://portal.vectorise.dev"
    path = inbox_path(link) if link else ""
    return f"{base}{path}" if path else base


def compose(name: str, title: str, message: str, link: str | None) -> dict:
    who = " ".join((name or "there").split())[:100] or "there"
    heading = " ".join((title or "Notification").split())[:255]
    body = " ".join((message or "").split())[:4000]
    url = portal_url(link)
    subject = f"VectoRise: {heading}"[:140]
    text = f"Hello {who},\n\n{heading}\n{body}\n\nOpen portal\n{url}\n"
    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;background:#f4f8fb;font-family:Segoe UI,Arial,sans-serif;color:#0f1c2e;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f8fb;padding:32px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border:1px solid #cfdce7;border-radius:16px;overflow:hidden;">
        <tr><td style="background:#0f1c2e;padding:28px 32px;">
          <p style="margin:0;color:#ffffff;font-size:13px;letter-spacing:0.16em;text-transform:uppercase;">VectoRise</p>
          <p style="margin:8px 0 0;color:#ffffff;font-size:22px;font-weight:600;line-height:1.3;">Workforce notification</p>
        </td></tr>
        <tr><td style="padding:32px;">
          <p style="margin:0 0 20px;font-size:15px;line-height:1.5;">Hello {escape(who)},</p>
          <p style="margin:0 0 12px;font-size:20px;font-weight:600;line-height:1.35;">{escape(heading)}</p>
          <p style="margin:0 0 28px;font-size:15px;line-height:1.6;">{escape(body)}</p>
          <a href="{escape(url, quote=True)}" style="display:inline-block;background:#0f7ef5;color:#ffffff;text-decoration:none;border-radius:999px;padding:12px 22px;font-weight:600;">Open portal</a>
        </td></tr>
        <tr><td style="padding:0 32px 28px;color:#536788;font-size:12px;line-height:1.5;">VectoRise LLC</td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return {"subject": subject, "text": text, "html": html, "url": url}


def deliver(to_email: str, to_name: str, content: dict) -> str:
    key = (settings.brevo_api_key or "").strip()
    sender = (settings.brevo_sender_email or "").strip()
    if not key or "@" not in sender:
        return "skipped"
    payload = {
        "sender": {"email": sender, "name": (settings.brevo_sender_name or "VectoRise")[:70]},
        "to": [{"email": to_email, "name": (to_name or to_email)[:70]}],
        "subject": content["subject"],
        "htmlContent": content["html"],
        "textContent": content["text"],
    }
    request = Request(
        _BREVO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"accept": "application/json", "content-type": "application/json", "api-key": key},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            if 200 <= response.status < 300:
                return "ok"
            logger.info("Notification email was not accepted (%s)", response.status)
            return "failed"
    except HTTPError as exc:
        logger.info("Notification email was not accepted (%s)", exc.code)
        return "failed"
    except (URLError, TimeoutError, OSError):
        logger.info("Notification email could not be sent")
        return "failed"


def _saved_email(employee: Employee | None) -> str:
    email = ((employee.notification_email if employee else None) or "").strip()
    if employee and "@" in email and len(email) <= 255:
        return email
    return ""


def send_for_user(db: Session, payload: dict) -> str:
    from app.models.email_outbox import EmailOutbox

    user = db.query(User).filter(User.id == payload["user_id"]).first()
    if not user or not user.is_active:
        return "skipped"
    email = (user.verified_notification_email or "").strip()
    if not user.notification_email_verified_at or "@" not in email or len(email) > 255:
        return "skipped"
    category = _email_category(str(payload.get("category") or "system"))
    prefs = set((user.notification_prefs or "tasks,schedules,attendance,reviews,reports,system").split(","))
    if category not in prefs:
        return "skipped"
    key = str(payload.get("dedupe_key") or "")
    if key and db.query(EmailOutbox).filter(EmailOutbox.dedupe_key == key).first():
        return "duplicate"
    employee = db.query(Employee).filter(Employee.id == user.employee_id).first() if user.employee_id else None
    name = (employee.name if employee and employee.name else "") or email.split("@", 1)[0]
    row = EmailOutbox(
        user_id=user.id,
        recipient=email,
        subject=str(payload.get("title") or "VectoRise")[:200],
        body=str(payload.get("message") or "")[:2000],
        category=category,
        link=payload.get("link"),
        status="pending",
        dedupe_key=key or f"user-{user.id}",
    )
    db.add(row)
    db.commit()
    process_outbox(db)
    return "ok" if row.status == "sent" else row.status


def _email_category(value: str) -> str:
    mapping = {
        "task": "tasks",
        "schedule": "schedules",
        "attendance": "attendance",
        "review": "reviews",
        "report": "reports",
        "message": "system",
        "system": "system",
    }
    return mapping.get(value, "system" if value not in mapping.values() else value)


def process_outbox(db: Session) -> int:
    from datetime import timedelta

    from app.models.email_outbox import EmailOutbox

    now = now_utc()
    sent = 0
    pending = (
        db.query(EmailOutbox)
        .filter(EmailOutbox.status == "pending", EmailOutbox.attempts < 5)
        .order_by(EmailOutbox.created_at)
        .limit(50)
        .all()
    )
    by_user: dict[int, list] = {}
    for row in pending:
        by_user.setdefault(row.user_id, []).append(row)
    for rows in by_user.values():
        oldest = rows[0].created_at
        if len(rows) > 1 and oldest and as_utc(oldest) > now - timedelta(minutes=10):
            continue
        hour_ago = now - timedelta(hours=1)
        recent = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.user_id == rows[0].user_id, EmailOutbox.status == "sent", EmailOutbox.sent_at >= hour_ago)
            .count()
        )
        if recent >= 10:
            rows[0].last_error = "Hourly email cap"
            continue
        user = db.query(User).filter(User.id == rows[0].user_id).first()
        employee = db.query(Employee).filter(Employee.id == user.employee_id).first() if user and user.employee_id else None
        name = (employee.name if employee and employee.name else "") or rows[0].recipient.split("@", 1)[0]
        if len(rows) == 1:
            title = rows[0].subject
            message = rows[0].body
            link = rows[0].link
            chosen = rows
        else:
            title = f"{len(rows)} portal updates"
            message = " ".join(row.subject for row in rows[:8])
            link = "/notifications"
            chosen = rows
        content = compose(name, title, message, link)
        result = deliver(rows[0].recipient, name, content)
        for row in chosen:
            row.attempts += 1
            if result == "ok":
                row.status = "sent"
                row.sent_at = now
                row.last_error = None
                sent += 1
            else:
                row.status = "pending" if row.attempts < 5 else "failed"
                row.last_error = "The email provider did not accept this message"
        db.commit()
    return sent


def queue_notification_email(payload: dict) -> None:
    if os.environ.get("ENVIRONMENT") == "test" or not (settings.brevo_api_key or "").strip():
        return

    def _run() -> None:
        db = SessionLocal()
        try:
            send_for_user(db, payload)
        except Exception:
            logger.info("Notification email could not be sent")
            db.rollback()
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True).start()
