"""Profile photos are stored on the employee row so a restart does not drop them."""

import io
import uuid
from pathlib import Path

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.orm import Session, undefer

from app.config import settings
from app.core.text_guard import image_extension
from app.models.employee import Employee

_MAX_EDGE = 512


def normalize_portrait(content: bytes) -> bytes:
    if not content or not image_extension(content):
        raise HTTPException(status_code=400, detail="Only JPG, PNG, GIF, and WebP images are allowed")
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"File exceeds {settings.max_upload_mb}MB limit")
    try:
        with Image.open(io.BytesIO(content)) as source:
            source.load()
            image = ImageOps.exif_transpose(source)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=400, detail="That image could not be read") from exc
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    else:
        image = image.convert("RGB")
    image.thumbnail((_MAX_EDGE, _MAX_EDGE), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=85, optimize=True)
    return output.getvalue()


def save_portrait(employee: Employee, content: bytes) -> str:
    jpeg = normalize_portrait(content)
    filename = f"{employee.id}_{uuid.uuid4().hex}.jpg"
    employee.profile_photo = jpeg
    employee.profile_photo_type = "image/jpeg"
    employee.profile_photo_url = f"/api/media/profile/{filename}"
    dest = Path(settings.upload_path) / "profile" / filename
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(jpeg)
    except OSError:
        pass
    return employee.profile_photo_url


def portrait_bytes(db: Session, employee_id: int) -> bytes | None:
    row = (
        db.query(Employee)
        .options(undefer(Employee.profile_photo))
        .filter(Employee.id == employee_id)
        .first()
    )
    if not row or not row.profile_photo:
        return None
    return bytes(row.profile_photo)
