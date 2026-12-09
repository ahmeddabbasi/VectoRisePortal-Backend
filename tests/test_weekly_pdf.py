import io
import os
import time
import unittest
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite:///C:/Users/ahmed/AppData/Local/Temp/vectorise-weekly-pdf.db")
os.environ.setdefault("SEED_DATABASE", "false")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("ENABLE_SYNC_SCHEDULER", "false")

from pypdf import PdfReader

from app.services.weekly_pdf import REPORT_MARK, ensure_fonts
from app.services.weekly_report import render_pdf

ROOT = Path(__file__).resolve().parents[1] / "samples" / "weekly-reports"
WEEK = "2026-11-23"


def _text(content: bytes) -> str:
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _pages(content: bytes) -> int:
    return len(PdfReader(io.BytesIO(content)).pages)


def _fonts(content: bytes) -> set[str]:
    names = set()
    reader = PdfReader(io.BytesIO(content))
    for page in reader.pages:
        fonts = (page.get("/Resources") or {}).get("/Font") or {}
        for item in fonts.values():
            names.add(str(item.get_object().get("/BaseFont")))
    return names


def _day(offset: int, **extra) -> dict:
    day = date.fromisoformat(WEEK) + timedelta(days=offset)
    base = {
        "date": day.isoformat(),
        "shift": "—",
        "check_in": "—",
        "check_out": "—",
        "worked_minutes": 0,
        "break_minutes": 0,
        "idle_minutes": 0,
        "status": "no_schedule",
        "minutes_late": 0,
        "minutes_short": 0,
        "scheduled_minutes": 0,
        "scheduled_start_minutes": None,
        "check_in_minutes": None,
        "check_out_minutes": None,
        "grace_minutes": 0,
        "unscheduled": False,
    }
    base.update(extra)
    return base


def _pack(name: str, days: list[dict], tasks: dict | None = None, projects: list | None = None, score: dict | None = None) -> dict:
    summary = {"present": 0, "late": 0, "absent": 0, "on_leave": 0, "early": 0, "worked_minutes": 0, "idle_minutes": 0, "break_minutes": 0, "scheduled_minutes": 0, "days_present": 0, "punctuality": None}
    for day in days:
        if day["status"] in summary:
            summary[day["status"]] += 1
        summary["worked_minutes"] += day["worked_minutes"]
        summary["idle_minutes"] += day["idle_minutes"]
        summary["break_minutes"] += day["break_minutes"]
        summary["scheduled_minutes"] += day["scheduled_minutes"]
        if day["check_in"] != "—":
            summary["days_present"] += 1
    base = summary["present"] + summary["late"]
    summary["punctuality"] = round(summary["present"] / base * 100, 1) if base else None
    end = (date.fromisoformat(WEEK) + timedelta(days=6)).isoformat()
    return {
        "employee_name": name,
        "employee_code": "EMP-1001",
        "job_title": "Operations associate",
        "department": "Operations",
        "team": "Cara Lead",
        "week_start": WEEK,
        "week_end": end,
        "days": days,
        "summary": summary,
        "tasks": tasks or {"assigned": 0, "completed": 0, "on_time": 0, "overdue": 0, "average_rating": None, "reviews": [], "items": []},
        "projects": projects or [],
        "score": score or {"stored": False, "final_score": None, "components": [], "weeks": [], "adjustments": 0, "deductions": 0},
        "provisional": False,
        "generated_at": "9 Dec 2026, 8:40 PM PKT",
    }


def _score(final: float, auto: float, deductions: float, previous: float | None) -> dict:
    components = [
        {"key": "attendance", "label": "Attendance", "score": 90, "weight": 25},
        {"key": "task_completion", "label": "Tasks completed", "score": 80, "weight": 30},
        {"key": "deadline", "label": "Deadlines", "score": 75, "weight": 20},
        {"key": "schedule", "label": "Schedule submission", "score": 100, "weight": 15},
        {"key": "evaluation", "label": "Evaluation", "score": 88, "weight": 10},
    ]
    start = date.fromisoformat(WEEK)
    weeks = []
    for offset in range(7, -1, -1):
        day = start - timedelta(days=7 * offset)
        value = None if offset in {5, 3} else round(final - offset, 2)
        if offset == 0:
            value = final
        weeks.append({"week_start": day.isoformat(), "final_score": value})
    return {
        "stored": True,
        "final_score": final,
        "auto_score": auto,
        "deductions": deductions,
        "adjustments": 0,
        "previous_week": previous,
        "team_average": 76.5,
        "components": components,
        "weeks": weeks,
    }


def _worked_day(offset: int, status: str = "present", late: int = 0, short: int = 0, worked: int = 480) -> dict:
    start = 9 * 60 + late
    return _day(
        offset,
        shift="09:00–17:00",
        check_in="set",
        check_out="set",
        worked_minutes=worked,
        break_minutes=20,
        idle_minutes=15,
        status=status,
        minutes_late=late,
        minutes_short=short,
        scheduled_minutes=480,
        scheduled_start_minutes=9 * 60,
        check_in_minutes=start,
        check_out_minutes=17 * 60 - short,
        grace_minutes=10,
    )


class WeeklyPdfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ROOT.mkdir(parents=True, exist_ok=True)
        ensure_fonts()
        cls.samples = {
            "strong-week": _pack(
                "José Álvarez",
                [_worked_day(index) for index in range(5)] + [_day(5, status="off_day"), _day(6, status="off_day")],
                tasks={"assigned": 4, "completed": 4, "on_time": 4, "overdue": 0, "average_rating": 4.5, "reviews": [], "items": [
                    {"title": "Close the books", "due": "2026-11-25", "status": "completed", "rating": 5, "comment": "Clear and complete"},
                    {"title": "Update the roster", "due": "2026-11-26", "status": "completed", "rating": 4, "comment": "Done"},
                ]},
                projects=[{"name": "November close", "status": "completed", "due": "27 Nov 2026, 5:00 PM PKT"}],
                score=_score(92, 94, 2, 88),
            ),
            "weak-week": _pack(
                "Bea Worker",
                [
                    _worked_day(0, "late", late=25, worked=430),
                    _worked_day(1, "late", late=40, worked=400),
                    _worked_day(2, "incomplete", short=0, worked=200),
                    _day(3, status="absent", shift="09:00–17:00", scheduled_minutes=480, scheduled_start_minutes=9 * 60),
                    _day(4, status="on_leave"),
                    _day(5, status="off_day"),
                    _day(6, status="off_day"),
                ],
                tasks={"assigned": 3, "completed": 1, "on_time": 0, "overdue": 2, "average_rating": 2, "reviews": [], "items": [
                    {"title": "Follow up", "due": "2026-11-24", "status": "overdue", "rating": 2, "comment": "Needs another pass"},
                ]},
                score=_score(36, 49, 13, 64),
            ),
            "empty-week": _pack("Empty Week", [_day(index) for index in range(7)]),
            "new-employee": _pack("New Hire", [_day(index) for index in range(7)]),
            "long-name": _pack(
                "<b>Injected</b> & Co José Álvarez-München " + ("Northwind Operations " * 4),
                [_worked_day(index % 5, "unscheduled" if index == 2 else "present") for index in range(5)] + [_day(5, status="off_day"), _day(6, status="off_day")],
                tasks={
                    "assigned": 15,
                    "completed": 6,
                    "on_time": 4,
                    "overdue": 3,
                    "average_rating": 3,
                    "reviews": [],
                    "items": [
                        {"title": f"Task number {index} " + ("very long title " * 8), "due": "2026-11-27", "status": "completed" if index < 6 else "overdue", "rating": 3, "comment": "Comment " * 12}
                        for index in range(15)
                    ],
                },
                projects=[{"name": f"Project {index}", "status": "active", "due": "No due time"} for index in range(10)],
                score=_score(81, 81, 0, None),
            ),
            "unscheduled-check-in": _pack(
                "Walk In",
                [_day(0, status="unscheduled", check_in="set", check_out="set", worked_minutes=180, unscheduled=True, check_in_minutes=11 * 60, check_out_minutes=14 * 60)]
                + [_day(index) for index in range(1, 7)],
            ),
        }
        cls.files = {}
        for name, pack in cls.samples.items():
            started = time.perf_counter()
            content = render_pdf(pack)
            elapsed = time.perf_counter() - started
            cls.files[name] = (content, elapsed)
            (ROOT / f"{name}.pdf").write_bytes(content)

    def test_samples_are_bounded_and_repeatable(self):
        for name, (content, elapsed) in self.files.items():
            self.assertTrue(content.startswith(b"%PDF"), name)
            self.assertIn(REPORT_MARK, content, name)
            self.assertLess(len(content), 500_000, name)
            self.assertLess(elapsed, 3, name)
            self.assertGreaterEqual(_pages(content), 4, name)
            self.assertLessEqual(_pages(content), 8, name)
            fonts = _fonts(content)
            self.assertTrue(any("Jakarta" in font for font in fonts), fonts)
            again = _text(render_pdf(self.samples[name]))
            self.assertEqual(_text(content), again, name)

    def test_empty_and_edge_copy(self):
        empty = _text(self.files["empty-week"][0])
        self.assertIn("No attendance in this week", empty)
        self.assertIn("No tasks in this week", empty)
        self.assertIn("No projects", empty)
        self.assertIn("No data this week", empty)
        self.assertIn("No stored score for this period.", empty)
        long_text = " ".join(_text(self.files["long-name"][0]).split())
        self.assertIn("José Álvarez", long_text)
        self.assertIn("<b>Injected</b> & Co", long_text)
        self.assertIn("+3 more", long_text)
        self.assertIn("+2 more", long_text)
        walk = _text(self.files["unscheduled-check-in"][0])
        self.assertIn("Unscheduled", walk)
        strong = " ".join(_text(self.files["strong-week"][0]).split())
        self.assertIn("José Álvarez", strong)
        self.assertIn("Excellent", strong)
        self.assertIn("92", strong)
        weak = _text(self.files["weak-week"][0])
        self.assertIn("Critical", weak)
        self.assertIn("Stored penalty", weak)
        self.assertIn("No manual adjustments are recorded.", weak)
        self.assertIn("Late arrivals on", weak)
        self.assertIn("Missed check-out", weak)


if __name__ == "__main__":
    unittest.main()
