from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.time import today_pkt, week_start_pkt
from app.database import get_db
from app.models.employee import Employee
from app.models.user import User
from app.services.attendance_insights import allowed_employee_ids, chart_series, schedule_board, week_pack
from app.services.presence import PresenceService
from app.services.weekly_report import WeeklyReportService, purge_expired

router = APIRouter(tags=["presence"])


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    activity: bool = False
    visibility: str = "visible"
    source: str = "portal"
    screen: str = "unknown"


class EngageIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    visible: bool = False
    focused: bool = False
    interacted: bool = False


def _employee(user: User, db: Session) -> Employee:
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="You cannot view this attendance")
    employee = db.get(Employee, user.employee_id)
    if not employee:
        raise HTTPException(status_code=403, detail="You cannot view this attendance")
    return employee


@router.post("/api/employee/presence/heartbeat")
def heartbeat(payload: HeartbeatIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    snapshot = PresenceService(db).heartbeat(employee)
    from app.services.presence import presence_acknowledged

    snapshot["acknowledged"] = presence_acknowledged(user)
    db.commit()
    return snapshot


@router.post("/api/employee/presence/engage")
def engage(payload: EngageIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    snapshot = PresenceService(db).engage(employee, payload.visible, payload.focused, payload.interacted)
    from app.services.presence import presence_acknowledged

    snapshot["acknowledged"] = presence_acknowledged(user)
    db.commit()
    return snapshot


@router.get("/api/employee/presence")
def presence(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    employee = _employee(user, db)
    service = PresenceService(db)
    snapshot = service.snapshot(employee, user=user)
    snapshot["timeline"] = service.timeline(employee.id, date.fromisoformat(snapshot["work_date"]) if snapshot.get("work_date") else today_pkt())
    db.commit()
    return snapshot


@router.post("/api/employee/presence/break/start")
def start_break(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    snapshot = PresenceService(db).start_break(_employee(user, db), user)
    db.commit()
    return snapshot


@router.post("/api/employee/presence/break/end")
def end_break(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    snapshot = PresenceService(db).end_break(_employee(user, db), user)
    db.commit()
    return snapshot


@router.post("/api/employee/presence/acknowledge")
def acknowledge(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    PresenceService(db).acknowledge(user)
    db.commit()
    from app.core.auth_cache import invalidate_user

    invalidate_user(user.email, user.id)
    return {"acknowledged": True, "presence_acknowledged": True}


@router.get("/api/attendance/charts")
def charts(
    start: date,
    end: date,
    employee_id: int | None = Query(default=None, gt=0),
    team: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return chart_series(db, user, start, end, employee_id, team)


@router.get("/api/attendance/schedule-board")
def board(
    week: date | None = None,
    team_lead_id: int | None = Query(default=None, gt=0),
    search: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return schedule_board(db, user, week or today_pkt(), team_lead_id, search)


@router.get("/api/attendance/week-stats")
def week_stats(
    week: date | None = None,
    employee_id: int = Query(gt=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user.role != "admin" and user.employee_id != employee_id:
        from app.services.hierarchy import HierarchyService

        reports = set(HierarchyService(db).report_ids(user.employee_id or 0))
        if employee_id not in reports:
            raise HTTPException(status_code=403, detail="That employee is outside your team")
    employee = db.get(Employee, employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    return week_pack(db, employee, week or today_pkt())


@router.get("/api/reports/weekly")
def weekly_pdf(
    employee_id: int = Query(gt=0),
    week: date | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    purge_expired(db)
    filename, content = WeeklyReportService(db).pdf_for(user, employee_id, week or today_pkt())
    db.commit()
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "private, no-store"},
    )


@router.get("/api/reports/weekly.zip")
def weekly_zip(
    week: date | None = None,
    team: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    purge_expired(db)
    content, failures = WeeklyReportService(db).zip_for(user, week or today_pkt(), team)
    db.commit()
    name = f"Reports_Week_{week_start_pkt(week or today_pkt()).isoformat()}.zip"
    return Response(
        content=content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
            "X-Report-Failures": str(len(failures)),
        },
    )
