"""HR evaluations. Employees never receive private notes."""

import csv
import io
import json
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.time import format_pkt, now_utc
from app.models.employee import Employee
from app.models.hr_evaluation import HREvaluation
from app.models.hr_evaluation_revision import HREvaluationRevision
from app.models.user import User
from app.services.activity_log import ActivityLogService
from app.services.notifications import NotificationService

SHARED_FIELDS = ("score", "comments", "evidence", "strengths", "improvements", "goals", "criteria_json", "period_start", "period_end")


def _criteria(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return rows if isinstance(rows, list) else []


def _name(db: Session, user_id: int) -> str:
    user = db.get(User, user_id)
    if user and user.employee_id:
        employee = db.get(Employee, user.employee_id)
        if employee and employee.name:
            return employee.name
    return user.email if user else "Evaluator"


def _stored_work_time(row: HREvaluation) -> dict | None:
    raw = getattr(row, "work_time_json", None)
    if not raw:
        return None
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _save_work_time(db: Session, row: HREvaluation) -> None:
    from app.services.work_time import period_summary

    row.work_time_json = json.dumps(period_summary(db, row.employee_id, row.period_start, row.period_end), sort_keys=True)


def evaluation_view(db: Session, row: HREvaluation, *, private: bool) -> dict:
    payload = {
        "id": row.id,
        "employee_id": row.employee_id,
        "evaluator": _name(db, row.evaluator_id),
        "period_start": str(row.period_start),
        "period_end": str(row.period_end),
        "period": f"{row.period_start} – {row.period_end}",
        "score": row.score,
        "comments": row.comments,
        "evidence": row.evidence,
        "strengths": row.strengths,
        "improvements": row.improvements,
        "goals": row.goals,
        "criteria": _criteria(row.criteria_json),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "created_label": format_pkt(row.created_at) if row.created_at else None,
        "viewed_at": row.viewed_at.isoformat() if row.viewed_at else None,
        "viewed": bool(row.viewed_at),
        "unread": row.viewed_at is None,
        "updated": bool(row.updated_at) and (row.viewed_at is None or (row.updated_at and row.viewed_at < row.updated_at)),
        "version": int(getattr(row, "version", 1) or 1),
        "work_time": _stored_work_time(row),
    }
    if private:
        payload["private_notes"] = row.private_notes
    return payload


def _notify(db: Session, row: HREvaluation) -> None:
    employee = db.get(Employee, row.employee_id)
    if not employee:
        return
    user = db.query(User).filter(User.employee_id == employee.id, User.is_active.is_(True)).first()
    if not user:
        return
    evaluator = _name(db, row.evaluator_id)
    period = f"{row.period_start} to {row.period_end}"
    NotificationService(db).create(
        user.id,
        "Performance evaluation",
        f"{evaluator} added a performance evaluation for {period}",
        "evaluation",
        f"/employee/performance?evaluation={row.id}",
    )
    row.notified_at = now_utc()


def create_evaluation(db: Session, actor: User, payload) -> HREvaluation:
    if payload.period_end < payload.period_start:
        raise HTTPException(status_code=400, detail="The review period end is before the start")
    row = HREvaluation(
        employee_id=payload.employee_id,
        evaluator_id=actor.id,
        period_start=payload.period_start,
        period_end=payload.period_end,
        score=payload.score,
        comments=payload.comments,
        evidence=payload.evidence,
        strengths=getattr(payload, "strengths", None),
        improvements=getattr(payload, "improvements", None),
        goals=getattr(payload, "goals", None),
        criteria_json=json.dumps(getattr(payload, "criteria", None) or []),
        private_notes=getattr(payload, "private_notes", None) if str(actor.role) == "admin" else None,
    )
    db.add(row)
    db.flush()
    _save_work_time(db, row)
    ActivityLogService(db).performance_review(actor, row)
    _notify(db, row)
    return row


def _snapshot(row: HREvaluation) -> dict:
    return {field: getattr(row, field) if field not in {"period_start", "period_end"} else str(getattr(row, field)) for field in (*SHARED_FIELDS, "private_notes")}


def update_evaluation(db: Session, actor: User, evaluation_id: int, payload) -> HREvaluation:
    row = db.get(HREvaluation, evaluation_id)
    if not row:
        raise HTTPException(status_code=404, detail="Evaluation not found")
    from app.services.revisions import bump_version

    if str(actor.role) != "admin" and row.evaluator_id != actor.id:
        raise HTTPException(status_code=403, detail="You can only edit an evaluation you created")
    before = _snapshot(row)
    material_before = _material(row)
    for field in ("score", "comments", "evidence", "strengths", "improvements", "goals", "private_notes"):
        if hasattr(payload, field) and getattr(payload, field) is not None:
            setattr(row, field, getattr(payload, field))
    if getattr(payload, "criteria", None) is not None:
        row.criteria_json = json.dumps(payload.criteria)
    if getattr(payload, "period_start", None):
        row.period_start = payload.period_start
    if getattr(payload, "period_end", None):
        row.period_end = payload.period_end
    after = _snapshot(row)
    changes = [field for field in after if before.get(field) != after.get(field)]
    if not changes:
        return row
    bump_version(row, getattr(payload, "version", None))
    if "period_start" in changes or "period_end" in changes or not row.work_time_json:
        _save_work_time(db, row)
    row.updated_at = now_utc()
    db.add(
        HREvaluationRevision(
            evaluation_id=row.id,
            editor_id=actor.id,
            summary=", ".join(changes),
            snapshot_json=json.dumps({"before": before, "after": after}, default=str),
        )
    )
    ActivityLogService(db).record(
        action_type="performance_review_revised",
        entity_type="hr_evaluation",
        entity_id=row.id,
        actor_id=actor.id,
        target_employee_id=row.employee_id,
        metadata={"changes": changes},
    )
    if _material(row) != material_before:
        row.viewed_at = None
        _notify_update(db, row)
    return row


def _material(row: HREvaluation) -> tuple:
    def clean(value):
        return " ".join(str(value or "").split())

    return (row.score, clean(row.comments), clean(row.strengths), clean(row.improvements), clean(row.goals), row.criteria_json, str(row.period_start), str(row.period_end))


def _notify_update(db: Session, row: HREvaluation) -> None:
    employee = db.get(Employee, row.employee_id)
    if not employee:
        return
    user = db.query(User).filter(User.employee_id == employee.id, User.is_active.is_(True)).first()
    if not user:
        return
    evaluator = _name(db, row.evaluator_id)
    period = f"{row.period_start} to {row.period_end}"
    NotificationService(db).create(
        user.id,
        "Performance evaluation updated",
        f"{evaluator} updated a performance evaluation for {period}",
        "evaluation",
        f"/employee/performance?evaluation={row.id}",
    )


def mark_viewed(db: Session, user: User, evaluation_id: int) -> HREvaluation:
    row = db.get(HREvaluation, evaluation_id)
    if not row or not user.employee_id or row.employee_id != user.employee_id:
        raise HTTPException(status_code=403, detail="You can only open your own evaluation")
    if row.viewed_at is None:
        row.viewed_at = now_utc()
        ActivityLogService(db).record(
            action_type="performance_review_viewed",
            entity_type="hr_evaluation",
            entity_id=row.id,
            actor_id=user.id,
            target_employee_id=row.employee_id,
        )
    return row


def latest_for_employee(db: Session, employee_id: int) -> dict | None:
    row = (
        db.query(HREvaluation)
        .filter(HREvaluation.employee_id == employee_id)
        .order_by(HREvaluation.created_at.desc(), HREvaluation.id.desc())
        .first()
    )
    if not row:
        return None
    view = evaluation_view(db, row, private=False)
    excerpt = (row.comments or row.strengths or "").strip()
    view["excerpt"] = excerpt[:140]
    return view


def history(db: Session, employee_id: int, *, private: bool) -> list[dict]:
    rows = (
        db.query(HREvaluation)
        .filter(HREvaluation.employee_id == employee_id)
        .order_by(HREvaluation.created_at.desc(), HREvaluation.id.desc())
        .all()
    )
    views = []
    for index, row in enumerate(rows):
        item = evaluation_view(db, row, private=private)
        previous = rows[index + 1].score if index + 1 < len(rows) else None
        item["change"] = None if previous is None else round(row.score - previous, 1)
        views.append(item)
    return views


def employee_summaries(db: Session) -> list[dict]:
    employees = db.query(Employee).filter(Employee.status == "active").order_by(Employee.name).all()
    result = []
    for employee in employees:
        rows = (
            db.query(HREvaluation)
            .filter(HREvaluation.employee_id == employee.id)
            .order_by(HREvaluation.created_at.desc(), HREvaluation.id.desc())
            .all()
        )
        latest = rows[0] if rows else None
        previous = rows[1].score if len(rows) > 1 else None
        trend = "none"
        if latest and previous is not None:
            trend = "up" if latest.score > previous else "down" if latest.score < previous else "flat"
        result.append(
            {
                "employee_id": employee.id,
                "name": employee.name,
                "team": employee.department.name if getattr(employee, "department", None) else None,
                "latest_score": latest.score if latest else None,
                "latest_date": format_pkt(latest.created_at) if latest and latest.created_at else None,
                "count": len(rows),
                "trend": trend,
                "status": "No evaluation" if not latest else ("Unseen" if latest.viewed_at is None else "Seen"),
            }
        )
    return result


def csv_cell(value) -> str:
    text = "" if value is None else str(value)
    if text[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def history_csv(db: Session, employee_id: int) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Period start", "Period end", "Evaluator", "Score", "Viewed", "Created PKT", "Comments"])
    for row in history(db, employee_id, private=False):
        writer.writerow(
            [
                csv_cell(row["period_start"]),
                csv_cell(row["period_end"]),
                csv_cell(row["evaluator"]),
                csv_cell(row["score"]),
                csv_cell("Seen" if row["viewed"] else "Unseen"),
                csv_cell(row["created_label"]),
                csv_cell(row["comments"]),
            ]
        )
    return buffer.getvalue()


def revisions(db: Session, evaluation_id: int) -> list[dict]:
    rows = (
        db.query(HREvaluationRevision)
        .filter(HREvaluationRevision.evaluation_id == evaluation_id)
        .order_by(HREvaluationRevision.created_at.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "editor": _name(db, row.editor_id),
            "summary": row.summary,
            "created_label": format_pkt(row.created_at),
        }
        for row in rows
    ]
