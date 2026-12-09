"""Weekly PDF for any Pakistan Monday–Sunday week that has started. A finished week is stored once."""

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
from app.services.performance import stored_report_score
from app.services.weekly_pdf import REPORT_MARK, build_weekly_pdf

_NAME = re.compile(r"[^A-Za-z0-9]+")


def week_closed(week_start: date, now: datetime) -> bool:
    sunday_end = datetime.combine(week_start + timedelta(days=6), time(23, 59), tzinfo=PKT)
    return now >= sunday_end


def purge_expired(db: Session, now: datetime | None = None) -> int:
    """Reports stay available for earlier weeks. Nothing is deleted."""
    return 0


class WeeklyReportService:
    def __init__(self, db: Session):
        self.db = db

    def pdf_for(self, user: User, employee_id: int, week: date) -> tuple[str, bytes]:
        self._permit(user, employee_id)
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")
        start = week_start_pkt(week)
        from app.core.time import today_pkt

        if start > today_pkt():
            raise HTTPException(status_code=400, detail="That week has not started")
        now = now_utc()
        stored = self._stored(employee_id, start)
        if stored and stored.frozen and stored.content and week_closed(start, now) and REPORT_MARK in bytes(stored.content):
            return stored.filename, bytes(stored.content)
        end = start + timedelta(days=6)
        pack = week_pack(self.db, employee, start)
        pack["score"] = stored_report_score(self.db, employee, start, end)
        pack["provisional"] = not week_closed(start, now)
        pack["generated_at"] = format_pkt(now)
        from app.services.profile_photo import portrait_bytes

        photo = portrait_bytes(self.db, employee.id)
        if photo:
            pack["photo"] = photo
        filename = f"{_NAME.sub('_', employee.name).strip('_') or 'Employee'}_Week_{start.isoformat()}.pdf"
        content = render_pdf(pack)
        keep_until = datetime.combine(start + timedelta(days=3650), time(0, 0), tzinfo=PKT)
        if stored is None:
            stored = WeeklyReportFile(employee_id=employee_id, week_start=start, filename=filename, delete_after=keep_until)
            self.db.add(stored)
        stored.filename = filename
        stored.content = content
        stored.frozen = week_closed(start, now)
        stored.delete_after = keep_until
        stored.generated_at = now
        self.db.flush()
        return filename, content

    def zip_for(self, user: User, week: date, team: bool) -> tuple[bytes, list[str]]:
        if user.role != "admin" and not team:
            raise HTTPException(status_code=403, detail="You cannot download every report")
        ids = allowed_employee_ids(self.db, user, None, team or user.role != "admin")
        people = self.db.query(Employee).filter(Employee.status == "active")
        if ids is not None:
            people = people.filter(Employee.id.in_(ids or [0]))
        buffer = io.BytesIO()
        failures: list[str] = []
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            found = False
            for person in people.order_by(Employee.name).all():
                found = True
                try:
                    filename, content = self.pdf_for(user, person.id, week)
                except HTTPException as exc:
                    detail = exc.detail if isinstance(exc.detail, str) else "This report could not be built"
                    failures.append(f"{person.name}: {detail}")
                    continue
                except Exception:
                    failures.append(f"{person.name}: This report could not be built")
                    continue
                archive.writestr(filename, content)
                del content
            if not found:
                archive.writestr("readme.txt", "No employees in this scope.")
            if failures:
                archive.writestr("failures.txt", "\n".join(failures))
        return buffer.getvalue(), failures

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
    return build_weekly_pdf(pack)
