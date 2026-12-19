"""Chat attachments. Bytes stay in the database so a redeploy does not remove them."""

import time
import uuid

from fastapi import HTTPException, UploadFile
from sqlalchemy.orm import Session, undefer

from app.core.time import now_utc
from app.core.uploads import CHAT_TYPES, read_capped_upload, validate_chat_file
from app.models.chat import ChatMessage
from app.models.chat_attachment import ChatAttachment
from app.models.user import User
from app.services.chat import ChatService
from app.services.settings_service import SettingsService
from app.services.task_files import scan_upload

_RATE: dict[int, list[float]] = {}


def chat_limits(db: Session) -> tuple[int, int, int]:
    settings = SettingsService(db)
    megabytes = min(max(settings.get_int("chat_file_max_mb", 10) or 10, 1), 25)
    count = min(max(settings.get_int("chat_files_per_message", 5) or 5, 1), 10)
    rate = min(max(settings.get_int("chat_uploads_per_minute", 20) or 20, 1), 60)
    return megabytes * 1024 * 1024, count, rate


def _limit_rate(user_id: int, rate: int) -> None:
    now = time.monotonic()
    recent = [stamp for stamp in _RATE.get(user_id, []) if now - stamp < 60]
    if len(recent) >= rate:
        raise HTTPException(status_code=429, detail="Please wait a moment before uploading more files")
    recent.append(now)
    _RATE[user_id] = recent


async def save_chat_attachment(db: Session, user: User, message_id: int, upload: UploadFile) -> ChatAttachment:
    message = db.get(ChatMessage, message_id)
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")
    ChatService(db)._ensure_member(message.conversation_id, user.id)
    if message.sender_id != user.id:
        raise HTTPException(status_code=403, detail="You can only attach files to your own message")
    limit, max_files, rate = chat_limits(db)
    existing = (
        db.query(ChatAttachment)
        .filter(ChatAttachment.message_id == message.id, ChatAttachment.deleted_at.is_(None))
        .count()
    )
    if existing >= max_files:
        raise HTTPException(status_code=400, detail=f"A message can have up to {max_files} files")
    _limit_rate(user.id, rate)
    content = await read_capped_upload(upload, limit)
    original, extension, stored = validate_chat_file(upload.filename or "", upload.content_type or "", content)
    scan_upload(stored, original)
    row = ChatAttachment(
        conversation_id=message.conversation_id,
        message_id=message.id,
        uploaded_by_user_id=user.id,
        original_name=original[:180],
        stored_name=f"{uuid.uuid4().hex}.{extension}",
        content_type=CHAT_TYPES[extension],
        size_bytes=len(stored),
        content=stored,
        created_at=now_utc(),
    )
    db.add(row)
    db.flush()
    return row


def load_chat_attachment(db: Session, user: User, attachment_id: int) -> ChatAttachment:
    row = (
        db.query(ChatAttachment)
        .options(undefer(ChatAttachment.content))
        .filter(ChatAttachment.id == attachment_id)
        .first()
    )
    if not row or row.deleted_at or not row.content:
        raise HTTPException(status_code=404, detail="Not found")
    message = db.get(ChatMessage, row.message_id)
    if not message or message.conversation_id != row.conversation_id:
        raise HTTPException(status_code=404, detail="Not found")
    ChatService(db)._ensure_member(row.conversation_id, user.id)
    return row
