from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import now_utc
from app.database import Base


class PresenceDay(Base):
    """Server clock for one employee on one Pakistan date. Client timestamps are not stored."""

    __tablename__ = "presence_days"
    __table_args__ = (UniqueConstraint("employee_id", "work_date", name="uq_presence_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    last_input_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_signal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_source: Mapped[str | None] = mapped_column(String(20))
    last_engagement_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ping_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkSegment(Base):
    __tablename__ = "work_segments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    attendance_record_id: Mapped[int | None] = mapped_column(ForeignKey("attendance_records.id"), index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WeeklyReportFile(Base):
    __tablename__ = "weekly_report_files"
    __table_args__ = (UniqueConstraint("employee_id", "week_start", name="uq_weekly_report"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    week_start: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(180), nullable=False)
    frozen: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    delete_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    content: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
