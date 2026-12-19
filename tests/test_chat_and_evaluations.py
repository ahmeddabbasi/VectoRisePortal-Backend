import io
import os
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path

_db = Path(tempfile.gettempdir()) / "vectorise-chat-eval-tests.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_db.as_posix()}"
os.environ["SEED_DATABASE"] = "false"
os.environ["ENABLE_SYNC_SCHEDULER"] = "false"
os.environ["ENVIRONMENT"] = "test"

from fastapi import HTTPException
from PIL import Image

from app.core.uploads import validate_chat_file
from app.database import Base, SessionLocal, engine
from app.models.employee import Employee
from app.models.hr_evaluation import HREvaluation
from app.models.notification import Notification
from app.models.user import User
from app.schemas.hrm import HREvaluationIn, HREvaluationUpdate
from app.services.auth import hash_password
from app.services.evaluations import create_evaluation, evaluation_view, history, mark_viewed, update_evaluation
import app.models  # noqa: F401


def _jpeg(with_exif: bool = False) -> bytes:
    image = Image.new("RGB", (12, 12), "red")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _png() -> bytes:
    image = Image.new("RGB", (12, 12), "blue")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _ooxml(folder: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", "<Types></Types>")
        package.writestr(f"{folder}document.xml", "<xml />")
    return buffer.getvalue()


class ChatFileTests(unittest.TestCase):
    def test_allowed_types_are_accepted(self):
        samples = {
            "note.pdf": (b"%PDF-1.4\n%", "application/pdf"),
            "note.doc": (b"\xd0\xcf\x11\xe0" + b"\x00" * 20, "application/msword"),
            "note.docx": (_ooxml("word/"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "sheet.xls": (b"\xd0\xcf\x11\xe0" + b"\x00" * 20, "application/vnd.ms-excel"),
            "sheet.xlsx": (_ooxml("xl/"), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            "deck.ppt": (b"\xd0\xcf\x11\xe0" + b"\x00" * 20, "application/vnd.ms-powerpoint"),
            "deck.pptx": (_ooxml("ppt/"), "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
            "note.txt": (b"hello", "text/plain"),
            "note.csv": (b"name,score\nAda,90\n", "text/csv"),
            "photo.jpg": (_jpeg(), "image/jpeg"),
            "photo.png": (_png(), "image/png"),
        }
        for name, (content, mime) in samples.items():
            original, extension, stored = validate_chat_file(name, mime, content)
            self.assertEqual(original, name)
            self.assertTrue(stored)

    def test_spoofed_svg_exe_macro_and_paths_are_rejected(self):
        with self.assertRaises(HTTPException):
            validate_chat_file("photo.png", "image/png", b"%PDF-1.4")
        with self.assertRaises(HTTPException):
            validate_chat_file("draw.svg", "image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        with self.assertRaises(HTTPException):
            validate_chat_file("run.exe", "application/octet-stream", b"MZ" + b"\x00" * 10)
        macro = io.BytesIO()
        with zipfile.ZipFile(macro, "w") as package:
            package.writestr("[Content_Types].xml", "<Types></Types>")
            package.writestr("word/document.xml", "<xml />")
            package.writestr("word/vbaProject.bin", b"macro")
        with self.assertRaises(HTTPException):
            validate_chat_file("note.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", macro.getvalue())
        with self.assertRaises(HTTPException):
            validate_chat_file("../secret.pdf", "application/pdf", b"%PDF-1.4")
        with self.assertRaises(HTTPException):
            validate_chat_file("note.pdf.exe", "application/pdf", b"%PDF-1.4")
        with self.assertRaises(HTTPException):
            validate_chat_file("photo.jpg", "image/jpeg", b"\xff\xd8\xff" + b"nope")
        huge = Image.new("RGB", (9000, 10), "white")
        buffer = io.BytesIO()
        huge.save(buffer, format="PNG")
        with self.assertRaises(HTTPException):
            validate_chat_file("wide.png", "image/png", buffer.getvalue())

    def test_a_non_participant_cannot_open_an_attachment(self):
        from app.models.chat import ChatConversation, ChatMessage, ChatParticipant
        from app.models.chat_attachment import ChatAttachment
        from app.services.chat_files import load_chat_attachment

        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        owner = User(email="owner.chat@example.com", hashed_password=hash_password("secret123"), role="employee", is_active=True)
        stranger = User(email="stranger.chat@example.com", hashed_password=hash_password("secret123"), role="employee", is_active=True)
        db.add_all([owner, stranger])
        db.flush()
        conversation = ChatConversation(title="Private")
        db.add(conversation)
        db.flush()
        db.add(ChatParticipant(conversation_id=conversation.id, user_id=owner.id))
        message = ChatMessage(conversation_id=conversation.id, sender_id=owner.id, body="Sent an attachment")
        db.add(message)
        db.flush()
        attachment = ChatAttachment(
            conversation_id=conversation.id,
            message_id=message.id,
            uploaded_by_user_id=owner.id,
            original_name="note.pdf",
            stored_name="abc.pdf",
            content_type="application/pdf",
            size_bytes=8,
            content=b"%PDF-1.4",
        )
        db.add(attachment)
        db.commit()
        with self.assertRaises(HTTPException) as caught:
            load_chat_attachment(db, stranger, attachment.id)
        self.assertEqual(caught.exception.status_code, 403)
        loaded = load_chat_attachment(db, owner, attachment.id)
        self.assertEqual(loaded.id, attachment.id)
        db.close()

    def test_jpeg_is_rewritten_without_gps_text(self):
        stored = validate_chat_file("photo.jpg", "image/jpeg", _jpeg())[2]
        self.assertTrue(stored.startswith(b"\xff\xd8\xff"))
        self.assertNotIn(b"GPS", stored)


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.employee = Employee(name="Ada", email="ada.eval@example.com", role="employee", status="active")
        self.other = Employee(name="Ben", email="ben.eval@example.com", role="employee", status="active")
        self.db.add_all([self.employee, self.other])
        self.db.flush()
        self.user = User(email="ada.eval@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.employee.id, is_active=True)
        self.admin = User(email="admin.eval@example.com", hashed_password=hash_password("secret123"), role="admin", is_active=True)
        self.db.add_all([self.user, self.admin])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _payload(self, **extra):
        data = dict(employee_id=self.employee.id, period_start=date(2026, 12, 1), period_end=date(2026, 12, 15), score=80, comments="Clear work", private_notes="Internal only")
        data.update(extra)
        return HREvaluationIn(**data)

    def test_employee_is_notified_once_and_private_notes_stay_hidden(self):
        row = create_evaluation(self.db, self.admin, self._payload())
        self.db.commit()
        notes = self.db.query(Notification).filter(Notification.user_id == self.user.id).all()
        self.assertEqual(len(notes), 1)
        self.assertIn("performance evaluation", notes[0].message)
        self.assertNotIn("80", notes[0].message)
        self.assertNotIn("Clear work", notes[0].message)
        view = evaluation_view(self.db, row, private=False)
        self.assertNotIn("private_notes", view)
        self.assertEqual(view["comments"], "Clear work")
        admin_view = evaluation_view(self.db, row, private=True)
        self.assertEqual(admin_view["private_notes"], "Internal only")

    def test_view_records_seen_and_history_is_newest_first(self):
        first = create_evaluation(self.db, self.admin, self._payload(score=70))
        second = create_evaluation(self.db, self.admin, self._payload(score=90, comments="Stronger"))
        self.db.commit()
        mark_viewed(self.db, self.user, second.id)
        self.db.commit()
        self.assertIsNotNone(self.db.get(HREvaluation, second.id).viewed_at)
        rows = history(self.db, self.employee.id, private=False)
        self.assertEqual(rows[0]["id"], second.id)
        self.assertEqual(rows[0]["change"], 20)
        other = User(email="ben.eval@example.com", hashed_password=hash_password("secret123"), role="employee", employee_id=self.other.id, is_active=True)
        self.db.add(other)
        self.db.commit()
        with self.assertRaises(HTTPException) as caught:
            mark_viewed(self.db, other, first.id)
        self.assertEqual(caught.exception.status_code, 403)

    def test_edit_keeps_a_revision_and_renotifies_only_when_score_or_comments_change(self):
        row = create_evaluation(self.db, self.admin, self._payload())
        self.db.commit()
        update_evaluation(self.db, self.admin, row.id, HREvaluationUpdate(evidence="Corrected a typo"))
        self.db.commit()
        self.assertEqual(self.db.query(Notification).filter(Notification.user_id == self.user.id).count(), 1)
        update_evaluation(self.db, self.admin, row.id, HREvaluationUpdate(score=88))
        self.db.commit()
        self.assertEqual(self.db.query(Notification).filter(Notification.user_id == self.user.id).count(), 2)
        from app.models.hr_evaluation_revision import HREvaluationRevision

        self.assertEqual(self.db.query(HREvaluationRevision).filter(HREvaluationRevision.evaluation_id == row.id).count(), 2)
        self.assertEqual(self.db.get(HREvaluation, row.id).score, 88)


if __name__ == "__main__":
    unittest.main()
