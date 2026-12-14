from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.core.time import now_utc


class AttendanceRecord(Base):
    __tablename__ = "attendance_records"
    __table_args__ = (
        Index("ix_attendance_emp_date", "employee_id", "work_date", unique=True),
        Index("ix_attendance_work_date", "work_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    scheduled_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scheduled_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scheduled_start_time: Mapped[str | None] = mapped_column(String(5))
    scheduled_end_time: Mapped[str | None] = mapped_column(String(5))
    weekly_schedule_id: Mapped[int | None] = mapped_column(Integer)
    grace_minutes: Mapped[int | None] = mapped_column(Integer)
    minutes_late: Mapped[int | None] = mapped_column(Integer)
    minutes_short: Mapped[int | None] = mapped_column(Integer)
    overtime_minutes: Mapped[int | None] = mapped_column(Integer)
    unscheduled_day: Mapped[bool] = mapped_column(Boolean, default=False)
    pre_schedule: Mapped[bool | None] = mapped_column(Boolean)
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(30), default="incomplete")
    check_in_status: Mapped[str | None] = mapped_column(String(30))
    check_out_status: Mapped[str | None] = mapped_column(String(30))
    total_minutes: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    late_checkout: Mapped[bool] = mapped_column(Boolean, default=False)
    counted_minutes: Mapped[int | None] = mapped_column(Integer)
    unverified_minutes: Mapped[int | None] = mapped_column(Integer)
    review_status: Mapped[str | None] = mapped_column(String(20))
    is_corrected: Mapped[bool] = mapped_column(default=False)
    corrected_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    correction_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

    employee: Mapped["Employee"] = relationship(back_populates="attendance_records")
    time_sessions: Mapped[list["TimeSession"]] = relationship(back_populates="attendance_record")
