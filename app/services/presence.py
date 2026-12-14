"""Idle, break, and worked time. The server clock is the only clock."""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.time import as_utc, format_pkt, now_utc, today_pkt
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.user import User
from app.models.work_presence import PresenceDay, WorkSegment
from app.services.settings_service import SettingsService

TRACKING_NOTICE = (
    "While you are checked in, the portal records whether you are active, idle, or away. "
    "On Chrome and Edge it can use system activity detection, which does not read what you type "
    "and does not take screenshots. Keep this tab open while you are checked in."
)
PRESENCE_POLICY_VERSION = "1"


def presence_acknowledged(user: User | None) -> bool:
    if user is None:
        return False
    if user.presence_policy_version == PRESENCE_POLICY_VERSION:
        return True
    # An acknowledgement recorded before versions existed still covers this policy.
    return bool(user.presence_ack_at) and not user.presence_policy_version


class PresenceService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)

    def idle_after(self) -> timedelta:
        return timedelta(minutes=max(1, self.settings.get_int("idle_threshold_minutes", 20)))

    def signal_gap(self) -> timedelta:
        return timedelta(seconds=max(30, self.settings.get_int("idle_signal_gap_seconds", 180)))

    def break_cap(self) -> timedelta:
        return timedelta(minutes=max(1, self.settings.get_int("manual_break_minutes", 25)))

    def on_check_in(self, employee: Employee, record: AttendanceRecord, now: datetime | None = None) -> None:
        now = as_utc(now or now_utc())
        self._close_open(employee.id, record.work_date, now)
        self.db.add(self._segment(employee.id, record, "work", now))
        state = self._day(employee.id, record.work_date)
        state.last_input_at = now
        state.last_signal_at = now

    def on_check_out(self, employee: Employee, record: AttendanceRecord, now: datetime | None = None) -> None:
        self._close_open(employee.id, record.work_date, as_utc(now or now_utc()))

    def heartbeat(
        self,
        employee: Employee,
        activity: bool,
        now: datetime | None = None,
        source: str = "portal",
        screen: str = "unknown",
    ) -> dict:
        now = as_utc(now or now_utc())
        record = self._any_open(employee.id)
        if record:
            state = self._day(employee.id, record.work_date)
            if state.last_input_at is None:
                state.last_input_at = record.check_in_at
            state.last_signal_at = now
            state.last_source = source if source in {"system", "portal", "unverified"} else "portal"
            if state.last_source == "system" and screen == "locked":
                state.last_input_at = now - self.idle_after()
            elif state.last_source != "unverified" and activity:
                state.last_input_at = now
            self._reconcile(employee, record, state, now)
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
            state.last_input_at = now
            state.last_signal_at = now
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
            if state.last_input_at is None and record.check_in_at:
                state.last_input_at = record.check_in_at
            self._reconcile(employee, record, state, now)
        totals = self.totals(employee.id, work_date, now)
        open_segment = self._open_segment(employee.id, work_date) if checked_in else None
        status = "checked_out" if record and record.check_out_at else (open_segment.kind if open_segment else "not_working")
        if status == "work":
            status = "working"
        elif status == "break":
            status = "on_break"
        elif status == "no_signal":
            status = "no_signal"
        cap = int(self.break_cap().total_seconds())
        remaining = max(0, cap - totals["break"])
        scheduled = 0
        if record and record.scheduled_start_time and record.scheduled_end_time:
            from app.services.attendance_evaluation import _minutes_between

            scheduled = _minutes_between(record.scheduled_start_time, record.scheduled_end_time) * 60
        return {
            "status": status if checked_in or (record and record.check_out_at) else "not_working",
            "checked_in": checked_in,
            "anchor_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "worked_seconds": totals["work"],
            "idle_seconds": totals["idle"],
            "break_seconds": totals["break"],
            "no_signal_seconds": totals["no_signal"],
            "unverified_seconds": totals["unverified"],
            "unverified_cap_seconds": self.settings.get_int("unverified_work_cap_minutes", 240) * 60,
            "activity_source": (self._day(employee.id, work_date).last_source if checked_in else None),
            "break_allowance_seconds": cap,
            "break_remaining_seconds": remaining,
            "scheduled_seconds": scheduled,
            "acknowledged": presence_acknowledged(user) if user else None,
            "notice": TRACKING_NOTICE,
            "open_started_at": as_utc(open_segment.started_at).isoformat() if open_segment else None,
        }

    def totals(self, employee_id: int, work_date, now: datetime | None = None) -> dict[str, int]:
        now = as_utc(now or now_utc())
        totals = {"work": 0, "idle": 0, "break": 0, "no_signal": 0, "unverified": 0}
        for segment in self.db.query(WorkSegment).filter(WorkSegment.employee_id == employee_id, WorkSegment.work_date == work_date):
            if segment.kind not in totals:
                continue
            end = as_utc(segment.ended_at) if segment.ended_at else now
            start = as_utc(segment.started_at)
            totals[segment.kind] += max(0, int((end - start).total_seconds()))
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
                "kind": row.kind,
                "started_at": as_utc(row.started_at).isoformat(),
                "ended_at": as_utc(row.ended_at).isoformat() if row.ended_at else None,
            }
            for row in rows
        ]

    def _reconcile(self, employee: Employee, record: AttendanceRecord, state: PresenceDay, now: datetime) -> None:
        self._enforce_break_cap(employee, record, state, now)
        open_segment = self._open_segment(employee.id, record.work_date)
        kind, start = self._desired(state, record, open_segment, now)
        if open_segment and open_segment.kind == kind:
            return
        if open_segment:
            cut = start if start >= as_utc(open_segment.started_at) else as_utc(open_segment.started_at)
            open_segment.ended_at = cut
            if start < cut:
                start = cut
        self.db.add(self._segment(employee.id, record, kind, start))
        self.db.flush()

    def _desired(self, state: PresenceDay, record: AttendanceRecord, open_segment: WorkSegment | None, now: datetime) -> tuple[str, datetime]:
        if open_segment and open_segment.kind == "break":
            return "break", as_utc(open_segment.started_at)
        last_signal = as_utc(state.last_signal_at) if state.last_signal_at else None
        last_input = as_utc(state.last_input_at or record.check_in_at)
        source = state.last_source or "portal"
        if last_signal and now - last_signal > self.signal_gap():
            return "no_signal", last_signal
        if source == "unverified":
            if open_segment and open_segment.kind == "unverified":
                return "unverified", as_utc(open_segment.started_at)
            return "unverified", now
        if now - last_input >= self.idle_after():
            return "idle", last_input
        if open_segment and open_segment.kind == "work":
            return "work", as_utc(open_segment.started_at)
        return "work", now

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
            state.last_input_at = end_at
            state.last_signal_at = now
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
