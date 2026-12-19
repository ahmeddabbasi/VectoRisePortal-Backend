import threading
import time

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.text_guard import sanitize_untrusted, valid_clock, valid_working_days



from app.models.system_setting import SystemSetting

PROCESS_TTL_SECONDS = 45.0
_process_lock = threading.Lock()
_process_map: dict[str, str] | None = None
_process_until = 0.0



DEFAULT_SETTINGS = {

    "check_in_grace_minutes": ("15", "Minutes after scheduled start for on-time check-in"),

    "check_out_grace_minutes": ("15", "Minutes after scheduled end for on-time checkout"),

    "schedule_deadline_day": ("4", "Day of week for schedule deadline (0=Mon, 4=Fri)"),

    "schedule_deadline_hour": ("17", "Hour on deadline day when schedules lock"),

    "daily_required_hours": ("8", "Required working hours per day"),

    "daily_max_hours": ("10", "Maximum working hours per day"),

    "weekly_required_hours": ("40", "Required working hours per week"),

    "weekly_max_hours": ("48", "Maximum working hours per week"),

    "default_start_time": ("09:00", "Default shift start time"),

    "default_end_time": ("17:00", "Default shift end time"),

    "default_break_minutes": ("60", "Default break duration in minutes"),

    "working_days": ("0,1,2,3,4", "Working days (0=Mon)"),

    "missed_schedule_penalty": ("5", "Performance penalty for missed schedule submission"),

    "weight_attendance": ("25", "Attendance weight %"),

    "weight_task_completion": ("30", "Task completion weight %"),

    "weight_deadline": ("20", "Deadline adherence weight %"),

    "weight_schedule": ("15", "Schedule adherence weight %"),

    "weight_evaluation": ("10", "HR evaluation weight %"),

    "incomplete_attendance_policy": ("incomplete", "Policy for missing check-in/out: incomplete or absent"),

    "oversight_inactive_days": ("7", "Days without activity before a team is inactive"),

    "oversight_task_overdue_days": ("1", "Days past the due date before admins are alerted"),

    "oversight_review_pending_days": ("3", "Days a completed task can wait for review before an alert"),

    "oversight_review_period_days": ("30", "Days between performance reviews for each direct report"),

    "schedule_gate_enabled": ("false", "Block check-in unless that day has an approved schedule"),

    "schedule_carry_over": ("false", "Reuse the previous approved week when this week has none"),

    "early_check_in_minutes": ("60", "Minutes before the scheduled start that check-in opens"),

    "min_shift_hours": ("4", "Shortest shift an employee can schedule"),

    "max_shift_hours": ("12", "Longest shift an employee can schedule"),

    "weekly_submit_deadline_weekday": ("6", "Weekday the next-week schedule is due (0=Mon, 6=Sun)"),

    "weekly_submit_deadline_time": ("21:00", "Pakistan time the next-week schedule is due"),

    "schedule_reminder_friday": ("17:00", "Friday reminder time for a missing schedule"),

    "schedule_reminder_sunday": ("18:00", "Sunday reminder time for a missing schedule"),

    "off_day_check_in": ("allow_and_flag", "Off-day check-in: allow_and_flag or block"),

    "open_checkin_policy": ("flag_incomplete", "Open check-in at day end: flag_incomplete"),

    "eod_cutoff_time": ("23:59", "Pakistan time the end-of-day attendance job runs"),

    "ios_require_home_screen": ("false", "Block the iPhone browser tab until the portal is installed"),

    "project_reminder_offsets": ("4320,1440,180,0", "Minutes before a project due time to remind people"),

    "project_overdue_daily": ("true", "Send a daily reminder after a project is overdue"),

    "project_overdue_cap": ("14", "Maximum daily overdue reminders for one due date"),

    "project_remind_owner": ("true", "Email the project owner"),

    "project_remind_members": ("true", "Email assigned project members"),

    "project_remind_lead": ("true", "Email the team lead of the owner and members"),

    "document_max_mb": ("10", "Maximum task document size in MB"),

    "document_max_per_kind": ("5", "Maximum instruction or submission files on one task"),
    "chat_file_max_mb": ("10", "Maximum chat attachment size in MB"),
    "chat_files_per_message": ("5", "Maximum files on one chat message"),
    "chat_uploads_per_minute": ("20", "Chat uploads allowed per person each minute"),
    "chat_edit_window_minutes": ("15", "Minutes a person can edit or delete their own chat message"),

    "manual_break_minutes": ("25", "Manual break allowance per Pakistan day"),
    "engagement_window_minutes": ("45", "Minutes between portal visits before idle starts"),
    "engagement_reminder_minutes": ("40", "Minutes without a visit before the reminder"),
    "engagement_confirm_seconds": ("120", "Seconds a return must last before idle ends"),
    "engagement_ping_seconds": ("60", "Minimum seconds between engagement pings"),
    "engagement_tracking_enabled": ("true", "Count idle when a checked-in employee does not visit the portal"),
    "long_shift_review_hours": ("16", "Hours after which a shift is flagged for review"),
    "late_checkout_threshold_minutes": ("60", "Minutes after the shift end before a check-out is late"),
    "overtime_cap_minutes": ("120", "Minutes after the shift end that still count as work"),
    "open_shift_buffer_minutes": ("120", "Extra minutes after the shift end before a missing check-out is raised"),
    "waive_late_checkout_within_cap": ("true", "Do not deduct when the check-out is inside the overtime cap"),
    "late_checkout_penalty": ("5", "Points deducted for a late check-out outside the overtime cap"),
}





def clear_settings_cache(db: Session | None = None) -> None:
    global _process_map, _process_until
    if db is not None:
        db.info.pop("settings_map", None)
    with _process_lock:
        _process_map = None
        _process_until = 0.0


def _process_settings() -> dict[str, str] | None:
    with _process_lock:
        if _process_map is not None and time.monotonic() < _process_until:
            return dict(_process_map)
        return None


def _store_process_settings(values: dict[str, str]) -> None:
    global _process_map, _process_until
    with _process_lock:
        _process_map = dict(values)
        _process_until = time.monotonic() + PROCESS_TTL_SECONDS


class SettingsService:

    def __init__(self, db: Session):

        self.db = db

        self._cache: dict[str, str] | None = None



    def _load_cache(self):

        if self._cache is None:

            cached = self.db.info.get("settings_map")

            if cached is not None:

                self._cache = cached

                return

            process = _process_settings()

            if process is not None:

                self._cache = process

                self.db.info["settings_map"] = self._cache

                return

            rows = self.db.query(SystemSetting).all()

            self._cache = {key: val for key, (val, _) in DEFAULT_SETTINGS.items()}

            for row in rows:

                self._cache[row.key] = row.value

            self.db.info["settings_map"] = self._cache

            _store_process_settings(self._cache)



    def seed_defaults(self):

        for key, (value, description) in DEFAULT_SETTINGS.items():

            if not self.db.query(SystemSetting).filter(SystemSetting.key == key).first():

                self.db.add(SystemSetting(key=key, value=value, description=description))

        self._cache = None

        clear_settings_cache(self.db)



    def get(self, key: str, default: str = "") -> str:

        self._load_cache()

        return self._cache.get(key, DEFAULT_SETTINGS.get(key, (default, ""))[0])



    def get_int(self, key: str, default: int = 0) -> int:

        try:

            return int(self.get(key, str(default)))

        except ValueError:

            return default



    def get_bool(self, key: str, default: bool = False) -> bool:
        raw = self.get(key, "true" if default else "false").strip().lower()
        return raw in {"1", "true", "yes", "on"}

    def get_all(self) -> dict[str, str]:

        self._load_cache()

        return {key: self._cache.get(key, default) for key, (default, _) in DEFAULT_SETTINGS.items()}



    def set(self, key: str, value: str):
        if key not in DEFAULT_SETTINGS:
            raise HTTPException(status_code=400, detail="Unknown setting")
        cleaned = sanitize_untrusted(str(value), max_length=40, allow_newlines=False)
        clocks = {
            "default_start_time",
            "default_end_time",
            "weekly_submit_deadline_time",
            "schedule_reminder_friday",
            "schedule_reminder_sunday",
            "eod_cutoff_time",
        }
        flags = {
            "schedule_gate_enabled",
            "schedule_carry_over",
            "ios_require_home_screen",
            "project_overdue_daily",
            "project_remind_owner",
            "project_remind_members",
            "project_remind_lead",
            "engagement_tracking_enabled",
            "waive_late_checkout_within_cap",
        }
        if key in clocks:
            if not valid_clock(cleaned):
                raise HTTPException(status_code=400, detail="Enter a time as HH:MM")
        elif key in flags:
            if cleaned.lower() not in {"true", "false"}:
                raise HTTPException(status_code=400, detail="Use true or false")
            cleaned = cleaned.lower()
        elif key == "off_day_check_in":
            if cleaned not in {"allow_and_flag", "block"}:
                raise HTTPException(status_code=400, detail="Off-day check-in must be allow_and_flag or block")
        elif key == "open_checkin_policy":
            if cleaned != "flag_incomplete":
                raise HTTPException(status_code=400, detail="Open check-ins are flagged incomplete")
        elif key == "project_reminder_offsets":
            parts = []
            for part in cleaned.split(","):
                try:
                    minutes = int(part.strip())
                except ValueError:
                    raise HTTPException(status_code=400, detail="Reminder offsets must be whole minutes, separated by commas")
                if minutes < 0 or minutes > 43200:
                    raise HTTPException(status_code=400, detail="Each reminder offset must be between 0 and 43200 minutes")
                parts.append(str(minutes))
            if not parts or len(parts) > 8:
                raise HTTPException(status_code=400, detail="Use between 1 and 8 reminder offsets")
            cleaned = ",".join(parts)
        elif key == "working_days":
            if not valid_working_days(cleaned):
                raise HTTPException(status_code=400, detail="Working days must be unique numbers from 0 to 6")
        elif key == "incomplete_attendance_policy":
            if cleaned not in {"incomplete", "absent"}:
                raise HTTPException(status_code=400, detail="Unsupported attendance policy")
        elif key.startswith("oversight_"):
            try:
                number = int(cleaned)
            except ValueError:
                raise HTTPException(status_code=400, detail="Setting must be a whole number")
            if number < 1 or number > 365:
                raise HTTPException(status_code=400, detail="Use a whole number from 1 to 365")
            cleaned = str(number)
        else:
            try:
                number = int(cleaned)
            except ValueError:
                raise HTTPException(status_code=400, detail="Setting must be a whole number")
            upper = 168
            if key in {"schedule_deadline_hour"}:
                upper = 23
            elif key in {"schedule_deadline_day", "weekly_submit_deadline_weekday"}:
                upper = 6
            elif key.startswith("weight_") or key.endswith("_penalty"):
                upper = 100
            elif key == "early_check_in_minutes":
                upper = 720
            elif "grace" in key or key == "default_break_minutes":
                upper = 240
            elif key in {"min_shift_hours", "max_shift_hours"}:
                upper = 24
            elif key.startswith("daily_"):
                upper = 24
            elif key == "project_overdue_cap":
                upper = 90
            elif key == "document_max_mb":
                upper = 25
            elif key == "document_max_per_kind":
                upper = 20
            elif key == "chat_file_max_mb":
                upper = 25
                if number < 1:
                    raise HTTPException(status_code=400, detail="Chat files must allow at least 1 MB")
            elif key == "chat_files_per_message":
                upper = 10
                if number < 1:
                    raise HTTPException(status_code=400, detail="A chat message must allow at least 1 file")
            elif key == "chat_uploads_per_minute":
                upper = 60
                if number < 1:
                    raise HTTPException(status_code=400, detail="The chat upload limit must be at least 1")
            elif key == "chat_edit_window_minutes":
                upper = 1440
                if number < 1:
                    raise HTTPException(status_code=400, detail="The chat edit window must be at least 1 minute")
            elif key == "engagement_window_minutes":
                upper = 180
                if number < 5:
                    raise HTTPException(status_code=400, detail="The visit window must be at least 5 minutes")
            elif key == "engagement_reminder_minutes":
                upper = 179
                if number < 1:
                    raise HTTPException(status_code=400, detail="The reminder must be at least 1 minute")
            elif key == "engagement_confirm_seconds":
                upper = 600
                if number < 15:
                    raise HTTPException(status_code=400, detail="Confirmation must be at least 15 seconds")
            elif key == "engagement_ping_seconds":
                upper = 120
                if number < 15:
                    raise HTTPException(status_code=400, detail="The ping interval must be at least 15 seconds")
            elif key == "manual_break_minutes":
                upper = 120
            if number < 0 or number > upper:
                raise HTTPException(status_code=400, detail="Setting is outside the allowed range")
            if key in {"engagement_window_minutes", "engagement_reminder_minutes"}:
                window = number if key == "engagement_window_minutes" else self.get_int("engagement_window_minutes", 45)
                reminder = number if key == "engagement_reminder_minutes" else self.get_int("engagement_reminder_minutes", 40)
                if reminder >= window:
                    raise HTTPException(status_code=400, detail="The reminder must be earlier than the visit window")
            cleaned = str(number)
        row = self.db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row:
            row.value = cleaned
        else:
            self.db.add(SystemSetting(key=key, value=cleaned, description=DEFAULT_SETTINGS[key][1]))
        self._cache = None
        clear_settings_cache(self.db)


