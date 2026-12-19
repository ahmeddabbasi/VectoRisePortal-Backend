from pathlib import Path



from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from sqlalchemy.orm import DeclarativeBase, sessionmaker



from app.config import settings





def _normalize_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url





def _with_ssl_if_needed(url: str) -> str:

    if url.startswith("sqlite"):

        return url

    if "sslmode=" not in url and ("neon.tech" in url or "supabase.co" in url):

        sep = "&" if "?" in url else "?"

        return f"{url}{sep}sslmode=require"

    return url





_db_url = _with_ssl_if_needed(_normalize_database_url(settings.database_url))

if _db_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
else:
    connect_args = {"connect_timeout": 10}

engine = create_engine(
    _db_url,
    connect_args=connect_args,
    pool_pre_ping=False,
    pool_recycle=280,
    pool_size=8,
    max_overflow=8,
    pool_use_lifo=True,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)





class Base(DeclarativeBase):

    pass





def _stale_connection(exc: BaseException) -> bool:
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True
    if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    text_value = str(exc).lower()
    return "server closed the connection" in text_value or "connection already closed" in text_value or "ssl connection has been closed" in text_value


def get_db():
    db = SessionLocal()
    try:
        try:
            db.connection()
        except Exception as exc:
            if not _stale_connection(exc):
                raise
            db.close()
            db = SessionLocal()
            db.connection()
        yield db
    finally:
        db.close()





def _sqlite_add_column_if_missing(table: str, column: str, ddl: str):

    inspector = inspect(engine)

    if table not in inspector.get_table_names():

        return

    existing = {col["name"] for col in inspector.get_columns(table)}

    if column not in existing:

        with engine.begin() as conn:

            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))





def _ensure_read_indexes():
    statements = [
        "CREATE INDEX IF NOT EXISTS ix_work_segments_emp_date ON work_segments (employee_id, work_date)",
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_created ON notifications (user_id, created_at)",
    ]
    with engine.begin() as conn:
        for ddl in statements:
            conn.execute(text(ddl))


def _ensure_postgres_indexes():

    if _db_url.startswith("sqlite"):

        return

    indexes = [

        "CREATE INDEX IF NOT EXISTS ix_attendance_emp_date ON attendance_records (employee_id, work_date)",

        "CREATE INDEX IF NOT EXISTS ix_attendance_work_date ON attendance_records (work_date)",

        "CREATE INDEX IF NOT EXISTS ix_employees_status ON employees (status)",

        "CREATE INDEX IF NOT EXISTS ix_employees_department ON employees (department_id)",

        "CREATE INDEX IF NOT EXISTS ix_chat_participant_user ON chat_participants (user_id)",

        "CREATE INDEX IF NOT EXISTS ix_chat_participant_conv ON chat_participants (conversation_id)",

        "CREATE INDEX IF NOT EXISTS ix_chat_msg_conv_created ON chat_messages (conversation_id, created_at)",

        "CREATE INDEX IF NOT EXISTS ix_task_assignee_status ON tasks (assigned_employee_id, status)",

        "CREATE INDEX IF NOT EXISTS ix_work_segments_emp_date ON work_segments (employee_id, work_date)",

    ]

    with engine.begin() as conn:

        for ddl in indexes:

            conn.execute(text(ddl))





def _add_column_if_missing(table: str, column_ddl: str):
    column = column_ddl.split()[0]
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    names = {col["name"] for col in inspector.get_columns(table)}
    if column in names:
        return
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column_ddl}"))


def migrate_schema():

    if _db_url.startswith("sqlite"):

        _sqlite_add_column_if_missing("users", "employee_id", "employee_id INTEGER")

        _sqlite_add_column_if_missing("employees", "employee_code", "employee_code VARCHAR(50)")

        _sqlite_add_column_if_missing("employees", "phone", "phone VARCHAR(30)")

        _sqlite_add_column_if_missing("employees", "job_title", "job_title VARCHAR(100)")

        _sqlite_add_column_if_missing("employees", "department_id", "department_id INTEGER")

        _sqlite_add_column_if_missing("employees", "joining_date", "joining_date DATE")

        _sqlite_add_column_if_missing("employees", "profile_photo_url", "profile_photo_url VARCHAR(500)")

    _add_column_if_missing("users", "token_version INTEGER NOT NULL DEFAULT 0")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("users", "sales_access INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing("users", "can_review_tasks INTEGER NOT NULL DEFAULT 0")
    else:
        _add_column_if_missing("users", "sales_access BOOLEAN NOT NULL DEFAULT FALSE")
        _add_column_if_missing("users", "can_review_tasks BOOLEAN NOT NULL DEFAULT FALSE")
    _add_column_if_missing("users", "last_active_at TIMESTAMP")
    _add_column_if_missing("data_sources", "column_map TEXT")
    _add_column_if_missing("task_documents", "expires_at TIMESTAMP")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("task_documents", "content BLOB")
    else:
        _add_column_if_missing("task_documents", "content BYTEA")
    _add_column_if_missing("task_documents", "kind VARCHAR(20) NOT NULL DEFAULT 'submission'")
    _add_column_if_missing("attendance_records", "weekly_schedule_id INTEGER")
    _add_column_if_missing("attendance_records", "grace_minutes INTEGER")
    _add_column_if_missing("attendance_records", "minutes_late INTEGER")
    _add_column_if_missing("attendance_records", "minutes_short INTEGER")
    _add_column_if_missing("attendance_records", "overtime_minutes INTEGER")
    _add_column_if_missing("attendance_records", "scheduled_start_time VARCHAR(5)")
    _add_column_if_missing("attendance_records", "scheduled_end_time VARCHAR(5)")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("attendance_records", "unscheduled_day INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing("attendance_records", "pre_schedule INTEGER")
    else:
        _add_column_if_missing("attendance_records", "unscheduled_day BOOLEAN NOT NULL DEFAULT FALSE")
        _add_column_if_missing("attendance_records", "pre_schedule BOOLEAN")
    _add_column_if_missing("employees", "notification_email VARCHAR(255)")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("employees", "profile_photo BLOB")
    else:
        _add_column_if_missing("employees", "profile_photo BYTEA")
    _add_column_if_missing("employees", "profile_photo_type VARCHAR(40)")
    _add_column_if_missing("push_subscriptions", "device_label VARCHAR(80)")
    _add_column_if_missing("push_subscriptions", "platform VARCHAR(40)")
    _add_column_if_missing("users", "presence_ack_at TIMESTAMP")
    _add_column_if_missing("users", "presence_policy_version VARCHAR(20)")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("attendance_records", "late_checkout INTEGER NOT NULL DEFAULT 0")
    else:
        _add_column_if_missing("attendance_records", "late_checkout BOOLEAN NOT NULL DEFAULT FALSE")
    _add_column_if_missing("attendance_records", "counted_minutes INTEGER")
    _add_column_if_missing("attendance_records", "unverified_minutes INTEGER")
    _add_column_if_missing("attendance_records", "review_status VARCHAR(20)")
    _add_column_if_missing("presence_days", "last_source VARCHAR(20)")
    _add_column_if_missing("presence_days", "last_engagement_at TIMESTAMP")
    _add_column_if_missing("presence_days", "last_ping_at TIMESTAMP")
    _add_column_if_missing("presence_days", "return_started_at TIMESTAMP")
    _add_column_if_missing("presence_days", "reminder_for TIMESTAMP")
    _add_column_if_missing("users", "verified_notification_email VARCHAR(255)")
    _add_column_if_missing("users", "notification_email_verified_at TIMESTAMP")
    _add_column_if_missing("users", "notification_prefs VARCHAR(200)")
    _add_column_if_missing("hr_evaluations", "strengths TEXT")
    _add_column_if_missing("hr_evaluations", "improvements TEXT")
    _add_column_if_missing("hr_evaluations", "goals TEXT")
    _add_column_if_missing("hr_evaluations", "criteria_json TEXT")
    _add_column_if_missing("hr_evaluations", "private_notes TEXT")
    _add_column_if_missing("hr_evaluations", "viewed_at TIMESTAMP")
    _add_column_if_missing("hr_evaluations", "notified_at TIMESTAMP")
    _add_column_if_missing("hr_evaluations", "updated_at TIMESTAMP")
    _add_column_if_missing("hr_evaluations", "version INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing("hr_evaluations", "work_time_json TEXT")
    if _db_url.startswith("sqlite"):
        _add_column_if_missing("tasks", "completed_late INTEGER NOT NULL DEFAULT 0")
    else:
        _add_column_if_missing("tasks", "completed_late BOOLEAN NOT NULL DEFAULT FALSE")
    _add_column_if_missing("tasks", "due_date_at_completion DATE")
    _add_column_if_missing("tasks", "delay_reason TEXT")
    _add_column_if_missing("tasks", "version INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing("tasks", "edited_at TIMESTAMP")
    _add_column_if_missing("tasks", "edited_by_id INTEGER")
    _add_column_if_missing("chat_messages", "edited_at TIMESTAMP")
    _add_column_if_missing("chat_messages", "deleted_at TIMESTAMP")
    _add_column_if_missing("chat_messages", "version INTEGER NOT NULL DEFAULT 1")

    _ensure_read_indexes()
    if not _db_url.startswith("sqlite"):
        _ensure_postgres_indexes()
        _promote_timestamptz()


def _promote_timestamptz():
    """Interpret existing naive timestamps as UTC. Does not move the instant."""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                """
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND data_type = 'timestamp without time zone'
                """
            )
        ).all()
        skip = {"scheduled_start", "scheduled_end"}
        for table, column in rows:
            if column in skip:
                continue
            if not table.replace("_", "").isalnum() or not column.replace("_", "").isalnum():
                continue
            conn.execute(
                text(
                    f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE timestamptz '
                    f"""USING "{column}" AT TIME ZONE 'UTC'"""
                )
            )





def init_db():

    from app import models  # noqa: F401



    if _db_url.startswith("sqlite"):

        db_path = settings.database_url.replace("sqlite:///", "")

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    Base.metadata.create_all(bind=engine)

    migrate_schema()


