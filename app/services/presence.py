"""Idle, break, and worked time. The server clock is the only clock."""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.time import as_utc, format_pkt, now_utc, today_pkt
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.user import User
from app.models.work_presence import PresenceDay, WorkSegment
from app.services.settings_service import SettingsService

TRACKING_NOTICE = "We track portal activity during work hours. Please visit the portal at least every 45 minutes."
PRESENCE_POLICY_VERSION = "2"
_LEGACY_KINDS = {"no_signal", "unverified"}


def presence_acknowledged(user: User | None) -> bool:
    if user is None:
        return False
    return user.presence_policy_version == PRESENCE_POLICY_VERSION


class PresenceService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)

    def enabled(self) -> bool:
        return self.settings.get_bool("engagement_tracking_enabled", True)

    def window(self) -> timedelta:
        return timedelta(minutes=max(5, self.settings.get_int("engagement_window_minutes", 45)))

    def reminder_after(self) -> timedelta:
        minutes = self.settings.get_int("engagement_reminder_minutes", 40)
        return timedelta(minutes=max(1, min(minutes, int(self.window().total_seconds() // 60) - 1)))

    def confirm_after(self) -> timedelta:
        return timedelta(seconds=max(15, self.settings.get_int("engagement_confirm_seconds", 120)))

    def ping_gap(self) -> timedelta:
        return timedelta(seconds=max(15, self.settings.get_int("engagement_ping_seconds", 60)))

    def break_cap(self) -> timedelta:
        return timedelta(minutes=max(1, self.settings.get_int("manual_break_minutes", 25)))

    def on_check_in(self, employee: Employee, record: AttendanceRecord, now: datetime | None = None) -> None:
        now = as_utc(now or now_utc())
        self._close_open(employee.id, record.work_date, now)
        self.db.add(self._segment(employee.id, record, "work", now))
        state = self._day(employee.id, record.work_date)
        state.last_engagement_at = now
        state.last_ping_at = now
        state.return_started_at = None
        state.reminder_for = None

    def on_check_out(self, employee: Employee, record: AttendanceRecord, now: datetime | None = None) -> None:
        self._close_open(employee.id, record.work_date, as_utc(now or now_utc()))

    def heartbeat(self, employee: Employee, activity: bool = False, now: datetime | None = None, **_ignored) -> dict:
        """Old heartbeat route. It no longer credits work or idle."""
        return self.snapshot(employee, now)

    def engage(self, employee: Employee, visible: bool, focused: bool, interacted: bool, now: datetime | None = None) -> dict:
        now = as_utc(now or now_utc())
        record = self._any_open(employee.id)
        if not record or not (visible and focused and interacted):
            return self.snapshot(employee, now)
        state = self._day(employee.id, record.work_date)
        if state.last_engagement_at is None:
            state.last_engagement_at = record.check_in_at
        if state.last_ping_at and now - as_utc(state.last_ping_at) < self.ping_gap():
            return self.snapshot(employee, now)
        open_segment = self._open_segment(employee.id, record.work_date)
        if open_segment and open_segment.kind == "break":
            state.last_ping_at = now
            return self.snapshot(employee, now)
        last = as_utc(state.last_engagement_at or record.check_in_at)
        idle_at = last + self.window()
        if self.enabled() and now >= idle_at:
            gap = self.ping_gap() + timedelta(seconds=20)
            if state.return_started_at and state.last_ping_at and now - as_utc(state.last_ping_at) > gap:
                state.return_started_at = None
            state.last_ping_at = now
            if state.return_started_at is None:
                state.return_started_at = now
            elif now - as_utc(state.return_started_at) >= self.confirm_after():
                started = as_utc(state.return_started_at)
                self._close_open(employee.id, record.work_date, started)
                self.db.add(self._segment(employee.id, record, "work", started))
                state.last_engagement_at = started
                state.return_started_at = None
                state.reminder_for = None
        else:
            state.last_ping_at = now
            state.last_engagement_at = now
            state.return_started_at = None
            state.reminder_for = None
        return self.snapshot(employee, now)

    def start_break(self, employee: Employee, user: User | None = None, now: datetime | None = None) -> dict:
        now = as_utc(now or now_utc())
        record = self._require_open(employee.id)
        state = self._day(employee.id, record.work_date)
        state.last_signal_at = now
        self._reconcile(employee, record, state, now)
        open_segment = self._open_segment(employee.id, record.work_date)
        if not open_segment or open_segment.kind != "break":
            self._close_open(employee.id, record.work_date, now)
            self.db.add(self._segment(employee.id, record, "break", now))
            self._log(user, employee, "break_started", record.id)
        return self.snapshot(employee, now)

    def end_break(self, employee: Employee, user: User | None = None, now: datetime | None = None) -> dict:
        now = as_utc(now or now_utc())
        record = self._require_open(employee.id)
        open_segment = self._open_segment(employee.id, record.work_date)
        if open_segment and open_segment.kind == "break":
            self._close_open(employee.id, record.work_date, now)
            self.db.add(self._segment(employee.id, record, "work", now))
            state = self._day(employee.id, record.work_date)
            state.last_engagement_at = now
            state.last_ping_at = now
            state.return_started_at = None
            state.reminder_for = None
            self._log(user, employee, "break_ended", record.id)
        return self.snapshot(employee, now)

    def acknowledge(self, user: User, now: datetime | None = None) -> None:
        user.presence_ack_at = as_utc(now or now_utc())
        user.presence_policy_version = PRESENCE_POLICY_VERSION

    def snapshot(self, employee: Employee, now: datetime | None = None, user: User | None = None) -> dict:
        now = as_utc(now or now_utc())
        record = self._any_open(employee.id) or self._record(employee.id, today_pkt())
        work_date = record.work_date if record else today_pkt()
        checked_in = bool(record and record.check_in_at and not record.check_out_at)
        if checked_in:
            state = self._day(employee.id, work_date)
            if state.last_engagement_at is None and record.check_in_at:
                state.last_engagement_at = record.check_in_at
            self._reconcile(employee, record, state, now)
        totals = self.totals(employee.id, work_date, now)
        open_segment = self._open_segment(employee.id, work_date) if checked_in else None
        status = "checked_out" if record and record.check_out_at else (open_segment.kind if open_segment else "not_working")
        if status == "work":
            status = "working"
        elif status == "break":
            status = "on_break"
        cap = int(self.break_cap().total_seconds())
        remaining = max(0, cap - totals["break"])
        scheduled = 0
        if record and record.scheduled_start_time and record.scheduled_end_time:
            from app.services.attendance_evaluation import _minutes_between

            scheduled = _minutes_between(record.scheduled_start_time, record.scheduled_end_time) * 60
        return {
            "status": status if checked_in or (record and record.check_out_at) else "not_working",
            "checked_in": checked_in,
            "work_date": work_date.isoformat(),
            "anchor_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "worked_seconds": totals["work"],
            "idle_seconds": totals["idle"],
            "break_seconds": totals["break"],
            "legacy_seconds": totals["legacy"],
            "next_visit_seconds": self._next_visit(record, work_date, now) if checked_in else 0,
            "window_minutes": int(self.window().total_seconds() // 60),
            "break_allowance_seconds": cap,
            "break_remaining_seconds": remaining,
            "scheduled_seconds": scheduled,
            "acknowledged": presence_acknowledged(user) if user else None,
            "notice": TRACKING_NOTICE,
            "open_started_at": as_utc(open_segment.started_at).isoformat() if open_segment else None,
        }

    def totals(self, employee_id: int, work_date, now: datetime | None = None) -> dict[str, int]:
        now = as_utc(now or now_utc())
        totals = {"work": 0, "idle": 0, "break": 0, "legacy": 0}
        for segment in self.db.query(WorkSegment).filter(WorkSegment.employee_id == employee_id, WorkSegment.work_date == work_date):
            end = as_utc(segment.ended_at) if segment.ended_at else now
            start = as_utc(segment.started_at)
            seconds = max(0, int((end - start).total_seconds()))
            if segment.kind in _LEGACY_KINDS:
                totals["legacy"] += seconds
            elif segment.kind in totals:
                totals[segment.kind] += seconds
        return totals

    def timeline(self, employee_id: int, work_date) -> list[dict]:
        rows = (
            self.db.query(WorkSegment)
            .filter(WorkSegment.employee_id == employee_id, WorkSegment.work_date == work_date)
            .order_by(WorkSegment.started_at)
            .all()
        )
        return [
            {
                "kind": "legacy" if row.kind in _LEGACY_KINDS else row.kind,
                "legacy": row.kind in _LEGACY_KINDS,
                "method": "legacy method" if row.kind in _LEGACY_KINDS else "engagement",
                "started_at": as_utc(row.started_at).isoformat(),
                "ended_at": as_utc(row.ended_at).isoformat() if row.ended_at else None,
            }
            for row in rows
        ]

    def _reconcile(self, employee: Employee, record: AttendanceRecord, state: PresenceDay, now: datetime) -> None:
        self._enforce_break_cap(employee, record, state, now)
        open_segment = self._open_segment(employee.id, record.work_date)
        if open_segment and open_segment.kind in _LEGACY_KINDS:
            open_segment.ended_at = now
            open_segment = None
        kind, start = self._desired(state, record, open_segment, now)
        if open_segment and open_segment.kind == kind:
            self._maybe_remind(employee, record, state, now)
            return
        if open_segment:
            cut = start if start >= as_utc(open_segment.started_at) else as_utc(open_segment.started_at)
            open_segment.ended_at = cut
            if start < cut:
                start = cut
        self.db.add(self._segment(employee.id, record, kind, start))
        self.db.flush()
        self._maybe_remind(employee, record, state, now)

    def _desired(self, state: PresenceDay, record: AttendanceRecord, open_segment: WorkSegment | None, now: datetime) -> tuple[str, datetime]:
        if open_segment and open_segment.kind == "break":
            return "break", as_utc(open_segment.started_at)
        last = as_utc(state.last_engagement_at or record.check_in_at)
        if not self.enabled():
            return "work", as_utc(open_segment.started_at) if open_segment and open_segment.kind == "work" else last
        if now >= last + self.window():
            return "idle", last + self.window()
        if open_segment and open_segment.kind == "work":
            return "work", as_utc(open_segment.started_at)
        return "work", last

    def _maybe_remind(self, employee: Employee, record: AttendanceRecord, state: PresenceDay, now: datetime) -> None:
        if not self.enabled():
            return
        open_segment = self._open_segment(employee.id, record.work_date)
        if open_segment and open_segment.kind == "break":
            return
        last = as_utc(state.last_engagement_at or record.check_in_at)
        if state.reminder_for and as_utc(state.reminder_for) == last:
            return
        if not (last + self.reminder_after() <= now < last + self.window()):
            return
        from app.services.notifications import NotificationService

        NotificationService(self.db).notify_employee(
            employee.id,
            "Please visit the portal",
            f"Please visit the portal to stay marked as working. A short visit every {int(self.window().total_seconds() // 60)} minutes keeps your clock running.",
            "attendance",
            "/employee/dashboard",
        )
        state.reminder_for = last

    def _next_visit(self, record: AttendanceRecord | None, work_date, now: datetime) -> int:
        if not record or not self.enabled():
            return 0
        state = self._day(record.employee_id, work_date)
        open_segment = self._open_segment(record.employee_id, work_date)
        if open_segment and open_segment.kind in {"break", "idle"}:
            return 0
        last = as_utc(state.last_engagement_at or record.check_in_at)
        return max(0, int((last + self.window() - now).total_seconds()))

    def process_open_checkins(self, now: datetime | None = None) -> int:
        now = as_utc(now or now_utc())
        rows = (
            self.db.query(AttendanceRecord)
            .filter(AttendanceRecord.check_in_at.isnot(None), AttendanceRecord.check_out_at.is_(None))
            .all()
        )
        for record in rows:
            employee = self.db.get(Employee, record.employee_id)
            if employee:
                self.snapshot(employee, now)
        return len(rows)

    def _enforce_break_cap(self, employee: Employee, record: AttendanceRecord, state: PresenceDay, now: datetime) -> None:
        open_segment = self._open_segment(employee.id, record.work_date)
        if not open_segment or open_segment.kind != "break":
            return
        closed = self._closed_break_seconds(employee.id, record.work_date)
        allowance = int(self.break_cap().total_seconds())
        remaining = allowance - closed
        started = as_utc(open_segment.started_at)
        if remaining <= 0 or (now - started).total_seconds() >= remaining:
            end_at = started if remaining <= 0 else started + timedelta(seconds=remaining)
            if end_at > now:
                end_at = now
            open_segment.ended_at = end_at
            self.db.add(self._segment(employee.id, record, "work", end_at))
            state.last_engagement_at = end_at
            state.last_ping_at = end_at
            state.return_started_at = None
            state.reminder_for = None
            self.db.flush()
            self._notify_cap(employee, end_at)

    def _notify_cap(self, employee: Employee, end_at: datetime) -> None:
        from app.services.notifications import NotificationService

        NotificationService(self.db).notify_employee(
            employee.id,
            "Break ended",
            f"The daily break allowance ended at {format_pkt(end_at)}. Work time has resumed.",
            "attendance",
            "/employee/dashboard",
        )

    def _closed_break_seconds(self, employee_id: int, work_date) -> int:
        total = 0
        rows = self.db.query(WorkSegment).filter(
            WorkSegment.employee_id == employee_id,
            WorkSegment.work_date == work_date,
            WorkSegment.kind == "break",
            WorkSegment.ended_at.isnot(None),
        )
        for row in rows:
            total += max(0, int((as_utc(row.ended_at) - as_utc(row.started_at)).total_seconds()))
        return total

    def _require_open(self, employee_id: int) -> AttendanceRecord:
        from fastapi import HTTPException

        record = self._any_open(employee_id)
        if not record:
            raise HTTPException(status_code=403, detail="Start break only after check-in")
        return record

    def _any_open(self, employee_id: int) -> AttendanceRecord | None:
        return (
            self.db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.employee_id == employee_id,
                AttendanceRecord.check_in_at.isnot(None),
                AttendanceRecord.check_out_at.is_(None),
            )
            .order_by(AttendanceRecord.work_date.desc(), AttendanceRecord.id.desc())
            .first()
        )

    def _open_record(self, employee_id: int, work_date) -> AttendanceRecord | None:
        record = self._record(employee_id, work_date)
        if record and record.check_in_at and not record.check_out_at:
            return record
        return None

    def _record(self, employee_id: int, work_date) -> AttendanceRecord | None:
        return (
            self.db.query(AttendanceRecord)
            .filter(AttendanceRecord.employee_id == employee_id, AttendanceRecord.work_date == work_date)
            .first()
        )

    def _day(self, employee_id: int, work_date) -> PresenceDay:
        row = (
            self.db.query(PresenceDay)
            .filter(PresenceDay.employee_id == employee_id, PresenceDay.work_date == work_date)
            .first()
        )
        if row:
            return row
        row = PresenceDay(employee_id=employee_id, work_date=work_date)
        self.db.add(row)
        self.db.flush()
        return row

    def _open_segment(self, employee_id: int, work_date) -> WorkSegment | None:
        return (
            self.db.query(WorkSegment)
            .filter(
                WorkSegment.employee_id == employee_id,
                WorkSegment.work_date == work_date,
                WorkSegment.ended_at.is_(None),
            )
            .order_by(WorkSegment.id.desc())
            .first()
        )

    def _close_open(self, employee_id: int, work_date, now: datetime) -> None:
        segment = self._open_segment(employee_id, work_date)
        if not segment:
            return
        end = now if now >= as_utc(segment.started_at) else as_utc(segment.started_at)
        segment.ended_at = end

    def _segment(self, employee_id: int, record: AttendanceRecord, kind: str, started_at: datetime) -> WorkSegment:
        return WorkSegment(
            employee_id=employee_id,
            attendance_record_id=record.id,
            work_date=record.work_date,
            kind=kind,
            started_at=started_at,
        )

    def _log(self, user: User | None, employee: Employee, action: str, record_id: int) -> None:
        if not user:
            return
        from app.services.activity_log import ActivityLogService

        ActivityLogService(self.db).record(
            action_type=action,
            entity_type="attendance_record",
            entity_id=record_id,
            actor_id=user.id,
            target_employee_id=employee.id,
        )
