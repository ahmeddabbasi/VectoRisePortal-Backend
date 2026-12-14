"""One image check for every document upload. Profile photos and CSV imports do not use this list."""

from io import BytesIO

from fastapi import HTTPException
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
DOCUMENT_EXTENSIONS = {"pdf", "doc", "docx", "txt", *IMAGE_EXTENSIONS}

_MAGIC = {
    "jpg": b"\xff\xd8\xff",
    "jpeg": b"\xff\xd8\xff",
    "png": b"\x89PNG\r\n\x1a\n",
    "gif": b"GIF8",
}


def safe_upload_name(filename: str, allowed: set[str]) -> tuple[str, str]:
    name = filename or ""
    if not name or name != name.strip() or "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise HTTPException(status_code=400, detail="Choose a PDF, DOC, DOCX, JPG, or PNG file")
    from pathlib import Path

    suffixes = [part.lower() for part in Path(name).suffixes]
    if not suffixes or suffixes[-1].lstrip(".") not in allowed:
        raise HTTPException(status_code=400, detail="Choose a PDF, DOC, DOCX, JPG, or PNG file")
    risky = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".exe", ".js", ".html", ".php"}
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
