"""Attendance evaluation from the snapshot stored on each record. History is not re-read from later schedules."""

from datetime import date, datetime, time

BUCKETS = (
    "present",
    "late",
    "absent",
    "incomplete",
    "early",
    "unscheduled",
    "on_leave",
    "off_day",
    "no_schedule",
)


def _minutes_between(start: str | None, end: str | None) -> int:
    if not start or not end or len(start) < 4 or len(end) < 4:
        return 0
    try:
        start_clock = time.fromisoformat(start[:5])
        end_clock = time.fromisoformat(end[:5])
    except ValueError:
        return 0
    start_at = datetime.combine(date.min, start_clock)
    end_at = datetime.combine(date.min, end_clock)
    minutes = int((end_at - start_at).total_seconds() // 60)
    if minutes <= 0:
        minutes += 24 * 60
    return minutes


def classify(record) -> str:
    status = (getattr(record, "status", None) or "").lower()
    if status == "on_leave":
        return "on_leave"
    if status == "absent":
        return "absent"
    if getattr(record, "unscheduled_day", False):
        return "unscheduled"
    scheduled = bool(getattr(record, "scheduled_start_time", None) and getattr(record, "scheduled_end_time", None))
    if not scheduled and not getattr(record, "check_in_at", None):
        return "no_schedule"
    if status == "incomplete" or (getattr(record, "check_in_at", None) and not getattr(record, "check_out_at", None)):
        return "incomplete"
    if status == "late" or (getattr(record, "minutes_late", None) or 0) > 0:
        return "late"
    if status == "early" or (getattr(record, "minutes_short", None) or 0) > 0:
        return "early"
    if getattr(record, "check_in_at", None) or status == "on_time":
        return "present"
    if scheduled:
        return "off_day"
    return "no_schedule"


def empty_counts() -> dict[str, int]:
    return {bucket: 0 for bucket in BUCKETS}


def add_counts(target: dict[str, int], bucket: str) -> None:
    target[bucket] = target.get(bucket, 0) + 1


def build_views(rows: list[dict]) -> dict:
    """Both views are built from the same rows, so their period totals match."""
    totals = empty_counts()
    by_employee: dict[int, dict] = {}
    by_day: dict[str, dict] = {}
    for row in rows:
        bucket = row["bucket"]
        add_counts(totals, bucket)
        employee = by_employee.setdefault(
            row["employee_id"],
            {
                "employee_id": row["employee_id"],
                "employee_name": row["employee_name"],
                "counts": empty_counts(),
                "worked_minutes": 0,
                "scheduled_minutes": 0,
                "on_time": 0,
                "late_for_punctuality": 0,
                "days": [],
            },
        )
        add_counts(employee["counts"], bucket)
        employee["worked_minutes"] += row["worked_minutes"]
        employee["scheduled_minutes"] += row["scheduled_minutes"]
        if bucket == "present":
            employee["on_time"] += 1
        if bucket == "late":
            employee["late_for_punctuality"] += 1
        employee["days"].append(row)
        day = by_day.setdefault(
            row["work_date"],
            {"work_date": row["work_date"], "counts": empty_counts(), "records": []},
        )
        add_counts(day["counts"], bucket)
        day["records"].append(row)

    employees = []
    for employee in by_employee.values():
        denominator = employee["on_time"] + employee["late_for_punctuality"]
        employee["punctuality"] = round(employee["on_time"] / denominator * 100, 1) if denominator else None
        employee["days"].sort(key=lambda item: item["work_date"], reverse=True)
        employees.append(employee)
    days = [by_day[key] for key in sorted(by_day, reverse=True)]
    return {"totals": totals, "employees": employees, "days": days}


def csv_cell(value) -> str:
    text = "" if value is None else str(value)
    if text[:1] in {"=", "+", "-", "@", "\t", "\r"}:
        text = "'" + text
    if any(mark in text for mark in {",", '"', "\n", "\r"}):
        text = '"' + text.replace('"', '""') + '"'
    return text
