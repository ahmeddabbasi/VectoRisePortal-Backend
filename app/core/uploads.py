"""One image check for every document upload. Profile photos and CSV imports do not use this list."""

from io import BytesIO

from fastapi import HTTPException
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
DOCUMENT_EXTENSIONS = {"pdf", "doc", "docx", "txt", *IMAGE_EXTENSIONS}
CHAT_EXTENSIONS = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "jpg", "jpeg", "png"}
CHAT_TYPES = {
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain",
    "csv": "text/csv",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
}
_OOXML_FOLDER = {"docx": "word/", "xlsx": "xl/", "pptx": "ppt/"}
_BLOCKED_SUFFIXES = {
    ".exe", ".dll", ".bat", ".cmd", ".com", ".msi", ".js", ".mjs", ".html", ".htm", ".svg",
    ".zip", ".rar", ".7z", ".gz", ".tar", ".docm", ".xlsm", ".pptm", ".php", ".sh", ".ps1",
}

_MAGIC = {
    "jpg": b"\xff\xd8\xff",
    "jpeg": b"\xff\xd8\xff",
    "png": b"\x89PNG\r\n\x1a\n",
    "gif": b"GIF8",
}


def safe_upload_name(filename: str, allowed: set[str], hint: str = "Choose a PDF, DOC, DOCX, JPG, or PNG file") -> tuple[str, str]:
    name = filename or ""
    if not name or name != name.strip() or "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise HTTPException(status_code=400, detail=hint)
    from pathlib import Path

    suffixes = [part.lower() for part in Path(name).suffixes]
    if not suffixes or suffixes[-1].lstrip(".") not in allowed:
        raise HTTPException(status_code=400, detail=hint)
    risky = {
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt",
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".exe", ".js", ".html", ".php",
        ".zip", ".docm", ".xlsm", ".pptm",
    }
    if any(part in risky for part in suffixes[:-1]):
        raise HTTPException(status_code=400, detail="That file name is not allowed")
    extension = suffixes[-1].lstrip(".")
    return name, extension


def clean_stored_image(content: bytes, extension: str) -> bytes:
    if extension == "webp":
        if not (len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
            raise HTTPException(status_code=400, detail="That image does not match its type")
    elif extension == "gif":
        if not content.startswith(b"GIF8"):
            raise HTTPException(status_code=400, detail="That image does not match its type")
    elif not content.startswith(_MAGIC[extension]):
        raise HTTPException(status_code=400, detail="That image does not match its type")
    if extension == "svg" or content.lstrip().lower().startswith(b"<svg") or b"<svg" in content[:200].lower():
        raise HTTPException(status_code=400, detail="That image is not allowed")
    try:
        Image.MAX_IMAGE_PIXELS = 20_000_000
        with Image.open(BytesIO(content)) as image:
            image.verify()
        with Image.open(BytesIO(content)) as image:
            if image.width > 8000 or image.height > 8000 or image.width * image.height > 20_000_000:
                raise HTTPException(status_code=400, detail="That image is too large to store")
            clean = ImageOps.exif_transpose(image)
            if extension == "gif":
                clean.seek(0)
            if clean.mode not in {"RGB", "L"}:
                clean = clean.convert("RGB")
            buffer = BytesIO()
            if extension == "png":
                clean.save(buffer, format="PNG")
            elif extension == "webp":
                clean.save(buffer, format="WEBP", quality=85)
            elif extension == "gif":
                clean.save(buffer, format="GIF")
            else:
                clean.save(buffer, format="JPEG", quality=85)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="That image could not be read") from exc
    return buffer.getvalue()


def _reject(detail: str) -> None:
    raise HTTPException(status_code=400, detail=detail)


def _looks_like_markup(content: bytes) -> bool:
    head = content[:400].lstrip().lower()
    return head.startswith(b"<svg") or head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<svg" in head


def _check_ooxml(content: bytes, extension: str) -> None:
    import io
    import zipfile

    if not content.startswith(b"PK\x03\x04"):
        _reject("That file does not match its type")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as package:
            names = package.namelist()
    except zipfile.BadZipFile:
        _reject("That file does not match its type")
    lowered = [name.replace("\\", "/").lower() for name in names]
    if "[content_types].xml" not in lowered or not any(name.startswith(_OOXML_FOLDER[extension]) for name in lowered):
        _reject("That file does not match its type")
    if any(name.endswith("vbaproject.bin") or "/macrosheets/" in name or name.endswith(".bin") and "vba" in name for name in lowered):
        _reject("Macro-enabled files are not allowed")
    if any(name.endswith((".exe", ".js", ".html", ".svg", ".bat")) for name in lowered):
        _reject("That file contains a blocked embedded object")


def _check_ole(content: bytes) -> None:
    if not content.startswith(b"\xd0\xcf\x11\xe0"):
        _reject("That file does not match its type")
    if b"_VBA_PROJECT" in content or b"vbaProject" in content:
        _reject("Macro-enabled files are not allowed")


def validate_chat_file(filename: str, declared_type: str, content: bytes) -> tuple[str, str, bytes]:
    """Return cleaned name, extension, and stored bytes for one chat attachment."""
    original, extension = safe_upload_name(
        filename,
        CHAT_EXTENSIONS,
        "Choose a PDF, Word, Excel, PowerPoint, text, CSV, JPG, or PNG file",
    )
    if not content:
        _reject("The file is empty")
    if content.startswith(b"MZ") or _looks_like_markup(content):
        _reject("That file type is not allowed")
    declared = (declared_type or "").split(";", 1)[0].strip().lower()
    allowed_mimes = {CHAT_TYPES[extension], "application/octet-stream", ""}
    if extension == "csv":
        allowed_mimes |= {"text/plain", "application/csv", "application/vnd.ms-excel"}
    if extension in {"jpg", "jpeg"}:
        allowed_mimes.add("image/jpg")
    if declared not in allowed_mimes:
        _reject("That file does not match its type")
    stored = content
    if extension in {"jpg", "jpeg", "png"}:
        stored = clean_stored_image(content, extension)
    elif extension == "pdf":
        if not content.startswith(b"%PDF-"):
            _reject("That file does not match its type")
    elif extension in _OOXML_FOLDER:
        _check_ooxml(content, extension)
    elif extension in {"doc", "xls", "ppt"}:
        _check_ole(content)
    elif extension in {"txt", "csv"}:
        if b"\x00" in content[:8192]:
            _reject("That file does not match its type")
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            _reject("That text file could not be read")
    else:
        _reject("That file type is not allowed")
    return original, extension, stored


async def read_capped_upload(upload, limit: int) -> bytes:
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
