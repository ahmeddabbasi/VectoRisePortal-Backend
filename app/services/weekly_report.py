"""Weekly PDF. A closed week is stored once. The file is available Saturday 9:00 PM through Monday 11:59 PM PKT."""

import io
import re
import zipfile
from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session, undefer

from app.core.time import PKT, format_pkt, now_utc, week_start_pkt
from app.models.employee import Employee
from app.models.user import User
from app.models.work_presence import WeeklyReportFile
from app.services.attendance_insights import allowed_employee_ids, week_pack

_NAME = re.compile(r"[^A-Za-z0-9]+")


def window(week_start: date) -> tuple[datetime, datetime, datetime]:
    saturday = week_start + timedelta(days=5)
    sunday = week_start + timedelta(days=6)
    monday = week_start + timedelta(days=7)
    opens = datetime.combine(saturday, time(21, 0), tzinfo=PKT)
    freezes = datetime.combine(sunday, time(23, 59), tzinfo=PKT)
    closes = datetime.combine(monday, time(23, 59), tzinfo=PKT)
    return opens, freezes, closes


def purge_expired(db: Session, now: datetime | None = None) -> int:
    now = now or now_utc()
    rows = db.query(WeeklyReportFile).filter(WeeklyReportFile.delete_after < now).all()
    for row in rows:
        db.delete(row)
    return len(rows)


class WeeklyReportService:
    def __init__(self, db: Session):
        self.db = db

    def pdf_for(self, user: User, employee_id: int, week: date) -> tuple[str, bytes]:
        self._permit(user, employee_id)
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")
        start = week_start_pkt(week)
        opens, freezes, closes = window(start)
        now = now_utc()
        if now < opens:
            raise HTTPException(status_code=403, detail="This report opens Saturday 9:00 PM PKT and closes Monday 11:59 PM PKT")
        if now > closes:
            self._delete(employee_id, start)
            raise HTTPException(status_code=404, detail="This report is no longer available")
        stored = self._stored(employee_id, start)
        if stored and stored.frozen and stored.content:
            return stored.filename, bytes(stored.content)
        pack = week_pack(self.db, employee, start)
        filename = f"{_NAME.sub('', employee.name) or 'Employee'}_Week_{start.isoformat()}.pdf"
        content = render_pdf(pack)
        frozen = now >= freezes
        if stored is None:
            stored = WeeklyReportFile(employee_id=employee_id, week_start=start, filename=filename, delete_after=closes)
            self.db.add(stored)
        stored.filename = filename
        stored.content = content
        stored.frozen = frozen
        stored.delete_after = closes
        stored.generated_at = now
        self.db.flush()
        return filename, content

    def zip_for(self, user: User, week: date, team: bool) -> bytes:
        if user.role != "admin" and not team:
            raise HTTPException(status_code=403, detail="You cannot download every report")
        ids = allowed_employee_ids(self.db, user, None, team or user.role != "admin")
        people = self.db.query(Employee).filter(Employee.status == "active")
        if ids is not None:
            people = people.filter(Employee.id.in_(ids or [0]))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for person in people.all():
                try:
                    filename, content = self.pdf_for(user, person.id, week)
                except HTTPException:
                    raise
                archive.writestr(filename, content)
        return buffer.getvalue()

    def _permit(self, user: User, employee_id: int) -> None:
        if user.role == "admin" or user.employee_id == employee_id:
            return
        from app.services.hierarchy import HierarchyService

        if user.employee_id and employee_id in set(HierarchyService(self.db).report_ids(user.employee_id)):
            return
        raise HTTPException(status_code=403, detail="You cannot download that report")

    def _stored(self, employee_id: int, start: date) -> WeeklyReportFile | None:
        return (
            self.db.query(WeeklyReportFile)
            .options(undefer(WeeklyReportFile.content))
            .filter(WeeklyReportFile.employee_id == employee_id, WeeklyReportFile.week_start == start)
            .first()
        )

    def _delete(self, employee_id: int, start: date) -> None:
        row = self.db.query(WeeklyReportFile).filter(WeeklyReportFile.employee_id == employee_id, WeeklyReportFile.week_start == start).first()
        if row:
            self.db.delete(row)


def render_pdf(pack: dict) -> bytes:
    summary = pack["summary"]
    punctuality = "No punctuality data" if summary["punctuality"] is None else f"{summary['punctuality']}%"
    tasks = pack["tasks"]
    lines = [
        "VectoRise",
        "Weekly work report",
        f"Employee: {pack['employee_name']}",
        f"Designation: {pack['job_title']}",
        f"Team: {pack['team']}",
        f"Week: {pack['week_start']} to {pack['week_end']} PKT",
        "",
        "Summary",
        f"Present {summary['present']}  Late {summary['late']}  Absent {summary['absent']}  Leave {summary['on_leave']}  Early {summary['early']}  Punctuality {punctuality}",
        f"Worked {summary['worked_minutes']} min  Idle {summary['idle_minutes']} min  Manual break {summary['break_minutes']} min",
        "",
        "Date     Shift          In                 Out                Work  Break  Idle  Status       Late  Short",
    ]
    for day in pack["days"]:
        lines.append(
            f"{day['date'][5:]:<8} {day['shift'][:12]:<14} {_short(day['check_in']):<18} {_short(day['check_out']):<18} "
            f"{day['worked_minutes']:<5} {day['break_minutes']:<6} {day['idle_minutes']:<5} {day['status']:<12} {day['minutes_late']:<5} {day['minutes_short']}"
        )
    lines.extend([
        "",
        "Tasks and projects",
        f"Assigned {tasks['assigned']}  Completed {tasks['completed']}  On time {tasks['on_time']}  Overdue {tasks['overdue']}",
    ])
    lines.extend(f"Review: {review['title'][:40]}  rating {review['rating']}" for review in tasks["reviews"][:8])
    lines.extend(f"Project: {project['name'][:40]}  {project['status']}  {project['due']}" for project in pack["projects"][:8])
    lines.extend(["", f"Generated on {format_pkt(now_utc())}"])
    return _pdf_pages(lines)


def _pdf_pages(lines: list[str]) -> bytes:
    pages: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        current.append(line)
        if len(current) == 46:
            pages.append(current)
            current = []
    if current or not pages:
        pages.append(current)
    objects: list[bytes] = []
    page_ids = []
    font_id = 3
    next_id = 4
    content_ids = []
    for index, page in enumerate(pages, start=1):
        content_ids.append(next_id)
        next_id += 1
        page_ids.append(next_id)
        next_id += 1
        commands = ["BT", "/F1 9 Tf", "14 TL", "40 800 Td"]
        footer = f"Page {index} of {len(pages)}"
        body = page + ["", footer]
        for row_index, row in enumerate(body):
            safe = row.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            safe = safe.encode("latin-1", "replace").decode("latin-1")
            commands.append(f"({safe}) Tj")
            if row_index != len(body) - 1:
                commands.append("T*")
        commands.append("ET")
        objects.append(b"<< /Length %d >>\nstream\n" % len("\n".join(commands).encode("latin-1")) + "\n".join(commands).encode("latin-1") + b"\nendstream")
    built = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    catalog = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    pages_obj = f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>".encode()
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"
    sequence = [catalog, pages_obj, font]
    for content, page_id in zip(objects, page_ids):
        sequence.append(content)
        sequence.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_ids[page_ids.index(page_id)]} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
    for payload in sequence:
        offsets.append(len(built))
        built.extend(f"{len(offsets) - 1} 0 obj\n".encode())
        built.extend(payload)
        built.extend(b"\nendobj\n")
    startxref = len(built)
    built.extend(f"xref\n0 {len(offsets)}\n".encode())
    built.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        built.extend(f"{offset:010d} 00000 n \n".encode())
    built.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF".encode())
    return bytes(built)


def _short(value: str) -> str:
    if value == "—":
        return "-"
    return value.replace(" PKT", "")[:16]
