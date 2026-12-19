import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session, undefer

from app.config import settings
from app.core.deps import get_current_user
from app.core.text_guard import PROFILE_FILE
from app.database import get_db
from app.models.employee import Employee
from app.models.enums import UserRole
from app.models.task import Task
from app.models.task_document import TaskDocument
from app.models.user import User
from app.services.task_files import purge_expired_task_documents

router = APIRouter(prefix="/api/media", tags=["media"])

_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_TASK_FILE = re.compile(r"^\d+_[0-9a-f]{32}\.(pdf|docx|doc|txt|png|jpg|jpeg|gif|webp)$")
_TASK_TYPES = {
    **_TYPES,
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".txt": "text/plain",
}
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")


@router.get("/profile/{filename}")
def profile_photo(filename: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not PROFILE_FILE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")

    owner_id = int(filename.split("_", 1)[0])
    if user.role != UserRole.ADMIN and user.employee_id != owner_id:
        raise HTTPException(status_code=404, detail="Not found")

    owner = (
        db.query(Employee)
        .options(undefer(Employee.profile_photo))
        .filter(Employee.id == owner_id)
        .first()
    )
    stored_name = (owner.profile_photo_url or "").rsplit("/", 1)[-1] if owner else ""
    if owner and owner.profile_photo and stored_name == filename:
        return Response(
            content=bytes(owner.profile_photo),
            media_type=owner.profile_photo_type or "image/jpeg",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    root = (settings.upload_path / "profile").resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")

    return FileResponse(
        path,
        media_type=_TYPES.get(Path(filename).suffix.lower(), "application/octet-stream"),
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/tasks/{filename}")
def task_document(filename: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not _TASK_FILE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")

    if purge_expired_task_documents(db):
        db.commit()
    doc = (
        db.query(TaskDocument)
        .options(undefer(TaskDocument.content))
        .filter(TaskDocument.stored_name == filename)
        .first()
    )
    if not doc or not doc.content:
        raise HTTPException(status_code=404, detail="Not found")
    task = db.get(Task, doc.task_id)
    from app.services.hierarchy import HierarchyService

    if not task:
        raise HTTPException(status_code=404, detail="Not found")
    hierarchy = HierarchyService(db)
    if doc.task_id != task.id or not hierarchy.can_download_document(user, task):
        raise HTTPException(status_code=403, detail="You cannot view that document")

    download_name = _SAFE_NAME.sub("", doc.original_name).strip() or filename
    return Response(
        content=bytes(doc.content),
        media_type=_TASK_TYPES.get(Path(filename).suffix.lower(), "application/octet-stream"),
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/chat/{attachment_id}")
def chat_attachment(attachment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.chat_files import load_chat_attachment

    row = load_chat_attachment(db, user, attachment_id)
    download_name = _SAFE_NAME.sub("", row.original_name).strip() or row.stored_name
    return Response(
        content=bytes(row.content),
        media_type=row.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
