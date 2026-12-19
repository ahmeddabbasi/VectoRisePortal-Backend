from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.text_guard import optional_text, require_text
from app.database import get_db
from app.models.user import User
from app.schemas.hrm import AnnouncementOut
from app.services.announcements import AnnouncementService
from app.services.chat import ChatService

router = APIRouter(prefix="/api/chat", tags=["chat"])


class ConversationCreate(BaseModel):
    participant_user_ids: list[int] = Field(min_length=1, max_length=8)
    title: str | None = None

    @field_validator("participant_user_ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        if any(item <= 0 for item in value):
            raise ValueError("Unsupported value")
        return value

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        return optional_text(value, max_length=120, allow_newlines=False)


class DirectChatCreate(BaseModel):
    employee_id: int | None = Field(default=None, gt=0)
    user_id: int | None = Field(default=None, gt=0)


class MessageCreate(BaseModel):
    body: str = ""
    has_attachment: bool = False

    @field_validator("body")
    @classmethod
    def clean_body(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            return ""
        return require_text(text, max_length=4000)


@router.get("/announcements", response_model=list[AnnouncementOut])
def list_announcements(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = AnnouncementService(db).list_all()
    users = {u.id: u.email for u in db.query(User).filter(User.id.in_({r.created_by_user_id for r in rows})).all()}
    return [
        AnnouncementOut(
            id=r.id,
            title=r.title,
            body=r.body,
            created_by_name=users.get(r.created_by_user_id),
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.get("/conversations")
def list_conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/chat/conversations", "")
    if cached is not None:
        return cached
    payload = ChatService(db).list_conversations(user.id)
    store_summary(user.id, "/api/chat/conversations", "", payload)
    return payload


@router.get("/unread-count")
def chat_unread_count(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/chat/unread-count", "")
    if cached is not None:
        return cached
    payload = {"count": ChatService(db).unread_total(user.id)}
    store_summary(user.id, "/api/chat/unread-count", "", payload)
    return payload


@router.post("/read-all")
def mark_all_messages_read(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    updated = ChatService(db).mark_all_read(user.id)
    db.commit()
    return {"status": "ok", "updated": updated}


@router.post("/conversations")
def create_conversation(payload: ConversationCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conv = ChatService(db).create_conversation(user, payload.participant_user_ids, payload.title)
    db.commit()
    return {"id": conv.id, "title": conv.title}


@router.post("/conversations/direct")
def start_direct_chat(payload: DirectChatCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    svc = ChatService(db)
    target_user_id = payload.user_id
    if payload.employee_id:
        target_user_id = svc.resolve_user_id_for_employee(payload.employee_id)
        if not target_user_id:
            raise HTTPException(status_code=404, detail="No user account linked to that employee")
    if not target_user_id:
        raise HTTPException(status_code=400, detail="user_id or employee_id required")
    conv = svc.find_or_create_direct(user.id, target_user_id)
    db.commit()
    return {"id": conv.id}


@router.get("/conversations/{conversation_id}/messages")
def get_messages(conversation_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    svc = ChatService(db)
    messages = svc.list_messages(conversation_id, user.id)
    svc.mark_read(conversation_id, user.id)
    db.commit()
    return messages


@router.post("/conversations/{conversation_id}/messages")
def send_message(conversation_id: int, payload: MessageCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    service = ChatService(db)
    msg = service.send_message(conversation_id, user, payload.body, payload.has_attachment)
    db.commit()
    return service.message_payload(msg, user.id)


@router.post("/messages/{message_id}/attachments")
async def upload_chat_attachment(
    message_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.activity_log import ActivityLogService
    from app.services.chat_files import save_chat_attachment

    row = await save_chat_attachment(db, user, message_id, file)
    ActivityLogService(db).record(
        action_type="chat_attachment_uploaded",
        entity_type="chat_attachment",
        entity_id=row.id,
        actor_id=user.id,
        metadata={"conversation_id": row.conversation_id, "message_id": row.message_id, "size_bytes": row.size_bytes},
    )
    db.commit()
    return {
        "id": row.id,
        "name": row.original_name,
        "size_bytes": row.size_bytes,
        "content_type": row.content_type,
        "uploaded_at": row.created_at.isoformat(),
        "download_path": f"/api/media/chat/{row.id}",
    }


@router.delete("/attachments/{attachment_id}")
def remove_chat_attachment(attachment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.time import now_utc
    from app.models.chat_attachment import ChatAttachment
    from app.models.enums import UserRole
    from app.services.activity_log import ActivityLogService

    if user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Only an admin can remove an attachment")
    row = db.get(ChatAttachment, attachment_id)
    if not row or row.deleted_at:
        raise HTTPException(status_code=404, detail="Not found")
    row.deleted_at = now_utc()
    row.deleted_by_user_id = user.id
    ActivityLogService(db).record(
        action_type="chat_attachment_removed",
        entity_type="chat_attachment",
        entity_id=row.id,
        actor_id=user.id,
        metadata={"conversation_id": row.conversation_id, "message_id": row.message_id},
    )
    db.commit()
    return {"status": "ok"}


class MessageEdit(BaseModel):
    body: str
    version: int | None = None


@router.put("/messages/{message_id}")
def edit_message(message_id: int, payload: MessageEdit, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    service = ChatService(db)
    msg = service.edit_message(message_id, user, payload.body, payload.version)
    db.commit()
    return service.message_payload(msg, user.id)


@router.delete("/messages/{message_id}")
def delete_message(message_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    service = ChatService(db)
    msg = service.delete_message(message_id, user)
    db.commit()
    return service.message_payload(msg, user.id)


@router.get("/messages/{message_id}/history")
def message_history(message_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.enums import UserRole
    from app.services.revisions import list_revisions

    if user.role != UserRole.ADMIN and str(user.role) != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can see message history")
    return list_revisions(db, "chat_message", message_id)


@router.get("/users")
def list_chat_users(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.employee import Employee

    rows = db.query(User).filter(User.is_active.is_(True), User.id != user.id).all()
    employees = {e.id: e.name for e in db.query(Employee).all()}
    return [
        {
            "user_id": u.id,
            "role": u.role,
            "name": employees.get(u.employee_id) if u.employee_id else u.email,
            "employee_id": u.employee_id,
        }
        for u in rows
    ]
