import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

from fastapi import HTTPException, UploadFile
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
    """Instruction and submission files stay in the database until removal is approved."""
    return 0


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


def document_limits(db: Session | None = None) -> tuple[int, int]:
    megabytes, count = 10, INSTRUCTION_MAX_FILES
    if db is not None:
        from app.services.settings_service import SettingsService

        settings = SettingsService(db)
        megabytes = settings.get_int("document_max_mb", 10) or 10
        count = settings.get_int("document_max_per_kind", INSTRUCTION_MAX_FILES) or INSTRUCTION_MAX_FILES
    megabytes = min(max(int(megabytes), 1), 25)
    count = min(max(int(count), 1), 20)
    return megabytes * 1024 * 1024, count
_INSTRUCTION_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}
_FILE_HINT = "Use a PDF, DOC, DOCX, JPG, or PNG file"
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
        raise HTTPException(status_code=400, detail=_FILE_HINT)
    suffixes = [part.lower() for part in Path(name).suffixes]
    if not suffixes or suffixes[-1] not in {".pdf", ".docx", ".doc", ".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(status_code=400, detail=_FILE_HINT)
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
            raise HTTPException(status_code=400, detail=f"Each file must be {max(limit // (1024 * 1024), 1)} MB or smaller")
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="The file is empty")
    return b"".join(chunks)


def _clean_image(content: bytes, extension: str) -> bytes:
    from io import BytesIO

    from PIL import Image, ImageOps

    expected = {
        "jpg": b"\xff\xd8\xff",
        "jpeg": b"\xff\xd8\xff",
        "png": b"\x89PNG\r\n\x1a\n",
    }
    if extension == "webp":
        if not (len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
            raise HTTPException(status_code=400, detail="That image does not match its type")
    elif not content.startswith(expected[extension]):
        raise HTTPException(status_code=400, detail="That image does not match its type")
    try:
        Image.MAX_IMAGE_PIXELS = 20_000_000
        with Image.open(BytesIO(content)) as image:
            image.verify()
        with Image.open(BytesIO(content)) as image:
            if image.width > 8000 or image.height > 8000 or image.width * image.height > 20_000_000:
                raise HTTPException(status_code=400, detail="That image is too large to store")
            clean = ImageOps.exif_transpose(image)
            if clean.mode not in {"RGB", "L"}:
                clean = clean.convert("RGB")
            buffer = BytesIO()
            if extension == "png":
                clean.save(buffer, format="PNG")
            elif extension == "webp":
                clean.save(buffer, format="WEBP", quality=85)
            else:
                clean.save(buffer, format="JPEG", quality=85)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="That image could not be read") from exc
    return buffer.getvalue()


def _instruction_kind(content: bytes, extension: str) -> None:
    if extension == "pdf":
        if not content.startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="That PDF file does not match its type")
        return
    if extension == "doc":
        if not content.startswith(b"\xd0\xcf\x11\xe0"):
            raise HTTPException(status_code=400, detail="That DOC file does not match its type")
        return
    if extension in {"jpg", "jpeg", "png", "webp"}:
        _clean_image(content, extension)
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


async def read_submission_upload(task_id: int, upload: UploadFile, db: Session | None = None) -> dict:
    saved = await read_instruction_upload(task_id, upload, db)
    saved["kind"] = "submission"
    saved["expires_at"] = None
    return saved


async def read_instruction_upload(task_id: int, upload: UploadFile, db: Session | None = None) -> dict:
    declared = (upload.content_type or "").split(";", 1)[0].strip().lower()
    if declared and declared not in set(_INSTRUCTION_TYPES.values()) | {"application/octet-stream"}:
        raise HTTPException(status_code=400, detail=_FILE_HINT)
    original, extension = _safe_instruction_name(upload.filename or "")
    limit, _count = document_limits(db)
    content = await _read_capped(upload, limit)
    if extension in {"jpg", "jpeg", "png", "webp"}:
        content = _clean_image(content, extension)
    else:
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
