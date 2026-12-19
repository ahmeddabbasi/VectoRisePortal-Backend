import json
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from app.core.time import PKT, as_utc, now_utc

from app.models.attendance_record import AttendanceRecord
from app.models.employee import Employee
from app.models.enums import AttendanceStatus, TaskStatus
from app.models.hr_evaluation import HREvaluation
from app.models.performance_score import PerformanceScore
from app.models.task import Task
from app.models.work_schedule import WorkSchedule
from app.services.settings_service import SettingsService


class PerformanceService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = SettingsService(db)

    def _attendance_score(self, employee_id: int, start: date, end: date) -> tuple[float, dict]:
        records = (
            self.db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.employee_id == employee_id,
                AttendanceRecord.work_date >= start,
                AttendanceRecord.work_date <= end,
            )
            .all()
        )
        if not records:
            return 0.0, {"total_days": 0, "on_time": 0, "late": 0, "incomplete": 0}
        on_time = sum(1 for r in records if r.status == AttendanceStatus.ON_TIME)
        late = sum(1 for r in records if r.status == AttendanceStatus.LATE)
        incomplete = sum(1 for r in records if r.status == AttendanceStatus.INCOMPLETE)
        total = len(records)
        score = ((on_time + late * 0.7) / total) * 100 if total else 0
        return round(score, 2), {"total_days": total, "on_time": on_time, "late": late, "incomplete": incomplete}

    def _task_score(self, employee_id: int, start: date, end: date) -> tuple[float, dict]:
        start_at = datetime.combine(start, time.min, tzinfo=PKT)
        end_at = datetime.combine(end + timedelta(days=1), time.min, tzinfo=PKT)
        tasks = [
            task
            for task in self.db.query(Task).filter(Task.assigned_employee_id == employee_id).all()
            if task.created_at and start_at <= as_utc(task.created_at) < end_at
        ]
        if not tasks:
            return 0.0, {"assigned": 0, "completed": 0, "overdue": 0}
        completed = sum(1 for t in tasks if t.status == TaskStatus.COMPLETED)
        from app.services.task_lateness import is_overdue

        overdue = sum(1 for t in tasks if is_overdue(t))
        completion_rate = (completed / len(tasks)) * 100
        deadline_score = max(0, completion_rate - (overdue / len(tasks) * 20))
        return round(completion_rate, 2), {
            "assigned": len(tasks),
            "completed": completed,
            "overdue": overdue,
            "deadline_score": round(deadline_score, 2),
        }

    def _schedule_score(self, employee_id: int, start: date, end: date) -> tuple[float, dict]:
        schedules = (
            self.db.query(WorkSchedule)
            .filter(
                WorkSchedule.employee_id == employee_id,
                WorkSchedule.week_start >= start,
                WorkSchedule.week_start <= end,
            )
            .all()
        )
        submitted_weeks = len({s.week_start for s in schedules if s.status in {"submitted", "locked"}})
        if submitted_weeks == 0:
            return 100.0, {"submitted_weeks": 0, "expected_weeks": 0, "unrecorded": True}
        expected_weeks = max(1, (end - start).days // 7 + 1)
        score = min(100, (submitted_weeks / expected_weeks) * 100)
        return round(score, 2), {"submitted_weeks": submitted_weeks, "expected_weeks": expected_weeks, "unrecorded": False}

    def _evaluation_score(self, employee_id: int, start: date, end: date) -> tuple[float, dict]:
        evals = (
            self.db.query(HREvaluation)
            .filter(
                HREvaluation.employee_id == employee_id,
                HREvaluation.period_start >= start,
                HREvaluation.period_end <= end,
            )
            .all()
        )
        if not evals:
            return 100.0, {"count": 0, "unrecorded": True}
        avg = sum(e.score for e in evals) / len(evals)
        return round(avg, 2), {"count": len(evals), "average": round(avg, 2), "unrecorded": False}

    def calculate_score(self, employee_id: int, period_start: date, period_end: date, period_type: str = "weekly") -> PerformanceScore:
        w_att = self.settings.get_int("weight_attendance", 25)
        w_task = self.settings.get_int("weight_task_completion", 30)
        w_dead = self.settings.get_int("weight_deadline", 20)
        w_sched = self.settings.get_int("weight_schedule", 15)
        w_eval = self.settings.get_int("weight_evaluation", 10)

        att_score, att_detail = self._attendance_score(employee_id, period_start, period_end)
        task_score, task_detail = self._task_score(employee_id, period_start, period_end)
        sched_score, sched_detail = self._schedule_score(employee_id, period_start, period_end)
        eval_score, eval_detail = self._evaluation_score(employee_id, period_start, period_end)
        deadline_score = task_detail.get("deadline_score", task_score)

        total = (
            att_score * w_att / 100
            + task_score * w_task / 100
            + deadline_score * w_dead / 100
            + sched_score * w_sched / 100
            + eval_score * w_eval / 100
        )

        breakdown = {
            "weights": {
                "attendance": w_att,
                "task_completion": w_task,
                "deadline": w_dead,
                "schedule": w_sched,
                "evaluation": w_eval,
            },
            "scores": {
                "attendance": {"score": att_score, "detail": att_detail},
                "task_completion": {"score": task_score, "detail": task_detail},
                "deadline": {"score": deadline_score, "detail": task_detail},
                "schedule": {"score": sched_score, "detail": sched_detail},
                "evaluation": {"score": eval_score, "detail": eval_detail},
            },
            "formula": (
                f"({att_score}×{w_att}%)+({task_score}×{w_task}%)+"
                f"({deadline_score}×{w_dead}%)+({sched_score}×{w_sched}%)+({eval_score}×{w_eval}%)"
            ),
            "total": round(total, 2),
        }

        total_score = round(total, 2)
        record = (
            self.db.query(PerformanceScore)
            .filter(
                PerformanceScore.employee_id == employee_id,
                PerformanceScore.period_start == period_start,
                PerformanceScore.period_end == period_end,
                PerformanceScore.period_type == period_type,
            )
            .order_by(PerformanceScore.id.desc())
            .first()
        )
        if record is None:
            record = PerformanceScore(
                employee_id=employee_id,
                period_start=period_start,
                period_end=period_end,
                period_type=period_type,
            )
            self.db.add(record)
        record.attendance_score = att_score
        record.task_completion_score = task_score
        record.deadline_score = deadline_score
        record.schedule_score = sched_score
        record.evaluation_score = eval_score
        record.total_score = total_score
        record.penalties_applied = float(record.penalties_applied or 0)
        record.breakdown = json.dumps(breakdown, sort_keys=True)
        record.created_at = now_utc()
        return record

    def employee_metrics(self, employee_id: int, start: date, end: date) -> dict:
        att_score, att_detail = self._attendance_score(employee_id, start, end)
        task_score, task_detail = self._task_score(employee_id, start, end)
        sched_score, sched_detail = self._schedule_score(employee_id, start, end)
        return {
            "attendance": att_detail,
            "tasks": task_detail,
            "schedule": sched_detail,
            "attendance_score": att_score,
            "task_score": task_score,
            "schedule_score": sched_score,
        }


def _unrecorded_credit(breakdown: dict) -> tuple[float, dict]:
    """Give schedule and evaluation their full score when nothing was recorded."""
    scores = {key: dict(value) for key, value in (breakdown.get("scores") or {}).items()}
    weights = breakdown.get("weights") or {}
    credit = 0.0
    for key, default_weight in (("schedule", 15), ("evaluation", 10)):
        item = scores.get(key)
        if not item or item.get("score") is None:
            continue
        detail = dict(item.get("detail") or {})
        number = float(item["score"])
        if key == "schedule":
            unrecorded = int(detail.get("submitted_weeks") or 0) == 0 if "submitted_weeks" in detail else number == 0
        else:
            unrecorded = int(detail.get("count") or 0) == 0 if "count" in detail else number == 0 and "average" not in detail
        if not unrecorded:
            continue
        detail["unrecorded"] = True
        if number < 100:
            credit += (100.0 - number) * float(weights.get(key, default_weight)) / 100
        item["score"] = 100.0
        item["detail"] = detail
        scores[key] = item
    return round(credit, 2), scores


def scored_total(score: PerformanceScore) -> float:
    breakdown = _load_breakdown(score)
    credit, _ = _unrecorded_credit(breakdown)
    return round(float(score.total_score or 0) + credit, 2)


def presented_breakdown(score: PerformanceScore) -> str | None:
    if not score.breakdown:
        return None
    breakdown = _load_breakdown(score)
    if not breakdown and score.breakdown:
        return score.breakdown
    credit, scores = _unrecorded_credit(breakdown)
    breakdown = dict(breakdown)
    breakdown["scores"] = scores
    if breakdown.get("total") is not None:
        breakdown["total"] = round(float(breakdown["total"]) + credit, 2)
    return json.dumps(breakdown)


def _load_breakdown(score: PerformanceScore) -> dict:
    if not score.breakdown:
        return {}
    try:
        loaded = json.loads(score.breakdown)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def final_of(total: float | None, penalties: float | None) -> float:
    """Same clamp the scores page uses: auto score minus stored penalties, kept between 0 and 100."""
    return round(min(100.0, max(0.0, float(total or 0) - float(penalties or 0))), 2)


def score_view(score: PerformanceScore | None, employee: Employee, previous: float | None, period_start: date, period_end: date) -> dict:
    department = employee.department.name if employee.department else None
    base = {
        "employee_id": employee.id,
        "employee_name": employee.name,
        "department_name": department,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "adjustments": 0,
        "adjustment_notes": [],
    }
    if score is None:
        return {
            **base,
            "id": None,
            "stored": False,
            "auto_score": None,
            "deductions": 0,
            "final_score": None,
            "attendance_score": None,
            "task_on_time": None,
            "trend": None,
            "calculated_at": None,
            "components": [],
        }
    breakdown = {}
    if score.breakdown:
        try:
            breakdown = json.loads(score.breakdown)
        except json.JSONDecodeError:
            breakdown = {}
    credit, adjusted = _unrecorded_credit(breakdown)
    auto = round(float(score.total_score or 0) + credit, 2)
    deductions = round(float(score.penalties_applied or 0), 2)
    final = final_of(auto, deductions)
    components = []
    for key, label in (
        ("attendance", "Attendance"),
        ("task_completion", "Tasks completed"),
        ("deadline", "Deadlines"),
        ("schedule", "Schedule submission"),
        ("evaluation", "Evaluation"),
    ):
        item = adjusted.get(key) or {}
        components.append({"key": key, "label": label, "score": item.get("score"), "detail": item.get("detail") or {}})
    task_detail = (adjusted.get("task_completion") or {}).get("detail") or {}
    assigned = int(task_detail.get("assigned") or 0)
    completed = int(task_detail.get("completed") or 0)
    trend = None if previous is None else round(final - previous, 2)
    return {
        **base,
        "id": score.id,
        "stored": True,
        "auto_score": auto,
        "deductions": deductions,
        "final_score": final,
        "attendance_score": round(float(score.attendance_score or 0), 2),
        "task_on_time": round((completed / assigned) * 100, 2) if assigned else None,
        "trend": trend,
        "calculated_at": score.created_at.isoformat() if score.created_at else None,
        "components": components,
        "weights": (breakdown.get("weights") or {}),
    }


def stored_report_score(db: Session, employee: Employee, period_start: date, period_end: date) -> dict:
    """Read the stored weekly score. Downloading a report does not calculate a new one."""
    rows = (
        db.query(PerformanceScore)
        .filter(PerformanceScore.employee_id == employee.id, PerformanceScore.period_type == "weekly")
        .order_by(PerformanceScore.id.desc())
        .all()
    )
    by_start: dict[date, PerformanceScore] = {}
    for row in rows:
        by_start.setdefault(row.period_start, row)
    current = by_start.get(period_start) if period_end == period_start + timedelta(days=6) else None
    if current is not None and current.period_end != period_end:
        current = None
    previous_week = by_start.get(period_start - timedelta(days=7))
    previous = final_of(scored_total(previous_week), previous_week.penalties_applied) if previous_week and previous_week.period_end == period_start - timedelta(days=1) else None
    view = score_view(current, employee, previous, period_start, period_end)
    weights = view.get("weights") or {}
    for component in view["components"]:
        component["weight"] = weights.get(component["key"])
    view["previous_week"] = previous
    view["weeks"] = []
    for offset in range(7, -1, -1):
        start = period_start - timedelta(days=7 * offset)
        found = by_start.get(start)
        score = None
        if found is not None and found.period_end == start + timedelta(days=6):
            score = final_of(scored_total(found), found.penalties_applied)
        view["weeks"].append({"week_start": start.isoformat(), "final_score": score})
    view["team_average"] = _team_average(db, employee, period_start, period_end)
    return view


def _team_average(db: Session, employee: Employee, period_start: date, period_end: date) -> float | None:
    if not employee.department_id:
        return None
    peer_ids = [
        row.id
        for row in db.query(Employee.id).filter(
            Employee.department_id == employee.department_id,
            Employee.status == "active",
            Employee.id != employee.id,
        )
    ]
    if not peer_ids:
        return None
    rows = (
        db.query(PerformanceScore)
        .filter(
            PerformanceScore.employee_id.in_(peer_ids),
            PerformanceScore.period_start == period_start,
            PerformanceScore.period_end == period_end,
            PerformanceScore.period_type == "weekly",
        )
        .order_by(PerformanceScore.id.desc())
        .all()
    )
    seen: dict[int, float] = {}
    for row in rows:
        seen.setdefault(row.employee_id, final_of(scored_total(row), row.penalties_applied))
    if not seen:
        return None
    return round(sum(seen.values()) / len(seen), 2)
