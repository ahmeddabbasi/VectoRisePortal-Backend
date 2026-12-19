from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.time import as_utc_iso, format_pkt, today_pkt
from app.database import get_db
from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.team_lead import TeamLeadAssignment
from app.models.user import User
from app.services.attendance_evaluation import _minutes_between, build_views, classify, csv_cell
from app.services.hierarchy import HierarchyService

router = APIRouter(prefix="/api/attendance", tags=["attendance"])


def _scope(db: Session, user: User, employee_id: int | None, team: bool, team_lead_id: int | None = None) -> list[int] | None:
    hierarchy = HierarchyService(db)
    if user.role == "admin":
        if team_lead_id:
            reports = hierarchy.report_ids(team_lead_id)
            if employee_id and employee_id not in set(reports):
                raise HTTPException(status_code=403, detail="That employee is outside this team")
            return [employee_id] if employee_id else list(reports)
        if employee_id:
            return [employee_id]
        return None
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="You cannot view this attendance")
    reports = set(hierarchy.report_ids(user.employee_id))
    if team:
        if not reports:
            raise HTTPException(status_code=403, detail="You can only view your own attendance")
        if employee_id and employee_id not in reports:
            raise HTTPException(status_code=403, detail="That employee is outside your team")
        return [employee_id] if employee_id else sorted(reports)
    if employee_id and employee_id != user.employee_id:
        raise HTTPException(status_code=403, detail="You can only view your own attendance")
    return [user.employee_id]


def _options(db: Session, user: User, team: bool) -> dict:
    if user.role == "admin":
        people = db.query(Employee).filter(Employee.status == "active").order_by(Employee.name).all()
        lead_ids = {row[0] for row in db.query(TeamLeadAssignment.team_lead_id).distinct()}
        names = {row.id: row.name for row in db.query(Employee.id, Employee.name).filter(Employee.id.in_(lead_ids or {0}))}
        return {
            "employees": [{"id": person.id, "name": person.name} for person in people],
            "teams": [{"id": lead_id, "name": names.get(lead_id, f"Lead {lead_id}")} for lead_id in sorted(lead_ids, key=lambda item: names.get(item, ""))],
        }
    if team and user.employee_id:
        reports = HierarchyService(db).report_ids(user.employee_id)
        rows = db.query(Employee).filter(Employee.id.in_(reports)).order_by(Employee.name).all() if reports else []
        return {"employees": [{"id": row.id, "name": row.name} for row in rows], "teams": []}
    return {"employees": [], "teams": []}


def _checkout_pkt(record: AttendanceRecord) -> str:
    from app.services.work_time import checkout_clock

    if not record.check_out_at:
        return ""
    label = format_pkt(record.check_out_at)
    clock = checkout_clock(record) or ""
    if clock.endswith("+1 day") and "+1 day" not in label:
        return f"{label} +1 day"
    return label


def _worked_minutes(db: Session, record: AttendanceRecord) -> int:
    from app.services.work_time import record_breakdown

    if not record.check_in_at:
        return 0
    return record_breakdown(db, record)["worked_minutes"]


def _rows(db: Session, user: User, start: date, end: date, employee_id: int | None, team: bool, status: str | None, search: str | None, team_lead_id: int | None = None) -> list[dict]:
    allowed = _scope(db, user, employee_id, team, team_lead_id)
    query = db.query(AttendanceRecord).filter(AttendanceRecord.work_date >= start, AttendanceRecord.work_date <= end)
    if allowed is not None:
        if not allowed:
            return []
        query = query.filter(AttendanceRecord.employee_id.in_(allowed))
    names = {row.id: row.name for row in db.query(Employee.id, Employee.name).all()}
    needle = (search or "").strip().lower()
    rows = []
    for record in query.all():
        name = names.get(record.employee_id) or f"Employee {record.employee_id}"
        if needle and needle not in name.lower():
            continue
        bucket = classify(record)
        if status and status != "all" and bucket != status:
            continue
        rows.append({
            "id": record.id,
            "employee_id": record.employee_id,
            "employee_name": name,
            "work_date": record.work_date.isoformat(),
            "shift": f"{record.scheduled_start_time}–{record.scheduled_end_time}" if record.scheduled_start_time and record.scheduled_end_time else None,
            "check_in_at": as_utc_iso(record.check_in_at) if record.check_in_at else None,
            "check_out_at": as_utc_iso(record.check_out_at) if record.check_out_at else None,
            "check_in_pkt": format_pkt(record.check_in_at) if record.check_in_at else "",
            "check_out_pkt": _checkout_pkt(record),
            "worked_minutes": _worked_minutes(db, record),
            "scheduled_minutes": _minutes_between(record.scheduled_start_time, record.scheduled_end_time),
            "status": record.status,
            "bucket": bucket,
            "minutes_late": record.minutes_late or 0,
            "minutes_short": record.minutes_short or 0,
        })
    return rows


def _period(start: date | None, end: date | None) -> tuple[date, date]:
    finish = end or today_pkt()
    begin = start or (finish - timedelta(days=6))
    if begin > finish:
        raise HTTPException(status_code=422, detail="The start date must be on or before the end date")
    if (finish - begin).days > 366:
        raise HTTPException(status_code=422, detail="Choose a period of one year or less")
    return begin, finish


def _sorted(views: dict, sort: str) -> dict:
    employees = views["employees"]
    if sort == "punctuality":
        employees.sort(key=lambda item: (item["punctuality"] is None, -(item["punctuality"] or 0), item["employee_name"]))
    elif sort == "late":
        employees.sort(key=lambda item: (-item["counts"]["late"], item["employee_name"]))
    elif sort == "hours":
        employees.sort(key=lambda item: (-item["worked_minutes"], item["employee_name"]))
    else:
        employees.sort(key=lambda item: item["employee_name"].lower())
    return views


@router.get("/evaluation")
def evaluation(
    start: date | None = None,
    end: date | None = None,
    employee_id: int | None = Query(default=None, gt=0),
    team_lead_id: int | None = Query(default=None, gt=0),
    team: bool = False,
    status: str | None = None,
    search: str | None = None,
    sort: str = "name",
    page: int = Query(1, ge=1),
    page_size: int = Query(8, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    begin, finish = _period(start, end)
    views = _sorted(build_views(_rows(db, user, begin, finish, employee_id, team, status, search, team_lead_id if user.role == "admin" else None)), sort)
    def page_of(items: list) -> dict:
        total = len(items)
        pages = max(1, (total + page_size - 1) // page_size)
        current = min(page, pages)
        offset = (current - 1) * page_size
        return {"items": items[offset:offset + page_size], "total": total, "page": current, "pages": pages}
    return {
        "start": begin.isoformat(),
        "end": finish.isoformat(),
        "options": _options(db, user, team),
        "totals": views["totals"],
        "employees": page_of(views["employees"]),
        "days": page_of(views["days"]),
    }


@router.get("/evaluation.csv")
def evaluation_csv(
    start: date | None = None,
    end: date | None = None,
    employee_id: int | None = Query(default=None, gt=0),
    team_lead_id: int | None = Query(default=None, gt=0),
    team: bool = False,
    status: str | None = None,
    search: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    begin, finish = _period(start, end)
    rows = _rows(db, user, begin, finish, employee_id, team, status, search, team_lead_id if user.role == "admin" else None)
    header = ["Date", "Employee", "Shift", "Check-in", "Check-out", "Worked minutes", "Scheduled minutes", "Status", "Minutes late", "Minutes short"]
    lines = [",".join(header)]
    for row in sorted(rows, key=lambda item: (item["work_date"], item["employee_name"])):
        lines.append(",".join(csv_cell(value) for value in [
            row["work_date"], row["employee_name"], row["shift"] or "", row["check_in_pkt"], row["check_out_pkt"],
            row["worked_minutes"], row["scheduled_minutes"], row["bucket"], row["minutes_late"], row["minutes_short"],
        ]))
    body = "\ufeff" + "\n".join(lines) + "\n"
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="attendance-evaluation.csv"', "Cache-Control": "private, no-store"},
    )
