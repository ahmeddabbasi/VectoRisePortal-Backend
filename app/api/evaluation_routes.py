from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_admin, require_employee
from app.database import get_db
from app.models.employee import Employee
from app.models.hr_evaluation import HREvaluation
from app.models.user import User
from app.schemas.hrm import HREvaluationUpdate
from app.services.evaluations import (
    employee_summaries,
    evaluation_view,
    history,
    history_csv,
    mark_viewed,
    revisions,
    update_evaluation,
)
from app.services.hierarchy import HierarchyService

router = APIRouter(tags=["evaluations"])


def _employee_user(db: Session, user: User) -> Employee:
    if not user.employee_id:
        raise HTTPException(status_code=403, detail="No employee record")
    employee = db.get(Employee, user.employee_id)
    if not employee:
        raise HTTPException(status_code=403, detail="No employee record")
    return employee


@router.get("/api/employee/evaluations")
def my_evaluations(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    employee = _employee_user(db, user)
    return history(db, employee.id, private=False)


@router.post("/api/employee/evaluations/{evaluation_id}/view")
def view_evaluation(evaluation_id: int, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    row = mark_viewed(db, user, evaluation_id)
    db.commit()
    return evaluation_view(db, row, private=False)


@router.get("/api/team/reports/{employee_id}/evaluations")
def team_evaluations(employee_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    HierarchyService(db).require_leads(user, employee_id)
    if user.role != "admin" and user.employee_id == employee_id:
        raise HTTPException(status_code=403, detail="You can only do this for employees you lead")
    return history(db, employee_id, private=False)


@router.get("/api/admin/evaluations/summary")
def evaluation_summary(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return employee_summaries(db)


@router.get("/api/admin/evaluations/employee/{employee_id}")
def employee_evaluation_page(employee_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    employee = db.get(Employee, employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    rows = history(db, employee_id, private=True)
    scores = [row["score"] for row in rows]
    average = round(sum(scores) / len(scores), 1) if scores else None
    from app.models.performance_score import PerformanceScore
    from app.services.performance import scored_total

    latest_score = (
        db.query(PerformanceScore)
        .filter(PerformanceScore.employee_id == employee_id)
        .order_by(PerformanceScore.period_end.desc(), PerformanceScore.id.desc())
        .first()
    )
    return {
        "employee": {"id": employee.id, "name": employee.name, "team": employee.department.name if employee.department else None},
        "latest": rows[0] if rows else None,
        "history": rows[1:] if rows else [],
        "chart": [{"label": row["period_end"], "score": row["score"]} for row in reversed(rows)],
        "average": average,
        "trend": rows[0]["change"] if rows else None,
        "automatic_score": scored_total(latest_score) if latest_score else None,
        "automatic_period": str(latest_score.period_end) if latest_score else None,
        "revisions": {row["id"]: revisions(db, row["id"]) for row in rows},
    }


@router.put("/api/admin/evaluations/{evaluation_id}")
def edit_evaluation(evaluation_id: int, payload: HREvaluationUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    row = update_evaluation(db, admin, evaluation_id, payload)
    db.commit()
    return evaluation_view(db, row, private=True)


@router.put("/api/team/evaluations/{evaluation_id}")
def edit_own_evaluation(evaluation_id: int, payload: HREvaluationUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    payload.private_notes = None
    row = update_evaluation(db, user, evaluation_id, payload)
    db.commit()
    return evaluation_view(db, row, private=False)


@router.get("/api/admin/evaluations/compare")
def compare_evaluations(left: int = Query(...), right: int = Query(...), db: Session = Depends(get_db), _: User = Depends(require_admin)):
    first = db.get(HREvaluation, left)
    second = db.get(HREvaluation, right)
    if not first or not second or first.employee_id != second.employee_id:
        raise HTTPException(status_code=404, detail="Choose two evaluations for the same employee")
    a = evaluation_view(db, first, private=True)
    b = evaluation_view(db, second, private=True)
    return {"left": a, "right": b, "score_delta": round(b["score"] - a["score"], 1)}


@router.get("/api/admin/evaluations/employee/{employee_id}/history.csv")
def evaluation_csv(employee_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    body = history_csv(db, employee_id)
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="evaluations.csv"', "Cache-Control": "private, no-store"},
    )
