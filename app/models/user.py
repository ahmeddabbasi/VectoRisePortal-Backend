from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.core.time import now_utc


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="employee")
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id"), unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sales_access: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_review_tasks: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    presence_ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    presence_policy_version: Mapped[str | None] = mapped_column(String(20))
    verified_notification_email: Mapped[str | None] = mapped_column(String(255))
    notification_email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notification_prefs: Mapped[str | None] = mapped_column(String(200), default="tasks,schedules,attendance,reviews,reports,system")

    employee: Mapped["Employee | None"] = relationship(back_populates="user")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user")
