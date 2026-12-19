from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, aliased

from app.models.chat import ChatConversation, ChatMessage, ChatParticipant
from app.models.employee import Employee
from app.models.user import User
from app.core.time import now_utc
from app.services.notifications import NotificationService


class ChatService:
    def __init__(self, db: Session):
        self.db = db

    def _participant_ids(self, conversation_id: int) -> set[int]:
        rows = self.db.query(ChatParticipant.user_id).filter(ChatParticipant.conversation_id == conversation_id).all()
        return {r[0] for r in rows}

    def _ensure_member(self, conversation_id: int, user_id: int):
        if user_id not in self._participant_ids(conversation_id):
            raise HTTPException(status_code=403, detail="Not a conversation member")

    def list_conversations(self, user_id: int) -> list[dict]:
        mine_msg = aliased(ChatParticipant)
        mine_unread = aliased(ChatParticipant)
        mine = aliased(ChatParticipant)
        member = aliased(ChatParticipant)

        ranked = (
            self.db.query(
                ChatMessage.conversation_id.label("conversation_id"),
                ChatMessage.body.label("body"),
                ChatMessage.created_at.label("created_at"),
                func.row_number()
                .over(
                    partition_by=ChatMessage.conversation_id,
                    order_by=(ChatMessage.created_at.desc(), ChatMessage.id.desc()),
                )
                .label("rn"),
            )
            .join(mine_msg, mine_msg.conversation_id == ChatMessage.conversation_id)
            .filter(mine_msg.user_id == user_id)
            .subquery()
        )
        last_msg = (
            self.db.query(ranked.c.conversation_id, ranked.c.body, ranked.c.created_at)
            .filter(ranked.c.rn == 1)
            .subquery()
        )
        unread = (
            self.db.query(
                ChatMessage.conversation_id.label("conversation_id"),
                func.count(ChatMessage.id).label("unread_count"),
            )
            .join(mine_unread, mine_unread.conversation_id == ChatMessage.conversation_id)
            .filter(
                mine_unread.user_id == user_id,
                ChatMessage.sender_id != user_id,
                ChatMessage.read_at.is_(None),
            )
            .group_by(ChatMessage.conversation_id)
            .subquery()
        )
        rows = (
            self.db.query(
                ChatConversation.id,
                ChatConversation.title,
                ChatConversation.updated_at,
                member.user_id,
                User.email,
                User.role,
                User.employee_id,
                Employee.name,
                last_msg.c.body,
                last_msg.c.created_at,
                unread.c.unread_count,
            )
            .join(mine, (mine.conversation_id == ChatConversation.id) & (mine.user_id == user_id))
            .join(member, member.conversation_id == ChatConversation.id)
            .join(User, User.id == member.user_id)
            .outerjoin(Employee, Employee.id == User.employee_id)
            .outerjoin(last_msg, last_msg.c.conversation_id == ChatConversation.id)
            .outerjoin(unread, unread.c.conversation_id == ChatConversation.id)
            .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc(), member.user_id.asc())
            .all()
        )
        if not rows:
            return []

        grouped: dict[int, dict] = {}
        order: list[int] = []
        for (
            conv_id,
            title,
            _updated_at,
            member_id,
            email,
            role,
            employee_id,
            employee_name,
            last_body,
            last_at,
            unread_count,
        ) in rows:
            bucket = grouped.get(conv_id)
            if bucket is None:
                bucket = {
                    "id": conv_id,
                    "title": title,
                    "participant_ids": set(),
                    "users": {},
                    "employees": {},
                    "members": [],
                    "last_message": last_body,
                    "last_message_at": last_at.isoformat() if last_at else None,
                    "unread_count": int(unread_count or 0),
                }
                grouped[conv_id] = bucket
                order.append(conv_id)
            if member_id in bucket["participant_ids"]:
                continue
            bucket["participant_ids"].add(member_id)
            bucket["users"][member_id] = type("ChatUser", (), {"employee_id": employee_id, "email": email})()
            if employee_id:
                bucket["employees"][employee_id] = employee_name
            name = employee_name if employee_id else email
            bucket["members"].append({"user_id": member_id, "name": name, "role": role})

        result = []
        for conv_id in order:
            bucket = grouped[conv_id]
            result.append(
                {
                    "id": conv_id,
                    "title": bucket["title"]
                    or self._direct_title(bucket["participant_ids"], user_id, bucket["users"], bucket["employees"]),
                    "participants": bucket["members"],
                    "last_message": bucket["last_message"],
                    "last_message_at": bucket["last_message_at"],
                    "unread_count": bucket["unread_count"],
                }
            )
        return result

    def _direct_title(self, participant_ids: set[int], current_user_id: int, users: dict, employees: dict) -> str:
        others = [uid for uid in participant_ids if uid != current_user_id]
        if len(others) == 1:
            u = users.get(others[0])
            if u and u.employee_id:
                return employees.get(u.employee_id, u.email)
            return u.email if u else "Conversation"
        return "Group chat"

    def create_conversation(self, creator: User, participant_user_ids: list[int], title: str | None = None) -> ChatConversation:
        unique_ids = sorted(set(participant_user_ids + [creator.id]))
        if len(unique_ids) < 2 or len(unique_ids) > 8:
            raise HTTPException(status_code=400, detail="Choose between 1 and 7 other people")
        for uid in unique_ids:
            member = self.db.get(User, uid)
            if not member or not member.is_active:
                raise HTTPException(status_code=400, detail="A participant is not available")
        conv = ChatConversation(title=title)
        self.db.add(conv)
        self.db.flush()
        for uid in unique_ids:
            self.db.add(ChatParticipant(conversation_id=conv.id, user_id=uid))
        return conv

    def find_or_create_direct(self, user_a: int, user_b: int) -> ChatConversation:
        if user_a == user_b:
            raise HTTPException(status_code=400, detail="Cannot chat with yourself")
        convs_a = {p.conversation_id for p in self.db.query(ChatParticipant).filter(ChatParticipant.user_id == user_a)}
        convs_b = {p.conversation_id for p in self.db.query(ChatParticipant).filter(ChatParticipant.user_id == user_b)}
        shared = convs_a & convs_b
        for cid in shared:
            participants = self._participant_ids(cid)
            if participants == {user_a, user_b}:
                conv = self.db.get(ChatConversation, cid)
                if conv:
                    return conv
        creator = self.db.get(User, user_a)
        if not creator:
            raise HTTPException(status_code=404, detail="User not found")
        return self.create_conversation(creator, [user_b])

    def list_messages(self, conversation_id: int, user_id: int, limit: int = 100) -> list[dict]:
        self._ensure_member(conversation_id, user_id)
        rows = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.conversation_id == conversation_id)
            .order_by(ChatMessage.created_at.asc())
            .limit(limit)
            .all()
        )
        sender_ids = {m.sender_id for m in rows}
        users = {u.id: u for u in self.db.query(User).filter(User.id.in_(sender_ids)).all()}
        employee_ids = {u.employee_id for u in users.values() if u.employee_id}
        employees = (
            {e.id: e.name for e in self.db.query(Employee).filter(Employee.id.in_(employee_ids)).all()}
            if employee_ids
            else {}
        )
        from app.models.chat_attachment import ChatAttachment

        files = (
            self.db.query(ChatAttachment)
            .filter(ChatAttachment.message_id.in_([m.id for m in rows] or [0]), ChatAttachment.deleted_at.is_(None))
            .all()
        )
        by_message: dict[int, list] = {}
        for item in files:
            by_message.setdefault(item.message_id, []).append(
                {
                    "id": item.id,
                    "name": item.original_name,
                    "size_bytes": item.size_bytes,
                    "content_type": item.content_type,
                    "image": item.content_type.startswith("image/"),
                    "uploaded_at": item.created_at.isoformat(),
                    "download_path": f"/api/media/chat/{item.id}",
                }
            )
        return [
            {
                "id": m.id,
                "sender_id": m.sender_id,
                "sender_name": employees.get(users[m.sender_id].employee_id)
                if m.sender_id in users and users[m.sender_id].employee_id
                else (users[m.sender_id].email if m.sender_id in users else "Unknown"),
                "body": "Message deleted" if m.deleted_at else m.body,
                "created_at": m.created_at.isoformat(),
                "edited": bool(m.edited_at) and not m.deleted_at,
                "deleted": bool(m.deleted_at),
                "version": int(m.version or 1),
                "is_mine": m.sender_id == user_id,
                "attachments": [] if m.deleted_at else by_message.get(m.id, []),
            }
            for m in rows
        ]

    def display_name(self, user: User) -> str:
        if user.employee_id:
            employee = self.db.get(Employee, user.employee_id)
            if employee and employee.name and employee.name.strip():
                return " ".join(employee.name.split())[:80]
        local = (user.email or "Someone").split("@", 1)[0].replace(".", " ").replace("_", " ").strip()
        return " ".join(local.split()).title()[:80] or "Someone"

    def send_message(self, conversation_id: int, sender: User, body: str, has_attachment: bool = False) -> ChatMessage:
        self._ensure_member(conversation_id, sender.id)
        text = (body or "").strip()
        if not text and not has_attachment:
            raise HTTPException(status_code=400, detail="Write a message or attach a file")
        msg = ChatMessage(conversation_id=conversation_id, sender_id=sender.id, body=text or "Sent an attachment")
        self.db.add(msg)
        self.db.flush()
        conv = self.db.get(ChatConversation, conversation_id)
        if conv:
            conv.updated_at = now_utc()
        self._notify_recipients(conversation_id, sender, has_attachment)
        return msg

    def message_payload(self, msg: ChatMessage, viewer_id: int) -> dict:
        return {
            "id": msg.id,
            "sender_id": msg.sender_id,
            "body": "Message deleted" if msg.deleted_at else msg.body,
            "created_at": msg.created_at.isoformat(),
            "edited": bool(msg.edited_at) and not msg.deleted_at,
            "deleted": bool(msg.deleted_at),
            "version": int(msg.version or 1),
            "is_mine": msg.sender_id == viewer_id,
            "attachments": [],
        }

    def _within_window(self, msg: ChatMessage) -> bool:
        from app.services.settings_service import SettingsService

        minutes = SettingsService(self.db).get_int("chat_edit_window_minutes", 15)
        created = msg.created_at
        if created.tzinfo is None:
            from datetime import timezone

            created = created.replace(tzinfo=timezone.utc)
        return (now_utc() - created).total_seconds() <= minutes * 60

    def edit_message(self, message_id: int, user: User, body: str, version: int | None = None) -> ChatMessage:
        from app.services.revisions import bump_version, record_revision

        msg = self.db.get(ChatMessage, message_id)
        if not msg or msg.deleted_at:
            raise HTTPException(status_code=404, detail="Message not found")
        self._ensure_member(msg.conversation_id, user.id)
        if msg.sender_id != user.id:
            raise HTTPException(status_code=403, detail="You can only edit your own message")
        if not self._within_window(msg):
            raise HTTPException(status_code=403, detail="That message can no longer be edited")
        text = (body or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Write a message")
        before = {"body": msg.body}
        bump_version(msg, version)
        msg.body = text
        msg.edited_at = now_utc()
        record_revision(self.db, user, "chat_message", msg.id, msg.version, before, {"body": msg.body})
        return msg

    def delete_message(self, message_id: int, user: User) -> ChatMessage:
        from app.models.enums import UserRole
        from app.services.revisions import record_revision

        msg = self.db.get(ChatMessage, message_id)
        if not msg or msg.deleted_at:
            raise HTTPException(status_code=404, detail="Message not found")
        self._ensure_member(msg.conversation_id, user.id)
        admin = user.role == UserRole.ADMIN or str(user.role) == "admin"
        if msg.sender_id != user.id and not admin:
            raise HTTPException(status_code=403, detail="You can only delete your own message")
        if msg.sender_id == user.id and not admin and not self._within_window(msg):
            raise HTTPException(status_code=403, detail="That message can no longer be deleted")
        before = {"body": msg.body, "deleted": False}
        msg.deleted_at = now_utc()
        msg.version = int(msg.version or 1) + 1
        record_revision(self.db, user, "chat_message", msg.id, msg.version, before, {"body": msg.body, "deleted": True})
        return msg

    def _notify_recipients(self, conversation_id: int, sender: User, has_attachment: bool = False) -> None:
        name = self.display_name(sender)
        title = f"Message from {name}"[:255]
        message = (
            f"{name} sent an attachment. Please open your portal."
            if has_attachment
            else f"You received a message from {name}. Please open your portal."
        )
        notes = NotificationService(self.db)
        for user_id in self._participant_ids(conversation_id):
            if user_id == sender.id:
                continue
            recipient = self.db.get(User, user_id)
            if not recipient or not recipient.is_active:
                continue
            home = "/admin/chat" if recipient.role == "admin" else "/employee/chat"
            notes.create(
                recipient.id,
                title,
                message,
                "message",
                f"{home}?conversation={conversation_id}",
                to_account=True,
            )

    def mark_read(self, conversation_id: int, user_id: int):
        self._ensure_member(conversation_id, user_id)
        (
            self.db.query(ChatMessage)
            .filter(
                ChatMessage.conversation_id == conversation_id,
                ChatMessage.sender_id != user_id,
                ChatMessage.read_at.is_(None),
            )
            .update({ChatMessage.read_at: now_utc()}, synchronize_session=False)
        )

    def mark_all_read(self, user_id: int) -> int:
        conv_ids = [
            row.conversation_id
            for row in self.db.query(ChatParticipant).filter(ChatParticipant.user_id == user_id).all()
        ]
        if not conv_ids:
            return 0
        return (
            self.db.query(ChatMessage)
            .filter(
                ChatMessage.conversation_id.in_(conv_ids),
                ChatMessage.sender_id != user_id,
                ChatMessage.read_at.is_(None),
            )
            .update({ChatMessage.read_at: now_utc()}, synchronize_session=False)
        )

    def resolve_user_id_for_employee(self, employee_id: int) -> int | None:
        user = self.db.query(User).filter(User.employee_id == employee_id).first()
        return user.id if user else None

    def unread_total(self, user_id: int) -> int:
        return int(
            self.db.query(func.count(ChatMessage.id))
            .join(ChatParticipant, ChatParticipant.conversation_id == ChatMessage.conversation_id)
            .filter(
                ChatParticipant.user_id == user_id,
                ChatMessage.sender_id != user_id,
                ChatMessage.read_at.is_(None),
            )
            .scalar()
            or 0
        )
