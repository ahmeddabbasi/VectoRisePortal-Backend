from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.time import today_pkt
from app.database import get_db
from app.models.user import User
from app.services.attendance_evaluation import csv_cell
from app.services.hierarchy import HierarchyService
from app.services.work_time import chart_days, day_rows, employee_totals, period_summary

router = APIRouter(prefix="/api/time", tags=["time"])


def _scope(db: Session, user: User, employee_id: int | None, team: bool) -> list[int] | None:
    hierarchy = HierarchyService(db)
    if user.role == "admin":
        if employee_id:
            return [employee_id]
        return None
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="You cannot view this time")
    reports = set(hierarchy.report_ids(user.employee_id))
    if team:
        if not reports:
            raise HTTPException(status_code=403, detail="You can only view your own time")
        if employee_id and employee_id not in reports:
            raise HTTPException(status_code=403, detail="That employee is outside your team")
        return [employee_id] if employee_id else sorted(reports)
    if employee_id and employee_id != user.employee_id:
        raise HTTPException(status_code=403, detail="You can only view your own time")
    return [user.employee_id]


def _require_person(db: Session, user: User, employee_id: int) -> None:
    if user.role == "admin" or user.employee_id == employee_id:
        return
    reports = set(HierarchyService(db).report_ids(user.employee_id or 0))
    if employee_id not in reports:
        raise HTTPException(status_code=403, detail="That employee is outside your team")


def _period(start: date | None, end: date | None) -> tuple[date, date]:
    finish = end or today_pkt()
    begin = start or (finish - timedelta(days=6))
    if begin > finish:
        raise HTTPException(status_code=422, detail="The start date must be on or before the end date")
    if (finish - begin).days > 93:
        raise HTTPException(status_code=422, detail="Choose a period of 93 days or less")
    return begin, finish


@router.get("/board")
def time_board(
    start: date | None = None,
    end: date | None = None,
    employee_id: int | None = Query(default=None, gt=0),
    team: bool = False,
    search: str | None = None,
    sort: str = "name",
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=50),
    idle_threshold: int = Query(30, ge=0, le=600),
    group: str = "employee",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.core.summary_cache import get_summary, store_summary

    begin, finish = _period(start, end)
    cache_query = f"start={begin.isoformat()}&end={finish.isoformat()}&employee_id={employee_id or ''}&team={team}&search={search or ''}&sort={sort}&page={page}&page_size={page_size}&idle_threshold={idle_threshold}&group={group}"
    cached = get_summary(user.id, "/api/time/board", cache_query)
    if cached is not None:
        return cached
    allowed = _scope(db, user, employee_id, team)
    rows = day_rows(db, allowed, begin, finish)
    needle = (search or "").strip().lower()
    if needle:
        rows = [row for row in rows if needle in (row["employee_name"] or "").lower()]
    people = employee_totals(rows, idle_threshold)
    if sort == "worked":
        people.sort(key=lambda item: (-item["worked_minutes"], item["employee_name"]))
    elif sort == "idle":
        people.sort(key=lambda item: (-item["idle_minutes"], item["employee_name"]))
    elif sort == "percent":
        people.sort(key=lambda item: (item["working_percent"] is None, -(item["working_percent"] or 0), item["employee_name"]))
    else:
        people.sort(key=lambda item: item["employee_name"].lower())
    days = sorted(rows, key=lambda item: (item["work_date"], item["employee_name"]), reverse=True)
    source = days if group == "day" else people
    total = len(source)
    pages = max(1, (total + page_size - 1) // page_size)
    current = min(page, pages)
    offset = (current - 1) * page_size
    payload = {
        "start": begin.isoformat(),
        "end": finish.isoformat(),
        "group": group,
        "employees": people,
        "days": days,
        "chart": chart_days(rows),
        "page": {"items": source[offset:offset + page_size], "total": total, "page": current, "pages": pages},
        "read_only": user.role != "admin",
    }
    store_summary(user.id, "/api/time/board", cache_query, payload)
    return payload


@router.get("/summary")
def time_summary(
    employee_id: int = Query(gt=0),
    start: date = Query(),
    end: date = Query(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if end < start:
        raise HTTPException(status_code=422, detail="The start date must be on or before the end date")
    _require_person(db, user, employee_id)
    return period_summary(db, employee_id, start, end)


@router.get("/day")
def time_day(
    employee_id: int = Query(gt=0),
    work_date: date = Query(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_person(db, user, employee_id)
    rows = day_rows(db, [employee_id], work_date, work_date)
    if not rows:
        raise HTTPException(status_code=404, detail="No attendance for that day")
    return rows[0]


@router.get("/export.csv")
def time_export(
    start: date | None = None,
    end: date | None = None,
    employee_id: int | None = Query(default=None, gt=0),
    team: bool = False,
    search: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    begin, finish = _period(start, end)
    rows = day_rows(db, _scope(db, user, employee_id, team), begin, finish)
    needle = (search or "").strip().lower()
    if needle:
        rows = [row for row in rows if needle in (row["employee_name"] or "").lower()]
    header = [
        "Date", "Employee", "Check-in PKT", "Check-out PKT", "Elapsed minutes", "Worked minutes",
        "Break minutes", "Idle minutes", "Scheduled minutes", "Difference minutes", "Working percent", "Review",
    ]
    lines = [",".join(header)]
    for row in rows:
        elapsed = row["elapsed_minutes"]
        percent = round(row["worked_minutes"] / elapsed * 100, 1) if elapsed else ""
        lines.append(",".join(csv_cell(value) for value in [
            row["work_date"],
            row["employee_name"],
            row["check_in_label"] or "",
            row["check_out_label"] or "",
            row["elapsed_minutes"],
            row["worked_minutes"],
            row["break_minutes"],
            row["idle_minutes"],
            row["scheduled_minutes"],
            row["difference_minutes"],
            percent,
            row["review_label"] or "",
        ]))
    body = "\ufeff" + "\n".join(lines) + "\n"
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="work-time.csv"', "Cache-Control": "private, no-store"},
    )
