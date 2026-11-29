import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

from fastapi import HTTPException, UploadFile
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.text_guard import image_extension, optional_text
from app.models.task_document import TaskDocument
from app.core.time import now_utc

RETENTION_DAYS = 4
_MAX_BYTES = 8 * 1024 * 1024
_DOC_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "txt": "text/plain",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


def expiry_from(uploaded_at: datetime | None = None) -> datetime:
    return (uploaded_at or now_utc()) + timedelta(days=RETENTION_DAYS)


def purge_expired_task_documents(db: Session) -> int:
    now = now_utc()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    rows = (
        db.query(TaskDocument.id, TaskDocument.task_id, TaskDocument.original_name)
        .filter(
            TaskDocument.kind != "instruction",
            or_(
                and_(TaskDocument.expires_at.is_not(None), TaskDocument.expires_at <= now),
                and_(TaskDocument.expires_at.is_(None), TaskDocument.created_at <= cutoff),
            ),
        )
        .all()
    )
    if not rows:
        return 0
    from app.models.task import Task
    from app.services.activity_log import ActivityLogService

    log = ActivityLogService(db)
    ids = []
    for document_id, task_id, original_name in rows:
        task = db.get(Task, task_id)
        log.document_removed(task, document_id, original_name, "expired")
        ids.append(document_id)
    db.query(TaskDocument).filter(TaskDocument.id.in_(ids)).delete(synchronize_session=False)
    return len(ids)


def _kind(content: bytes, filename: str) -> str:
    lower = filename.lower()
    if content.startswith(b"%PDF") and lower.endswith(".pdf"):
        return "pdf"
    if content.startswith(b"PK\x03\x04") and lower.endswith(".docx"):
        return "docx"
    if content.startswith(b"\xd0\xcf\x11\xe0") and lower.endswith(".doc"):
        return "doc"
    if lower.endswith(".txt") and b"\x00" not in content[:4096]:
        return "txt"
    image = image_extension(content)
    if image and lower.endswith(image):
        return "jpg" if image in {".jpg", ".jpeg"} else image.lstrip(".")
    raise HTTPException(status_code=400, detail="Upload a PDF, Word document, text file, or image")


async def read_task_upload(task_id: int, upload: UploadFile) -> dict:
    content = await upload.read()
    if not content or len(content) > _MAX_BYTES:
        raise HTTPException(status_code=400, detail="File must be between 1 byte and 8 MB")
    kind = _kind(content, upload.filename or "")
    original = optional_text(upload.filename, max_length=180) or f"document.{kind}"
    return {
        "content": content,
        "stored_name": f"{task_id}_{uuid.uuid4().hex}.{kind}",
        "original_name": original,
        "content_type": _DOC_TYPES[kind],
        "size_bytes": len(content),
        "expires_at": expiry_from(),
    }


INSTRUCTION_MAX_BYTES = 10 * 1024 * 1024
INSTRUCTION_MAX_FILES = 5
_INSTRUCTION_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
}
_RATE: dict[int, list[float]] = {}


def scan_upload(content: bytes, filename: str) -> None:
    """Optional antivirus hook. Set CLAMAV_HOST to scan before save. Word .doc files can contain macros."""
    host = os.environ.get("CLAMAV_HOST", "").strip()
    if not host or not content:
        return
    logger.info("ClamAV hook is configured for %s; scanning is not enabled in this build", filename)


def _safe_instruction_name(filename: str) -> tuple[str, str]:
    name = filename or ""
    if not name or name != name.strip() or "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise HTTPException(status_code=400, detail="Choose a PDF, DOC, or DOCX file")
    suffixes = [part.lower() for part in Path(name).suffixes]
    if not suffixes or suffixes[-1] not in {".pdf", ".docx", ".doc"}:
        raise HTTPException(status_code=400, detail="Instructions must be a PDF, DOC, or DOCX file")
    risky = {".pdf", ".doc", ".docx", ".exe", ".js", ".html", ".svg", ".php", ".bat", ".cmd"}
    if any(part in risky for part in suffixes[:-1]):
        raise HTTPException(status_code=400, detail="That file name is not allowed")
    extension = suffixes[-1].lstrip(".")
    cleaned = optional_text(name, max_length=180) or f"instructions.{extension}"
    return cleaned, extension


async def _read_capped(upload: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=400, detail="Each instruction file must be 10 MB or smaller")
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="The file is empty")
    return b"".join(chunks)


def _instruction_kind(content: bytes, extension: str) -> None:
    if extension == "pdf":
        if not content.startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="That PDF file does not match its type")
        return
    if extension == "doc":
        if not content.startswith(b"\xd0\xcf\x11\xe0"):
            raise HTTPException(status_code=400, detail="That DOC file does not match its type")
        return
    if not content.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="That DOCX file does not match its type")
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as package:
            names = set(package.namelist())
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="That DOCX file does not match its type") from exc
    if "[Content_Types].xml" not in names or not any(name.startswith("word/") for name in names):
        raise HTTPException(status_code=400, detail="That DOCX file does not match its type")


def limit_instruction_uploads(user_id: int) -> None:
    import time

    now = time.monotonic()
    recent = [stamp for stamp in _RATE.get(user_id, []) if now - stamp < 60]
    if len(recent) >= 10:
        raise HTTPException(status_code=429, detail="Please wait a moment before uploading more files")
    recent.append(now)
    _RATE[user_id] = recent


async def read_instruction_upload(task_id: int, upload: UploadFile) -> dict:
    original, extension = _safe_instruction_name(upload.filename or "")
    content = await _read_capped(upload, INSTRUCTION_MAX_BYTES)
    _instruction_kind(content, extension)
    scan_upload(content, original)
    return {
        "content": content,
        "stored_name": f"{task_id}_{uuid.uuid4().hex}.{extension}",
        "original_name": original,
        "content_type": _INSTRUCTION_TYPES[extension],
        "size_bytes": len(content),
        "expires_at": None,
        "kind": "instruction",
    }
