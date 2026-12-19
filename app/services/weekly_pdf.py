"""Vector weekly performance PDF. Figures are passed in; this module only draws them."""

import io
import math
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.colors import Color, HexColor, white
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.core.time import format_duration, format_pkt, now_utc

REPORT_MARK = b"VRReport 4"
TASK_CAP = 12
PROJECT_CAP = 8

NAVY = HexColor("#0F1C2E")
BLUE = HexColor("#0F7EF5")
BLUE_DEEP = HexColor("#0A3D8F")
BLUE_SOFT = HexColor("#8EC6F8")
MUTED = HexColor("#536788")
PAPER = HexColor("#F4F8FB")
BORDER = HexColor("#CFDCE7")
ZEBRA = HexColor("#F4F8FB")
HEADER_BG = HexColor("#E7F0F8")
CRITICAL = HexColor("#C4453A")
TRACK = HexColor("#E1EAF2")
GRACE = Color(15 / 255, 126 / 255, 245 / 255, alpha=0.16)

LEFT = 14 * mm
RIGHT = 14 * mm
TOP = 22 * mm
BOTTOM = 16 * mm
PAGE_W, PAGE_H = A4

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

STATUS = {
    "present": ("circle", "On time"),
    "late": ("triangle", "Late"),
    "absent": ("square", "Absent"),
    "incomplete": ("diamond", "Missed check-out"),
    "early": ("ring", "Left early"),
    "on_leave": ("dash", "Leave"),
    "off_day": ("dash", "Off"),
    "no_schedule": ("open", "No schedule"),
    "unscheduled": ("plus", "Unscheduled"),
}

_FONTS = False


def ensure_fonts() -> None:
    global _FONTS
    if _FONTS:
        return
    try:
        pdfmetrics.getFont("Jakarta")
        _FONTS = True
        return
    except KeyError:
        pass
    folder = Path(__file__).resolve().parents[1] / "assets" / "fonts"
    pdfmetrics.registerFont(TTFont("Jakarta", str(folder / "PlusJakartaSans-Regular.ttf")))
    pdfmetrics.registerFont(TTFont("Jakarta-Bold", str(folder / "PlusJakartaSans-Bold.ttf")))
    pdfmetrics.registerFontFamily("Jakarta", normal="Jakarta", bold="Jakarta-Bold", italic="Jakarta", boldItalic="Jakarta-Bold")
    _FONTS = True


def build_weekly_pdf(pack: dict) -> bytes:
    ensure_fonts()
    meta = {
        "week_line": _week_line(pack),
        "provisional": bool(pack.get("provisional")),
        "generated": f"Generated on {pack.get('generated_at') or format_pkt(now_utc())}",
    }
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=LEFT,
        rightMargin=RIGHT,
        topMargin=TOP,
        bottomMargin=BOTTOM,
        title="Weekly Performance Report",
        author="VectoRise LLC",
        subject="VRReport 4",
    )
    doc.build(_story(pack, doc.width), canvasmaker=lambda filename, **kwargs: _ReportCanvas(filename, meta=meta, **kwargs))
    return buffer.getvalue()


def _story(pack: dict, width: float) -> list:
    styles = _styles()
    score = pack.get("score") or {}
    summary = pack.get("summary") or {}
    tasks = pack.get("tasks") or {}
    days = pack.get("days") or []
    story: list = []

    info_width = width - 176
    photo = pack.get("photo") if isinstance(pack.get("photo"), (bytes, bytearray)) else None
    text_width = info_width - (16 * mm) if photo else info_width
    identity = [
        Paragraph(escape(clean(pack.get("employee_name"), 90)), styles["name"]),
        Spacer(1, 4),
        Paragraph(
            "<br/>".join(
                [
                    f"Designation: {escape(clean(pack.get('job_title'), 70))}",
                    f"Team: {escape(clean(pack.get('department') or '—', 70))}",
                    f"Team lead: {escape(clean(pack.get('team') or '—', 70))}",
                    f"Employee ID: {escape(clean(pack.get('employee_code') or '—', 40))}",
                ]
            ),
            styles["body"],
        ),
        Spacer(1, 6),
        _change_row(score, styles, text_width),
    ]
    if photo:
        identity = Table(
            [[Portrait(bytes(photo)), identity]],
            colWidths=[16 * mm, max(40, info_width - 16 * mm)],
        )
        identity.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (0, 0), 6),
            ("RIGHTPADDING", (1, 0), (1, 0), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
    hero = Table([[ScoreRing(score.get("final_score") if score.get("stored") else None), identity]], colWidths=[148, width - 148])
    hero.setStyle(_card_style())
    story.append(hero)
    story.append(Spacer(1, 8))
    story.append(_kpi_table(summary, tasks, width))
    story.append(Spacer(1, 6))
    story.append(Paragraph(_count_line(summary), styles["body"]))
    story.append(Spacer(1, 10))
    story.append(Paragraph("Days this week", styles["caption"]))
    story.append(WeekStrip(days, width))
    story.append(PageBreak())

    attendance = [Paragraph("Attendance", styles["section"])]
    if _empty_attendance(pack):
        attendance.append(Paragraph("No attendance in this week", styles["body"]))
    attendance.append(_attendance_table(days, width))
    story.append(KeepTogether(attendance))
    story.append(Spacer(1, 8))
    story.append(KeepTogether([Paragraph("Worked hours and scheduled hours", styles["caption"]), GroupedBars(days, width)]))
    story.append(Spacer(1, 6))
    story.append(KeepTogether([Paragraph("Check-in time and scheduled start", styles["caption"]), LollipopChart(days, width)]))
    story.append(Spacer(1, 6))
    story.append(KeepTogether([Paragraph("Worked, idle and manual break", styles["caption"]), StackedBars(days, width)]))
    if int((pack.get("summary") or {}).get("legacy_minutes") or 0) > 0:
        story.append(Paragraph("Earlier idle used the previous method and is shown as history only. It is not included in these totals.", styles["caption"]))
    story.append(PageBreak())

    story.append(Paragraph("Performance", styles["section"]))
    if not score.get("stored"):
        story.append(Paragraph("No stored score for this period.", styles["body"]))
    components = score.get("components") or []
    if components:
        story.append(KeepTogether([
            Paragraph("Score by component", styles["caption"]),
            ComponentBars(components, width),
            Spacer(1, 4),
            _component_table(components, width),
        ]))
    story.append(Spacer(1, 8))
    story.append(Paragraph("Automatic deductions", styles["caption"]))
    story.extend(_deduction_block(score, styles, width))
    story.append(Paragraph("Manual adjustments", styles["caption"]))
    story.append(Paragraph("No manual adjustments are recorded.", styles["body"]))
    if score.get("stored"):
        story.append(Spacer(1, 4))
        story.append(Paragraph(_equation(score), styles["body"]))
    story.append(Spacer(1, 8))
    story.append(KeepTogether([
        Paragraph("Final score, last 8 weeks", styles["caption"]),
        TrendChart(score.get("weeks") or [], score.get("team_average"), width),
        Paragraph("The shaded week is this report. A dashed line is the team average when other stored scores exist.", styles["note"]),
    ]))
    story.append(PageBreak())

    story.append(Paragraph("Work output", styles["section"]))
    story.append(Paragraph(
        f"Assigned {int(tasks.get('assigned') or 0)} · Completed {int(tasks.get('completed') or 0)} · "
        f"On time {int(tasks.get('on_time') or 0)} · Completed late {int(tasks.get('completed_late') or 0)} · Overdue {int(tasks.get('overdue') or 0)}",
        styles["body"],
    ))
    items = list(tasks.get("items") or [])
    if not tasks.get("assigned"):
        story.append(Paragraph("No tasks in this week", styles["body"]))
    else:
        shown = items[:TASK_CAP]
        story.append(Spacer(1, 4))
        story.append(_task_table(shown, width))
        extra = len(items) - len(shown)
        if extra > 0:
            story.append(Paragraph(f"+{extra} more", styles["note"]))
    counts = _status_counts(items)
    story.append(Spacer(1, 6))
    story.append(KeepTogether([Paragraph("Task status", styles["caption"]), DonutChart(counts, width)]))
    story.append(Spacer(1, 8))
    story.append(Paragraph("Projects", styles["caption"]))
    projects = list(pack.get("projects") or [])
    if not projects:
        story.append(Paragraph("No projects", styles["body"]))
    else:
        shown = projects[:PROJECT_CAP]
        story.append(_project_table(shown, width))
        extra = len(projects) - len(shown)
        if extra > 0:
            story.append(Paragraph(f"+{extra} more", styles["note"]))
    story.append(Spacer(1, 12))
    story.append(CondPageBreak(110))
    story.append(Paragraph("Highlights and attention points", styles["section"]))
    for line in _highlights(pack, score):
        story.append(Paragraph(f"–  {escape(clean(line, 220))}", styles["body"]))
    story.append(Spacer(1, 8))
    notes = Table(
        [[Paragraph("Reviewer notes", styles["caption"])], [Paragraph(" ", styles["body"])]],
        colWidths=[width],
        rowHeights=[16, 46],
    )
    notes.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), white),
        ("BOX", (0, 0), (-1, -1), 0.4, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story.append(notes)
    return story


def _styles() -> dict[str, ParagraphStyle]:
    common = dict(fontName="Jakarta", textColor=NAVY, alignment=TA_LEFT)
    return {
        "name": ParagraphStyle("name", fontName="Jakarta-Bold", fontSize=16, leading=20, textColor=NAVY),
        "section": ParagraphStyle("section", fontName="Jakarta-Bold", fontSize=13, leading=16, textColor=NAVY, spaceAfter=4, keepWithNext=True),
        "body": ParagraphStyle("body", fontSize=9, leading=12, **common),
        "caption": ParagraphStyle("caption", fontName="Jakarta-Bold", fontSize=9, leading=12, textColor=NAVY, spaceBefore=2, spaceAfter=3, keepWithNext=True),
        "note": ParagraphStyle("note", fontSize=8, leading=11, textColor=MUTED),
        "kpi_label": ParagraphStyle("kpi_label", fontSize=7.5, leading=9, textColor=MUTED),
        "kpi_value": ParagraphStyle("kpi_value", fontName="Jakarta-Bold", fontSize=11, leading=14, textColor=NAVY),
        "th": ParagraphStyle("th", fontName="Jakarta-Bold", fontSize=7.5, leading=9, textColor=NAVY),
        "td": ParagraphStyle("td", fontSize=7.5, leading=9, textColor=NAVY),
    }


def _card_style() -> TableStyle:
    return TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PAPER),
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ])


def _kpi_table(summary: dict, tasks: dict, width: float) -> Table:
    styles = _styles()
    punctuality = summary.get("punctuality")
    rating = tasks.get("average_rating")
    assigned = int(tasks.get("assigned") or 0)
    cards = [
        ("Punctuality", "No punctuality data" if punctuality is None else f"{_num(punctuality)}%"),
        ("Days present", str(int(summary.get("days_present") or 0))),
        ("Worked / scheduled", f"{_compact(summary.get('worked_minutes'))} / {_compact(summary.get('scheduled_minutes'))}"),
        ("Tasks on time", "No tasks" if assigned == 0 else f"{int(tasks.get('on_time') or 0)} / {assigned}"),
        ("Review rating", "No reviews" if rating is None else f"{_num(rating)} / 5"),
        ("Idle / break", f"{_compact(summary.get('idle_minutes'))} / {_compact(summary.get('break_minutes'))}"),
    ]
    rows = []
    for start in (0, 3):
        rows.append([
            [Paragraph(escape(label), styles["kpi_label"]), Paragraph(escape(value), styles["kpi_value"])]
            for label, value in cards[start:start + 3]
        ])
    table = Table(rows, colWidths=[width / 3] * 3)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), white),
        ("BOX", (0, 0), (-1, -1), 0.4, BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return table


def _attendance_table(days: list[dict], width: float) -> Table:
    styles = _styles()
    headers = ["Date", "Shift", "In", "Out", "Worked", "Break", "Idle", "Status", "Late", "Short"]
    data = [[Paragraph(text, styles["th"]) for text in headers]]
    for day in days:
        data.append([
            Paragraph(escape(_short_day(day.get("date") or "")), styles["td"]),
            Paragraph(escape(clean(day.get("shift") or "—", 18)), styles["td"]),
            Paragraph(escape(_shown_clock(day, "check_in")), styles["td"]),
            Paragraph(escape(_shown_clock(day, "check_out")), styles["td"]),
            Paragraph(escape(format_duration(int(day.get("worked_minutes") or 0)) or "0h 0m"), styles["td"]),
            Paragraph(escape(format_duration(int(day.get("break_minutes") or 0)) or "0h 0m"), styles["td"]),
            Paragraph(escape(format_duration(int(day.get("idle_minutes") or 0)) or "0h 0m"), styles["td"]),
            StatusLabel(day.get("status") or "no_schedule"),
            Paragraph(str(int(day.get("minutes_late") or 0)), styles["td"]),
            Paragraph(str(int(day.get("minutes_short") or 0)), styles["td"]),
        ])
    if len(data) == 1:
        data.append([Paragraph("No data this week", styles["td"])] + [Paragraph("—", styles["td"])] * 9)
    weights = [70, 58, 52, 52, 48, 44, 40, 92, 30, 32]
    scale = width / sum(weights)
    table = Table(data, colWidths=[item * scale for item in weights], repeatRows=1)
    commands = [
        ("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
        ("FONTNAME", (0, 0), (-1, 0), "Jakarta-Bold"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, BORDER),
        ("LINEBELOW", (0, 1), (-1, -2), 0.2, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("ALIGN", (4, 1), (6, -1), "RIGHT"),
        ("ALIGN", (8, 1), (9, -1), "RIGHT"),
    ]
    for index in range(1, len(data)):
        if index % 2 == 0:
            commands.append(("BACKGROUND", (0, index), (-1, index), ZEBRA))
    table.setStyle(TableStyle(commands))
    return table


def _component_table(components: list[dict], width: float) -> Table:
    styles = _styles()
    header = [Paragraph(text, styles["th"]) for text in ("Component", "Score", "Weight", "Contribution")]
    rows = [header]
    for item in components:
        weight = item.get("weight")
        score = item.get("score")
        contribution = "—"
        if isinstance(score, (int, float)) and isinstance(weight, (int, float)):
            contribution = _num(round(float(score) * float(weight) / 100, 2))
        rows.append([
            Paragraph(escape(clean(item.get("label"), 32)), styles["td"]),
            Paragraph(_num(score) if isinstance(score, (int, float)) else "—", styles["td"]),
            Paragraph(f"{_num(weight)}%" if isinstance(weight, (int, float)) else "—", styles["td"]),
            Paragraph(contribution, styles["td"]),
        ])
    table = Table(rows, colWidths=[width * 0.4, width * 0.2, width * 0.2, width * 0.2], repeatRows=1)
    table.setStyle(_data_style(len(rows)))
    return table


def _task_table(items: list[dict], width: float) -> Table:
    styles = _styles()
    rows = [[Paragraph(text, styles["th"]) for text in ("Task", "Due", "Status", "Rating", "Review comment")]]
    for item in items:
        rating = item.get("rating")
        rows.append([
            Paragraph(escape(clean(item.get("title"), 48)), styles["td"]),
            Paragraph(escape(_due(item.get("due"))), styles["td"]),
            Paragraph(escape(_phrase(item.get("status"))), styles["td"]),
            Paragraph("—" if rating is None else f"{_num(rating)} / 5", styles["td"]),
            Paragraph(escape(clean(item.get("comment") or "—", 42)), styles["td"]),
        ])
    weights = [0.32, 0.16, 0.16, 0.12, 0.24]
    table = Table(rows, colWidths=[width * item for item in weights], repeatRows=1)
    table.setStyle(_data_style(len(rows)))
    return table


def _project_table(projects: list[dict], width: float) -> Table:
    styles = _styles()
    rows = [[Paragraph(text, styles["th"]) for text in ("Project", "Due", "Status")]]
    for project in projects:
        rows.append([
            Paragraph(escape(clean(project.get("name"), 48)), styles["td"]),
            Paragraph(escape(clean(project.get("due") or "No due time", 32)), styles["td"]),
            Paragraph(escape(_phrase(project.get("status"))), styles["td"]),
        ])
    table = Table(rows, colWidths=[width * 0.5, width * 0.28, width * 0.22], repeatRows=1)
    table.setStyle(_data_style(len(rows)))
    return table


def _deduction_block(score: dict, styles: dict, width: float) -> list:
    if not score.get("stored"):
        return [Paragraph("No deduction reasons are stored.", styles["body"])]
    deductions = float(score.get("deductions") or 0)
    if deductions == 0:
        return [Paragraph("No deduction reasons are stored.", styles["body"]), Paragraph("Net deductions 0", styles["note"])]
    rows = [[Paragraph(text, styles["th"]) for text in ("Date", "Reason", "Points")]]
    rows.append([
        Paragraph("—", styles["td"]),
        Paragraph("Stored penalty. No separate reason was recorded.", styles["td"]),
        Paragraph(_num(deductions), styles["td"]),
    ])
    table = Table(rows, colWidths=[width * 0.2, width * 0.6, width * 0.2], repeatRows=1)
    table.setStyle(_data_style(len(rows)))
    return [table, Paragraph(f"Net deductions {_num(deductions)}", styles["note"])]


def _data_style(row_count: int) -> TableStyle:
    commands = [
        ("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, BORDER),
        ("LINEBELOW", (0, 1), (-1, -2), 0.2, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for index in range(1, row_count):
        if index % 2 == 0:
            commands.append(("BACKGROUND", (0, index), (-1, index), ZEBRA))
    return TableStyle(commands)


def _change_row(score: dict, styles: dict, width: float) -> Table:
    direction = "none"
    if score.get("stored") and score.get("previous_week") is not None and score.get("final_score") is not None:
        delta = float(score["final_score"]) - float(score["previous_week"])
        direction = "up" if delta > 0 else "down" if delta < 0 else "flat"
    text = Paragraph(escape(_change_text(score)), styles["body"])
    table = Table([[Arrow(direction), text]], colWidths=[16, max(40, width - 16)])
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    return table


class _ReportCanvas(canvas.Canvas):
    def __init__(self, *args, meta=None, **kwargs):
        self.meta = meta or {}
        self._saved_page_states = []
        super().__init__(*args, **kwargs)
        self.setTitle("Weekly Performance Report")
        self.setAuthor("VectoRise LLC")
        self.setSubject("VRReport 4")
        self.setCreator("VRReport 4")

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        count = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._chrome(count)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def _chrome(self, count: int) -> None:
        self.saveState()
        band = 18 * mm
        self.setFillColor(NAVY)
        self.rect(0, PAGE_H - band, PAGE_W, band, stroke=0, fill=1)
        logo = 13 * mm
        logo_x = 8 * mm
        logo_y = PAGE_H - (band + logo) / 2
        _draw_logo(self, logo_x, logo_y, logo)
        self.setFont("Jakarta-Bold", 11)
        word_x = logo_x + logo + 2.6 * mm
        word_y = PAGE_H - band / 2 - 3.2
        self.setFillColor(white)
        self.drawString(word_x, word_y, "Vecto")
        word_x += self.stringWidth("Vecto", "Jakarta-Bold", 11)
        self.setFillColor(Color(1, 1, 1, alpha=0.8))
        self.drawString(word_x, word_y, "Rise")
        week = self.meta.get("week_line") or ""
        if self.meta.get("provisional"):
            week = f"{week}  ·  Provisional" if week else "Provisional"
        self.setFillColor(white)
        self.setFont("Jakarta", 8)
        self.drawRightString(PAGE_W - 12 * mm, PAGE_H - 7 * mm, "Weekly Performance Report")
        self.setFillColor(Color(1, 1, 1, alpha=0.8))
        self.setFont("Jakarta", 7.5)
        self.drawRightString(PAGE_W - 12 * mm, PAGE_H - 11.6 * mm, week[:90])
        self.setFillColor(HexColor("#E7EEF5"))
        self.rect(0, 0, PAGE_W, 12 * mm, stroke=0, fill=1)
        self.setFillColor(MUTED)
        self.setFont("Jakarta", 7.5)
        self.drawString(12 * mm, 5 * mm, self.meta.get("generated") or "")
        self.drawCentredString(PAGE_W / 2, 5 * mm, "Confidential. For internal use only.")
        self.drawRightString(PAGE_W - 12 * mm, 5 * mm, f"Page {self.getPageNumber()} of {count}")
        self.setFillColor(HexColor("#E7EEF5"))
        self.setFont("Helvetica", 1)
        self.drawString(2, 2, "VRReport 4")
        self.restoreState()


class WeekStrip(Flowable):
    def __init__(self, days: list[dict], width: float):
        super().__init__()
        self.days = days
        self.width = width
        self.height = 62

    def draw(self):
        if not self.days:
            _empty_panel(self.canv, self.width, self.height, "No data this week")
            return
        slot = self.width / len(self.days)
        for index, day in enumerate(self.days):
            kind, label = STATUS.get(day.get("status") or "", ("open", _phrase(day.get("status"))))
            color = CRITICAL if day.get("status") in {"absent", "incomplete"} else NAVY
            x = slot * index
            self.canv.setFillColor(white)
            self.canv.setStrokeColor(BORDER)
            self.canv.roundRect(x + 2, 2, slot - 4, 56, 3, stroke=1, fill=1)
            self.canv.setFillColor(MUTED)
            self.canv.setFont("Jakarta", 7)
            self.canv.drawCentredString(x + slot / 2, 44, _weekday(day.get("date")))
            _draw_mark(self.canv, x + slot / 2 - 3.5, 28, kind, color, 7)
            self.canv.setFillColor(NAVY)
            self.canv.setFont("Jakarta", 6)
            self.canv.drawCentredString(x + slot / 2, 12, _strip_label(label))


class ScoreRing(Flowable):
    def __init__(self, score):
        super().__init__()
        self.score = score
        self.width = 132
        self.height = 108

    def draw(self):
        canvas_ = self.canv
        cx, cy, radius = 66, 62, 34
        canvas_.setStrokeColor(TRACK)
        canvas_.setLineWidth(7)
        canvas_.setLineCap(1)
        canvas_.circle(cx, cy, radius, stroke=1, fill=0)
        kind, label, color = _band(self.score)
        if isinstance(self.score, (int, float)):
            extent = 360 * max(0, min(100, float(self.score))) / 100
            canvas_.setStrokeColor(color)
            if extent >= 359.9:
                canvas_.circle(cx, cy, radius, stroke=1, fill=0)
            elif extent > 0.5:
                canvas_.arc(cx - radius, cy - radius, cx + radius, cy + radius, 90, -extent)
        canvas_.setFillColor(NAVY)
        canvas_.setFont("Jakarta-Bold", 16)
        canvas_.drawCentredString(cx, cy - 5, _num(self.score) if self.score is not None else "—")
        canvas_.setFont("Jakarta", 8)
        label_width = canvas_.stringWidth(label, "Jakarta", 8)
        start = cx - (label_width + 12) / 2
        _draw_mark(canvas_, start, 6, kind, color, 7)
        canvas_.setFillColor(NAVY)
        canvas_.drawString(start + 11, 7, label)


class Portrait(Flowable):
    def __init__(self, data: bytes):
        super().__init__()
        self.data = data
        self.size = 14 * mm
        self.width = self.size
        self.height = self.size

    def draw(self):
        try:
            image = ImageReader(io.BytesIO(self.data))
        except Exception:
            return
        canvas_ = self.canv
        canvas_.saveState()
        path = canvas_.beginPath()
        path.circle(self.size / 2, self.size / 2, self.size / 2)
        canvas_.clipPath(path, stroke=0, fill=0)
        canvas_.drawImage(image, 0, 0, self.size, self.size, preserveAspectRatio=True, anchor="c", mask="auto")
        canvas_.restoreState()
        canvas_.setStrokeColor(BORDER)
        canvas_.setLineWidth(0.6)
        canvas_.circle(self.size / 2, self.size / 2, self.size / 2, stroke=1, fill=0)


class Arrow(Flowable):
    def __init__(self, direction: str):
        super().__init__()
        self.direction = direction
        self.width = 14
        self.height = 12

    def draw(self):
        if self.direction == "none":
            return
        canvas_ = self.canv
        canvas_.setStrokeColor(NAVY)
        canvas_.setLineWidth(1.2)
        canvas_.setLineCap(1)
        if self.direction == "up":
            canvas_.line(7, 2, 7, 10)
            canvas_.line(7, 10, 4, 6)
            canvas_.line(7, 10, 10, 6)
        elif self.direction == "down":
            canvas_.line(7, 10, 7, 2)
            canvas_.line(7, 2, 4, 6)
            canvas_.line(7, 2, 10, 6)
        else:
            canvas_.line(2, 6, 11, 6)
            canvas_.line(11, 6, 8, 9)
            canvas_.line(11, 6, 8, 3)


class StatusLabel(Flowable):
    def __init__(self, status: str):
        super().__init__()
        self.kind, self.label = STATUS.get(status, ("open", _phrase(status)))
        self.color = CRITICAL if status in {"absent", "incomplete"} else NAVY
        self.width = 88
        self.height = 10

    def draw(self):
        _draw_mark(self.canv, 0, 1.5, self.kind, self.color, 6)
        self.canv.setFillColor(NAVY)
        self.canv.setFont("Jakarta", 7)
        self.canv.drawString(9, 2, self.label[:18])


class GroupedBars(Flowable):
    def __init__(self, days: list[dict], width: float):
        super().__init__()
        self.days = days
        self.width = width
        self.height = 132

    def draw(self):
        values = []
        for day in self.days:
            values.append(_hours(day.get("worked_minutes")))
            values.append(_hours(_scheduled(day)))
        if not values or max(values) <= 0:
            _empty_panel(self.canv, self.width, self.height, "No data this week")
            return
        _legend(self.canv, self.width, self.height - 12, [("Worked", BLUE, "solid"), ("Scheduled", BLUE_DEEP, "hatch")])
        ticks, top = _scale(max(values) * 1.08)
        left, bottom, plot_w, plot_h = 28, 20, self.width - 36, self.height - 42
        _axis(self.canv, left, bottom, plot_w, plot_h, ticks, top, "h")
        slot = plot_w / len(self.days)
        bar = min(9, slot * 0.28)
        for index, day in enumerate(self.days):
            center = left + slot * index + slot / 2
            worked = _hours(day.get("worked_minutes"))
            scheduled = _hours(_scheduled(day))
            _bar(self.canv, center - bar - 1, bottom, bar, plot_h * worked / top, BLUE, "solid", _num(worked) if worked else "")
            _bar(self.canv, center + 1, bottom, bar, plot_h * scheduled / top, BLUE_DEEP, "hatch", _num(scheduled) if scheduled else "")
            self.canv.setFillColor(MUTED)
            self.canv.setFont("Jakarta", 7)
            self.canv.drawCentredString(center, 6, _weekday(day.get("date")))


class LollipopChart(Flowable):
    def __init__(self, days: list[dict], width: float):
        super().__init__()
        self.days = days
        self.width = width
        self.height = 136

    def draw(self):
        times = []
        for day in self.days:
            for key in ("scheduled_start_minutes", "check_in_minutes"):
                if isinstance(day.get(key), int):
                    times.append(day[key])
            if isinstance(day.get("scheduled_start_minutes"), int):
                times.append(day["scheduled_start_minutes"] + int(day.get("grace_minutes") or 0))
        if not times:
            _empty_panel(self.canv, self.width, self.height, "No data this week")
            return
        low = max(0, min(times) - 45)
        high = min(24 * 60, max(times) + 45)
        if high - low < 180:
            extra = 180 - (high - low)
            low = max(0, low - extra / 2)
            high = min(24 * 60, low + 180)
        _legend(self.canv, self.width, self.height - 12, [("Check-in", BLUE, "solid"), ("Scheduled start", BLUE_DEEP, "dash"), ("Grace window", BLUE, "tint"), ("Unscheduled", NAVY, "plus")])
        left, bottom, plot_w, plot_h = 42, 20, self.width - 50, self.height - 42
        _time_axis(self.canv, left, bottom, plot_w, plot_h, low, high)
        slot = plot_w / max(1, len(self.days))
        span = high - low

        def y_of(minute: int) -> float:
            return bottom + plot_h * (minute - low) / span

        for index, day in enumerate(self.days):
            center = left + slot * index + slot / 2
            start = day.get("scheduled_start_minutes")
            arrival = day.get("check_in_minutes")
            grace = int(day.get("grace_minutes") or 0)
            if isinstance(start, int) and grace > 0:
                self.canv.setFillColor(GRACE)
                self.canv.rect(center - 7, y_of(start), 14, max(2, y_of(min(high, start + grace)) - y_of(start)), stroke=0, fill=1)
            if isinstance(start, int):
                self.canv.setStrokeColor(BLUE_DEEP)
                self.canv.setLineWidth(1.2)
                self.canv.line(center - 8, y_of(start), center + 8, y_of(start))
            if isinstance(start, int) and isinstance(arrival, int):
                self.canv.setStrokeColor(MUTED)
                self.canv.setLineWidth(1)
                self.canv.line(center, y_of(start), center, y_of(arrival))
            if isinstance(arrival, int):
                kind = "plus" if day.get("unscheduled") or day.get("status") == "unscheduled" else "circle"
                _draw_mark(self.canv, center - 3.5, y_of(arrival) - 3.5, kind, BLUE, 7)
            self.canv.setFillColor(MUTED)
            self.canv.setFont("Jakarta", 7)
            self.canv.drawCentredString(center, 6, _weekday(day.get("date")))


class StackedBars(Flowable):
    def __init__(self, days: list[dict], width: float):
        super().__init__()
        self.days = days
        self.width = width
        self.height = 128

    def draw(self):
        totals = [
            _hours(day.get("worked_minutes")) + _hours(day.get("idle_minutes")) + _hours(day.get("break_minutes"))
            for day in self.days
        ]
        if not totals or max(totals) <= 0:
            _empty_panel(self.canv, self.width, self.height, "No data this week")
            return
        _legend(self.canv, self.width, self.height - 12, [("Worked", BLUE, "solid"), ("Idle", MUTED, "hatch"), ("Manual break", BLUE_DEEP, "dots")])
        ticks, top = _scale(max(totals) * 1.08)
        left, bottom, plot_w, plot_h = 28, 20, self.width - 36, self.height - 40
        _axis(self.canv, left, bottom, plot_w, plot_h, ticks, top, "h")
        slot = plot_w / len(self.days)
        bar = min(14, slot * 0.45)
        for index, day in enumerate(self.days):
            center = left + slot * index + slot / 2
            cursor = bottom
            for key, color, pattern in (
                ("worked_minutes", BLUE, "solid"),
                ("idle_minutes", MUTED, "hatch"),
                ("break_minutes", BLUE_DEEP, "dots"),
            ):
                height = plot_h * _hours(day.get(key)) / top
                if height <= 0:
                    continue
                _bar(self.canv, center - bar / 2, cursor, bar, height, color, pattern, "")
                cursor += height
            self.canv.setFillColor(MUTED)
            self.canv.setFont("Jakarta", 7)
            self.canv.drawCentredString(center, 6, _weekday(day.get("date")))


class ComponentBars(Flowable):
    def __init__(self, components: list[dict], width: float):
        super().__init__()
        self.components = components
        self.width = width
        self.height = 20 * max(1, len(components)) + 4

    def draw(self):
        label_w = 118
        value_w = 36
        bar_w = self.width - label_w - value_w - 8
        for index, item in enumerate(self.components):
            y = self.height - 16 - index * 20
            score = item.get("score")
            portion = 0 if not isinstance(score, (int, float)) else max(0, min(100, float(score))) / 100
            self.canv.setFillColor(NAVY)
            self.canv.setFont("Jakarta", 8)
            self.canv.drawString(0, y + 2, clean(item.get("label"), 22))
            self.canv.setFillColor(TRACK)
            self.canv.roundRect(label_w, y, bar_w, 8, 2, stroke=0, fill=1)
            if portion:
                self.canv.setFillColor(BLUE)
                self.canv.roundRect(label_w, y, max(2, bar_w * portion), 8, 2, stroke=0, fill=1)
                _hatch(self.canv, label_w, y, bar_w * portion, 8, white, step=4)
            self.canv.setFillColor(NAVY)
            self.canv.setFont("Jakarta-Bold", 8)
            self.canv.drawRightString(self.width, y + 2, _num(score) if isinstance(score, (int, float)) else "—")


class TrendChart(Flowable):
    def __init__(self, weeks: list[dict], team_average, width: float):
        super().__init__()
        self.weeks = weeks
        self.team_average = team_average
        self.width = width
        self.height = 140

    def draw(self):
        points = [item.get("final_score") for item in self.weeks]
        if not any(isinstance(point, (int, float)) for point in points):
            _empty_panel(self.canv, self.width, self.height, "No stored scores for these weeks.")
            return
        legend = [("Final score", BLUE, "solid")]
        if isinstance(self.team_average, (int, float)):
            legend.append((f"Team average {_num(self.team_average)}", MUTED, "dash"))
        _legend(self.canv, self.width, self.height - 12, legend)
        left, bottom, plot_w, plot_h = 26, 22, self.width - 34, self.height - 44
        count = max(1, len(self.weeks))
        slot = plot_w / count
        if self.weeks:
            band_x = left + slot * (count - 1)
            self.canv.setFillColor(HexColor("#E7F2FC"))
            self.canv.rect(band_x, bottom, slot, plot_h, stroke=0, fill=1)
        _axis(self.canv, left, bottom, plot_w, plot_h, [0, 25, 50, 75, 100], 100, "")
        if isinstance(self.team_average, (int, float)):
            y = bottom + plot_h * max(0, min(100, float(self.team_average))) / 100
            self.canv.setStrokeColor(MUTED)
            self.canv.setDash(3, 2)
            self.canv.setLineWidth(1)
            self.canv.line(left, y, left + plot_w, y)
            self.canv.setDash()
        xs, ys = [], []
        for index, item in enumerate(self.weeks):
            score = item.get("final_score")
            x = left + slot * index + slot / 2
            if isinstance(score, (int, float)):
                xs.append(x)
                ys.append(bottom + plot_h * max(0, min(100, float(score))) / 100)
            else:
                self._stroke(xs, ys)
                xs, ys = [], []
            self.canv.setFillColor(NAVY if index == count - 1 else MUTED)
            self.canv.setFont("Jakarta-Bold" if index == count - 1 else "Jakarta", 6.5)
            self.canv.drawCentredString(x, 6, _month_day(item.get("week_start")))
        self._stroke(xs, ys)
        last = len(self.weeks) - 1
        for index, item in enumerate(self.weeks):
            score = item.get("final_score")
            if not isinstance(score, (int, float)):
                continue
            x = left + slot * index + slot / 2
            y = bottom + plot_h * max(0, min(100, float(score))) / 100
            if index == last:
                _draw_mark(self.canv, x - 4.5, y - 4.5, "circle", BLUE, 9)
            else:
                _draw_mark(self.canv, x - 3, y - 3, "ring", BLUE_DEEP, 6)

    def _stroke(self, xs: list[float], ys: list[float]) -> None:
        if len(xs) < 2:
            return
        self.canv.setStrokeColor(BLUE)
        self.canv.setLineWidth(1.4)
        path = self.canv.beginPath()
        path.moveTo(xs[0], ys[0])
        for x, y in zip(xs[1:], ys[1:]):
            path.lineTo(x, y)
        self.canv.drawPath(path, stroke=1, fill=0)


class DonutChart(Flowable):
    def __init__(self, counts: list[tuple[str, int]], width: float):
        super().__init__()
        self.counts = counts
        self.width = width
        self.height = 108

    def draw(self):
        total = sum(count for _, count in self.counts)
        if total <= 0:
            _empty_panel(self.canv, self.width, self.height, "No data this week")
            return
        patterns = ("solid", "hatch", "dots", "dash", "plus")
        colors = (BLUE, BLUE_DEEP, MUTED, NAVY, HexColor("#1C8AF2"))
        cx, cy, radius = 48, 52, 32
        if len(self.counts) == 1:
            self.canv.setFillColor(colors[0])
            self.canv.circle(cx, cy, radius, stroke=0, fill=1)
        else:
            start = 90
            for index, (label, count) in enumerate(self.counts):
                extent = -360 * count / total
                self.canv.setFillColor(colors[index % len(colors)])
                path = self.canv.beginPath()
                path.moveTo(cx, cy)
                path.arcTo(cx - radius, cy - radius, cx + radius, cy + radius, start, extent)
                path.close()
                self.canv.drawPath(path, stroke=0, fill=1)
                start += extent
        self.canv.setFillColor(white)
        self.canv.circle(cx, cy, 16, stroke=0, fill=1)
        self.canv.setFillColor(NAVY)
        self.canv.setFont("Jakarta-Bold", 9)
        self.canv.drawCentredString(cx, cy - 3, str(total))
        x = 108
        for index, (label, count) in enumerate(self.counts[:6]):
            y = self.height - 22 - index * 14
            _swatch(self.canv, x, y, colors[index % len(colors)], patterns[index % len(patterns)])
            self.canv.setFillColor(NAVY)
            self.canv.setFont("Jakarta", 8)
            self.canv.drawString(x + 16, y + 1, f"{_phrase(label)}  {count}")
        extra = len(self.counts) - 6
        if extra > 0:
            self.canv.setFillColor(MUTED)
            self.canv.drawString(x, 8, f"+{extra} more")


def _highlights(pack: dict, score: dict) -> list[str]:
    summary = pack.get("summary") or {}
    days = pack.get("days") or []
    tasks = pack.get("tasks") or {}
    lines = []
    if int(summary.get("days_present") or 0) == 0 and int(summary.get("worked_minutes") or 0) == 0:
        lines.append("No check-ins were recorded this week.")
    worked = [day for day in days if int(day.get("worked_minutes") or 0) > 0]
    if worked:
        best = max(worked, key=lambda day: (int(day.get("worked_minutes") or 0), day.get("date") or ""))
        lines.append(f"Best day: {_short_day(best.get('date'))}, {format_duration(int(best.get('worked_minutes') or 0))} worked.")
    late_days = [day for day in days if day.get("status") == "late" or int(day.get("minutes_late") or 0) > 0]
    if len(late_days) >= 2:
        lines.append(f"Late arrivals on {len(late_days)} days.")
    missed = [day for day in days if day.get("status") == "incomplete"]
    if missed:
        lines.append(f"Missed check-out on {len(missed)} day{'s' if len(missed) != 1 else ''}.")
    unscheduled = [day for day in days if day.get("status") == "unscheduled" or day.get("unscheduled")]
    if unscheduled:
        lines.append(f"Checked in on {len(unscheduled)} day{'s' if len(unscheduled) != 1 else ''} without a scheduled shift.")
    overdue = int(tasks.get("overdue") or 0)
    if overdue:
        lines.append(f"Overdue tasks: {overdue}.")
    punctuality = summary.get("punctuality")
    if isinstance(punctuality, (int, float)) and punctuality >= 90 and not late_days:
        lines.append(f"Punctuality {_num(punctuality)}% with no late arrivals.")
    if not score.get("stored"):
        lines.append("No stored score for this period.")
    if not lines:
        lines.append("No attention points for this week.")
    return lines[:6]


_LOGO = None


def _logo_image() -> ImageReader:
    global _LOGO
    if _LOGO is None:
        path = Path(__file__).resolve().parents[1] / "assets" / "brand" / "v-logo.png"
        _LOGO = ImageReader(str(path))
    return _LOGO


def _draw_logo(canvas_, x: float, y: float, size: float) -> None:
    try:
        image = _logo_image()
    except OSError:
        return
    canvas_.saveState()
    try:
        clip = canvas_.beginPath()
        clip.roundRect(x, y, size, size, 1.6 * mm)
        canvas_.clipPath(clip, stroke=0, fill=0)
        canvas_.setFillColor(HexColor("#000000"))
        canvas_.rect(x, y, size, size, stroke=0, fill=1)
        canvas_.drawImage(image, x, y, width=size, height=size, preserveAspectRatio=True, anchor="c")
    except Exception:
        return
    finally:
        canvas_.restoreState()


def _draw_mark(canvas_, x: float, y: float, kind: str, color, size: float = 7) -> None:
    canvas_.saveState()
    canvas_.setFillColor(color)
    canvas_.setStrokeColor(color)
    canvas_.setLineWidth(1)
    if kind == "circle":
        canvas_.circle(x + size / 2, y + size / 2, size / 2, stroke=0, fill=1)
    elif kind in {"ring", "open"}:
        canvas_.circle(x + size / 2, y + size / 2, max(1, size / 2 - 0.6), stroke=1, fill=0)
    elif kind == "square":
        canvas_.rect(x, y, size, size, stroke=0, fill=1)
    elif kind == "triangle":
        path = canvas_.beginPath()
        path.moveTo(x + size / 2, y + size)
        path.lineTo(x + size, y)
        path.lineTo(x, y)
        path.close()
        canvas_.drawPath(path, stroke=0, fill=1)
    elif kind == "diamond":
        path = canvas_.beginPath()
        path.moveTo(x + size / 2, y + size)
        path.lineTo(x + size, y + size / 2)
        path.lineTo(x + size / 2, y)
        path.lineTo(x, y + size / 2)
        path.close()
        canvas_.drawPath(path, stroke=0, fill=1)
    elif kind == "plus":
        canvas_.setLineWidth(1.2)
        canvas_.line(x + size / 2, y + 1, x + size / 2, y + size - 1)
        canvas_.line(x + 1, y + size / 2, x + size - 1, y + size / 2)
    else:
        canvas_.setLineWidth(1.3)
        canvas_.line(x, y + size / 2, x + size, y + size / 2)
    canvas_.restoreState()


def _bar(canvas_, x, y, width, height, color, pattern: str, label: str) -> None:
    if height <= 0:
        return
    canvas_.setFillColor(color)
    canvas_.rect(x, y, width, height, stroke=0, fill=1)
    if pattern == "hatch":
        _hatch(canvas_, x, y, width, height, white, step=3)
    elif pattern == "dots":
        _dots(canvas_, x, y, width, height, white)
    if label and height >= 9:
        canvas_.setFillColor(NAVY)
        canvas_.setFont("Jakarta", 6)
        canvas_.drawCentredString(x + width / 2, y + height + 2, label)


def _hatch(canvas_, x, y, width, height, color, step: float = 3) -> None:
    canvas_.saveState()
    path = canvas_.beginPath()
    path.rect(x, y, width, height)
    canvas_.clipPath(path, stroke=0, fill=0)
    canvas_.setStrokeColor(color)
    canvas_.setLineWidth(0.4)
    start = y - width
    while start < y + height:
        canvas_.line(x, start, x + width, start + width)
        start += step
    canvas_.restoreState()


def _dots(canvas_, x, y, width, height, color) -> None:
    canvas_.saveState()
    path = canvas_.beginPath()
    path.rect(x, y, width, height)
    canvas_.clipPath(path, stroke=0, fill=0)
    canvas_.setFillColor(color)
    step = 4
    row = 0
    cursor_y = y + 2
    while cursor_y < y + height:
        cursor_x = x + 2 + (2 if row % 2 else 0)
        while cursor_x < x + width:
            canvas_.circle(cursor_x, cursor_y, 0.6, stroke=0, fill=1)
            cursor_x += step
        cursor_y += step
        row += 1
    canvas_.restoreState()


def _swatch(canvas_, x, y, color, pattern: str) -> None:
    canvas_.setFillColor(color)
    canvas_.roundRect(x, y, 10, 8, 1, stroke=0, fill=1)
    if pattern == "hatch":
        _hatch(canvas_, x, y, 10, 8, white, step=3)
    elif pattern == "dots":
        _dots(canvas_, x, y, 10, 8, white)
    elif pattern == "dash":
        canvas_.setStrokeColor(white)
        canvas_.setLineWidth(0.8)
        canvas_.line(x + 1, y + 4, x + 9, y + 4)
    elif pattern == "plus":
        _draw_mark(canvas_, x + 2, y + 1, "plus", white, 6)


def _legend(canvas_, width: float, y: float, items: list[tuple[str, object, str]]) -> None:
    x = 0
    for label, color, pattern in items:
        if pattern == "tint":
            canvas_.setFillColor(GRACE)
            canvas_.rect(x, y, 10, 8, stroke=0, fill=1)
            canvas_.setStrokeColor(BORDER)
            canvas_.rect(x, y, 10, 8, stroke=1, fill=0)
        elif pattern == "plus":
            _draw_mark(canvas_, x + 1, y, "plus", color, 8)
        elif pattern == "dash":
            canvas_.setStrokeColor(color)
            canvas_.setDash(3, 2)
            canvas_.setLineWidth(1.2)
            canvas_.line(x, y + 4, x + 12, y + 4)
            canvas_.setDash()
        else:
            _swatch(canvas_, x, y, color, pattern)
        canvas_.setFillColor(MUTED)
        canvas_.setFont("Jakarta", 7)
        canvas_.drawString(x + 14, y + 1, label)
        x += 14 + canvas_.stringWidth(label, "Jakarta", 7) + 12


def _scale(peak: float) -> tuple[list[float], float]:
    steps = 4
    raw = max(peak, 0.01) / steps
    power = 10 ** int(math.floor(math.log10(raw)))
    step = power
    for multiplier in (1, 2, 2.5, 5, 10):
        candidate = multiplier * power
        if candidate * steps >= peak - 1e-6:
            step = candidate
            break
    top = step * steps
    return [step * index for index in range(steps + 1)], top


def _axis(canvas_, left, bottom, plot_w, plot_h, ticks: list[float], top: float, suffix: str) -> None:
    canvas_.setStrokeColor(BORDER)
    canvas_.setLineWidth(0.6)
    canvas_.line(left, bottom, left, bottom + plot_h)
    canvas_.line(left, bottom, left + plot_w, bottom)
    canvas_.setFont("Jakarta", 6.5)
    for value in ticks:
        y = bottom + plot_h * value / top
        canvas_.setStrokeColor(HexColor("#EEF3F8"))
        canvas_.line(left, y, left + plot_w, y)
        label = "0" if value == 0 else f"{_num(value)}{suffix}"
        canvas_.setFillColor(MUTED)
        canvas_.drawRightString(left - 4, y - 2, label)


def _time_axis(canvas_, left, bottom, plot_w, plot_h, low: float, high: float) -> None:
    canvas_.setStrokeColor(BORDER)
    canvas_.setLineWidth(0.6)
    canvas_.line(left, bottom, left, bottom + plot_h)
    canvas_.line(left, bottom, left + plot_w, bottom)
    span = max(1, high - low)
    step = 30 if span <= 180 else 60 if span <= 480 else 120
    start = int(low // step) * step
    if start < low:
        start += step
    canvas_.setFont("Jakarta", 6.5)
    while start <= high + 0.1:
        y = bottom + plot_h * (start - low) / span
        canvas_.setStrokeColor(HexColor("#EEF3F8"))
        canvas_.line(left, y, left + plot_w, y)
        canvas_.setFillColor(MUTED)
        canvas_.drawRightString(left - 4, y - 2, _clock(int(start)))
        start += step


def _empty_panel(canvas_, width, height, message: str) -> None:
    canvas_.setFillColor(PAPER)
    canvas_.setStrokeColor(BORDER)
    canvas_.roundRect(0, 4, width, height - 8, 4, stroke=1, fill=1)
    canvas_.setFillColor(MUTED)
    canvas_.setFont("Jakarta", 9)
    canvas_.drawCentredString(width / 2, height / 2, message)


def _band(score) -> tuple[str, str, object]:
    if not isinstance(score, (int, float)):
        return "open", "Not calculated", MUTED
    if score >= 80:
        return "circle", "Excellent", BLUE
    if score >= 60:
        return "ring", "Good", BLUE_DEEP
    if score >= 40:
        return "triangle", "Needs attention", MUTED
    return "square", "Critical", CRITICAL


def _equation(score: dict) -> str:
    auto = float(score.get("auto_score") or 0)
    deductions = float(score.get("deductions") or 0)
    adjustments = float(score.get("adjustments") or 0)
    final = float(score.get("final_score") or 0)
    sentence = (
        f"Auto score {_num(auto)}, minus deductions {_num(deductions)}, "
        f"plus adjustments {_num(adjustments)}, equals final score {_num(final)}."
    )
    raw = round(auto - deductions + adjustments, 2)
    if raw != round(final, 2):
        sentence += " Final score is kept between 0 and 100."
    return sentence


def _change_text(score: dict) -> str:
    if not score.get("stored"):
        return "No stored score for this period."
    previous = score.get("previous_week")
    final = score.get("final_score")
    if previous is None or final is None:
        return "No previous week."
    delta = round(float(final) - float(previous), 2)
    if delta > 0:
        return f"Previous week {_num(previous)}. Up {_num(delta)}."
    if delta < 0:
        return f"Previous week {_num(previous)}. Down {_num(abs(delta))}."
    return f"Previous week {_num(previous)}. No change 0."


def _count_line(summary: dict) -> str:
    return (
        f"Present {int(summary.get('present') or 0)} · Late {int(summary.get('late') or 0)} · "
        f"Absent {int(summary.get('absent') or 0)} · Leave {int(summary.get('on_leave') or 0)} · "
        f"Early {int(summary.get('early') or 0)}"
    )


def _empty_attendance(pack: dict) -> bool:
    summary = pack.get("summary") or {}
    days = pack.get("days") or []
    return int(summary.get("worked_minutes") or 0) == 0 and all(day.get("status") in {"no_schedule", "off_day"} for day in days)


def _status_counts(items: list[dict]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for item in items:
        key = item.get("status") or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def clean(value, limit: int = 80) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str("" if value is None else value))
    text = " ".join(text.split())
    if not text:
        return "—"
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def _num(value) -> str:
    if value is None:
        return "—"
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _hours(minutes) -> float:
    return int(minutes or 0) / 60


def _compact(minutes) -> str:
    minutes = int(minutes or 0)
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes / 60:.1f}h"


def _scheduled(day: dict) -> int:
    if "scheduled_minutes" in day:
        return int(day.get("scheduled_minutes") or 0)
    shift = str(day.get("shift") or "")
    if "–" not in shift:
        return 0
    start, end = shift.split("–", 1)
    try:
        start_m = _clock_to_minutes(start)
        end_m = _clock_to_minutes(end)
    except ValueError:
        return 0
    return max(0, end_m - start_m)


def _clock_to_minutes(value: str) -> int:
    hour, minute = value.strip()[:5].split(":")
    return int(hour) * 60 + int(minute)


def _clock(minutes: int) -> str:
    minutes = int(minutes) % (24 * 60)
    hour, minute = divmod(minutes, 60)
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{minute:02d} {suffix}"


def _shown_clock(day: dict, field: str) -> str:
    if day.get(field) in {None, "", "—"}:
        return "—"
    key = "check_in_minutes" if field == "check_in" else "check_out_minutes"
    if isinstance(day.get(key), int):
        label = _clock(day[key])
        if field == "check_out" and day.get("checkout_next_day"):
            return f"{label} +1 day"
        return label
    text = str(day.get(field) or "—")
    if "," in text:
        text = text.split(",", 1)[1]
    return text.replace(" PKT", "").strip() or "—"


def _short_day(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        day = date.fromisoformat(iso[:10])
    except ValueError:
        return clean(iso, 16)
    return f"{WEEKDAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}"


def _month_day(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        day = date.fromisoformat(iso[:10])
    except ValueError:
        return ""
    return f"{day.day} {MONTHS[day.month - 1]}"


def _weekday(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return WEEKDAYS[date.fromisoformat(iso[:10]).weekday()]
    except ValueError:
        return ""


def _due(value) -> str:
    if not value:
        return "No due date"
    try:
        day = date.fromisoformat(str(value)[:10])
    except ValueError:
        return clean(value, 16)
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def _strip_label(label: str) -> str:
    short = {
        "Missed check-out": "No checkout",
        "No schedule": "No shift",
        "Left early": "Left early",
        "Unscheduled": "Unscheduled",
    }
    return short.get(label, label)


def _phrase(value) -> str:
    parts = str(value or "—").replace("-", " ").replace("_", " ").split()
    return " ".join(part.capitalize() for part in parts) or "—"


def _week_line(pack: dict) -> str:
    start = pack.get("week_start")
    end = pack.get("week_end")
    if not start or not end:
        return ""
    try:
        end_day = date.fromisoformat(str(end)[:10])
        return f"{_short_day(str(start))} – {_short_day(str(end))} {end_day.year}"
    except ValueError:
        return f"{start} – {end}"

