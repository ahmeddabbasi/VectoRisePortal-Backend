"""One calculation for elapsed, worked, break, and idle time.

Durations come from UTC instants. A shift stays on the check-in work_date,
including time after midnight. Legacy idle is reported separately and is not
subtracted from the engagement totals.
"""

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session, joinedload

from app.core.time import as_utc, format_clock, format_duration, now_utc, pkt_wall, to_pkt
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.work_presence import WorkSegment
from app.services.attendance_evaluation import _minutes_between, classify
from app.services.settings_service import SettingsService

LEGACY_KINDS = {"no_signal", "unverified"}


def _seconds(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds()))


def _clip(start: datetime, end: datetime, window_start: datetime, window_end: datetime) -> tuple[datetime, datetime] | None:
    left = max(start, window_start)
    right = min(end, window_end)
    if right <= left:
        return None
    return left, right


def _split_minutes(elapsed_seconds: int, break_seconds: int, idle_seconds: int) -> tuple[int, int, int, int]:
    elapsed = elapsed_seconds // 60
    brk = min(elapsed, break_seconds // 60)
    idle = min(elapsed - brk, idle_seconds // 60)
    worked = elapsed - brk - idle
    return elapsed, worked, brk, idle


def long_shift_hours(db: Session) -> int:
    return max(1, SettingsService(db).get_int("long_shift_review_hours", 16))


def checkout_clock(record: AttendanceRecord) -> str | None:
    if not record.check_out_at:
        return None
    label = format_clock(pkt_wall(record.check_out_at).time())
    if to_pkt(as_utc(record.check_out_at)).date() > record.work_date:
        return f"{label} +1 day"
    return label


def record_breakdown(db: Session, record: AttendanceRecord | None, now: datetime | None = None, segments: list[WorkSegment] | None = None) -> dict:
    now = as_utc(now or now_utc())
    empty = {
        "elapsed_minutes": 0,
        "worked_minutes": 0,
        "break_minutes": 0,
        "idle_minutes": 0,
        "legacy_minutes": 0,
        "scheduled_minutes": 0,
        "difference_minutes": 0,
        "break_allowance_minutes": SettingsService(db).get_int("manual_break_minutes", 25),
        "break_allowance_used_minutes": 0,
        "arithmetic": None,
        "unusually_long": False,
        "review_label": None,
        "legacy_label": None,
        "checkout_label": None,
        "open": False,
        "segments": [],
    }
    if not record or not record.check_in_at:
        return empty

    start = as_utc(record.check_in_at)
    open_shift = record.check_out_at is None
    end = as_utc(record.check_out_at) if record.check_out_at else now
    if end < start:
        end = start
    elapsed_seconds = _seconds(start, end)

    if segments is None:
        cached = db.info.get("segment_map")
        if cached is not None:
            segments = cached.get((record.employee_id, record.work_date), [])
        else:
            segments = (
                db.query(WorkSegment)
                .filter(WorkSegment.employee_id == record.employee_id, WorkSegment.work_date == record.work_date)
                .order_by(WorkSegment.started_at)
                .all()
            )

    break_seconds = 0
    idle_seconds = 0
    legacy_seconds = 0
    timeline = []
    for segment in segments:
        seg_start = as_utc(segment.started_at)
        seg_end = as_utc(segment.ended_at) if segment.ended_at else end
        clipped = _clip(seg_start, seg_end, start, end)
        if not clipped:
            continue
        seconds = _seconds(*clipped)
        kind = "legacy" if segment.kind in LEGACY_KINDS else segment.kind
        if kind == "break":
            break_seconds += seconds
        elif kind == "idle":
            idle_seconds += seconds
        elif kind == "legacy":
            legacy_seconds += seconds
        timeline.append({
            "kind": kind,
            "legacy": kind == "legacy",
            "method": "legacy method" if kind == "legacy" else "engagement",
            "started_at": clipped[0].isoformat().replace("+00:00", "Z"),
            "ended_at": clipped[1].isoformat().replace("+00:00", "Z"),
            "started_pkt": format_clock(pkt_wall(clipped[0]).time()) + (" +1 day" if to_pkt(clipped[0]).date() > record.work_date else ""),
            "ended_pkt": format_clock(pkt_wall(clipped[1]).time()) + (" +1 day" if to_pkt(clipped[1]).date() > record.work_date else ""),
            "minutes": seconds // 60,
        })

    if break_seconds + idle_seconds > elapsed_seconds:
        overflow = break_seconds + idle_seconds - elapsed_seconds
        idle_seconds = max(0, idle_seconds - overflow)
        if break_seconds + idle_seconds > elapsed_seconds:
            break_seconds = max(0, elapsed_seconds - idle_seconds)

    elapsed, worked, brk, idle = _split_minutes(elapsed_seconds, break_seconds, idle_seconds)
    scheduled = _minutes_between(record.scheduled_start_time, record.scheduled_end_time)
    allowance = SettingsService(db).get_int("manual_break_minutes", 25)
    limit = long_shift_hours(db) * 60
    unusually_long = elapsed > limit
    arithmetic = (
        f"{format_duration(elapsed)} elapsed = {format_duration(worked)} working + "
        f"{format_duration(brk)} break + {format_duration(idle)} idle"
    )
    return {
        "elapsed_minutes": elapsed,
        "worked_minutes": worked,
        "break_minutes": brk,
        "idle_minutes": idle,
        "legacy_minutes": legacy_seconds // 60,
        "scheduled_minutes": scheduled,
        "difference_minutes": elapsed - scheduled,
        "break_allowance_minutes": allowance,
        "break_allowance_used_minutes": min(brk, allowance),
        "arithmetic": arithmetic,
        "unusually_long": unusually_long,
        "review_label": "Unusually long shift, review" if unusually_long else None,
        "legacy_label": "legacy method" if legacy_seconds else None,
        "checkout_label": checkout_clock(record),
        "open": open_shift,
        "segments": timeline,
        "elapsed_label": format_duration(elapsed),
        "worked_label": format_duration(worked),
        "break_label": format_duration(brk),
        "idle_label": format_duration(idle),
    }


def load_segments(db: Session, employee_ids: list[int], start: date, end: date) -> dict[tuple[int, date], list[WorkSegment]]:
    if not employee_ids:
        return {}
    rows = (
        db.query(WorkSegment)
        .filter(
            WorkSegment.employee_id.in_(employee_ids),
            WorkSegment.work_date >= start,
            WorkSegment.work_date <= end,
        )
        .order_by(WorkSegment.started_at)
        .all()
    )
    grouped: dict[tuple[int, date], list[WorkSegment]] = {}
    for row in rows:
        grouped.setdefault((row.employee_id, row.work_date), []).append(row)
    return grouped


def day_rows(db: Session, employee_ids: list[int] | None, start: date, end: date, now: datetime | None = None) -> list[dict]:
    from app.core.parallel import run_parallel, with_session

    def load_people():
        def inner(session: Session):
            query = (
                session.query(AttendanceRecord, Employee)
                .join(Employee, Employee.id == AttendanceRecord.employee_id)
                .options(joinedload(Employee.department))
                .filter(AttendanceRecord.work_date >= start, AttendanceRecord.work_date <= end)
            )
            if employee_ids is not None:
                query = query.filter(AttendanceRecord.employee_id.in_(employee_ids or [0]))
            pairs = query.order_by(AttendanceRecord.work_date, AttendanceRecord.employee_id).all()
            records = []
            names = {}
            for record, person in pairs:
                if person.department is not None:
                    _ = person.department.name
                records.append(record)
                names[person.id] = person
            session.expunge_all()
            return records, names

        return with_session(inner)

    def load_day_segments():
        def inner(session: Session):
            query = session.query(WorkSegment).filter(WorkSegment.work_date >= start, WorkSegment.work_date <= end)
            if employee_ids is not None:
                query = query.filter(WorkSegment.employee_id.in_(employee_ids or [0]))
            rows = query.order_by(WorkSegment.started_at).all()
            grouped: dict[tuple[int, date], list[WorkSegment]] = {}
            for row in rows:
                grouped.setdefault((row.employee_id, row.work_date), []).append(row)
            session.expunge_all()
            return grouped

        return with_session(inner)

    (records, names), segments = run_parallel([load_people, load_day_segments])
    ids = sorted({row.employee_id for row in records})
    rows = []
    for record in records:
        person = names.get(record.employee_id)
        breakdown = record_breakdown(db, record, now, segments.get((record.employee_id, record.work_date), []))
        rows.append({
            "id": record.id,
            "employee_id": record.employee_id,
            "employee_name": person.name if person else f"Employee {record.employee_id}",
            "team": person.department.name if person and person.department else None,
            "work_date": record.work_date.isoformat(),
            "check_in_at": as_utc(record.check_in_at).isoformat().replace("+00:00", "Z") if record.check_in_at else None,
            "check_out_at": as_utc(record.check_out_at).isoformat().replace("+00:00", "Z") if record.check_out_at else None,
            "check_in_label": format_clock(pkt_wall(record.check_in_at).time()) if record.check_in_at else None,
            "check_out_label": breakdown["checkout_label"],
            "status": record.status,
            "bucket": classify(record),
            "minutes_late": record.minutes_late or 0,
            **breakdown,
        })
    return rows


def employee_totals(rows: list[dict], idle_threshold: int) -> list[dict]:
    grouped: dict[int, dict] = {}
    for row in rows:
        item = grouped.setdefault(row["employee_id"], {
            "employee_id": row["employee_id"],
            "employee_name": row["employee_name"],
            "team": row["team"],
            "days": 0,
            "elapsed_minutes": 0,
            "worked_minutes": 0,
            "break_minutes": 0,
            "idle_minutes": 0,
            "legacy_minutes": 0,
            "scheduled_minutes": 0,
            "idle_days": 0,
            "long_shifts": 0,
            "late_days": 0,
            "present_days": 0,
        })
        if not row.get("check_in_at"):
            continue
        item["days"] += 1
        item["present_days"] += 1
        item["elapsed_minutes"] += row["elapsed_minutes"]
        item["worked_minutes"] += row["worked_minutes"]
        item["break_minutes"] += row["break_minutes"]
        item["idle_minutes"] += row["idle_minutes"]
        item["legacy_minutes"] += row["legacy_minutes"]
        item["scheduled_minutes"] += row["scheduled_minutes"]
        if row["idle_minutes"] > idle_threshold:
            item["idle_days"] += 1
        if row["unusually_long"]:
            item["long_shifts"] += 1
        if row["bucket"] == "late":
            item["late_days"] += 1
    result = []
    for item in grouped.values():
        elapsed = item["elapsed_minutes"]
        item["working_percent"] = round(item["worked_minutes"] / elapsed * 100, 1) if elapsed else None
        item["average_daily_worked"] = round(item["worked_minutes"] / item["days"], 1) if item["days"] else 0
        item["worked_label"] = format_duration(item["worked_minutes"])
        item["break_label"] = format_duration(item["break_minutes"])
        item["idle_label"] = format_duration(item["idle_minutes"])
        result.append(item)
    return result


def period_summary(db: Session, employee_id: int, start: date, end: date) -> dict:
    rows = [row for row in day_rows(db, [employee_id], start, end) if row.get("check_in_at")]
    totals = employee_totals(rows, 0)
    mine = totals[0] if totals else {
        "worked_minutes": 0,
        "break_minutes": 0,
        "idle_minutes": 0,
        "elapsed_minutes": 0,
        "working_percent": None,
        "average_daily_worked": 0,
        "days": 0,
        "late_days": 0,
        "present_days": 0,
    }
    employee = db.get(Employee, employee_id)
    peers = db.query(Employee).filter(Employee.status == "active", Employee.id != employee_id)
    if employee and employee.department_id:
        peers = peers.filter(Employee.department_id == employee.department_id)
    peer_ids = [row.id for row in peers.all()]
    peer_rows = [row for row in day_rows(db, peer_ids, start, end) if row.get("check_in_at")] if peer_ids else []
    peer_worked = sum(row["worked_minutes"] for row in peer_rows)
    peer_days = len(peer_rows)
    present = mine.get("present_days") or 0
    late = mine.get("late_days") or 0
    on_time = max(0, present - late)
    return {
        "employee_id": employee_id,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "worked_minutes": mine.get("worked_minutes") or 0,
        "break_minutes": mine.get("break_minutes") or 0,
        "idle_minutes": mine.get("idle_minutes") or 0,
        "elapsed_minutes": mine.get("elapsed_minutes") or 0,
        "working_percent": mine.get("working_percent"),
        "average_daily_hours": round((mine.get("average_daily_worked") or 0) / 60, 2),
        "days": mine.get("days") or 0,
        "attendance_days": present,
        "punctuality_percent": round(on_time / present * 100, 1) if present else None,
        "team_average_daily_hours": round((peer_worked / peer_days) / 60, 2) if peer_days else None,
        "worked_label": format_duration(mine.get("worked_minutes") or 0),
        "break_label": format_duration(mine.get("break_minutes") or 0),
        "idle_label": format_duration(mine.get("idle_minutes") or 0),
        "arithmetic": (
            f"{format_duration(mine.get('elapsed_minutes') or 0)} elapsed = "
            f"{format_duration(mine.get('worked_minutes') or 0)} working + "
            f"{format_duration(mine.get('break_minutes') or 0)} break + "
            f"{format_duration(mine.get('idle_minutes') or 0)} idle"
        ),
    }


def chart_days(rows: list[dict]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for row in rows:
        item = grouped.setdefault(row["work_date"], {
            "date": row["work_date"],
            "worked_minutes": 0,
            "break_minutes": 0,
            "idle_minutes": 0,
            "elapsed_minutes": 0,
        })
        item["worked_minutes"] += row["worked_minutes"]
        item["break_minutes"] += row["break_minutes"]
        item["idle_minutes"] += row["idle_minutes"]
        item["elapsed_minutes"] += row["elapsed_minutes"]
    series = []
    for item in grouped.values():
        elapsed = item["elapsed_minutes"]
        item["working_percent"] = round(item["worked_minutes"] / elapsed * 100, 1) if elapsed else None
        series.append(item)
    return series
