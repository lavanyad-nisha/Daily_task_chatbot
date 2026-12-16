"""Application settings, loaded from environment variables (prefix DTB_) or a .env file."""

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DTB_", env_file=".env", extra="ignore")

    # OpenProject (read-only)
    openproject_base_url: str = "https://openproject.example.com"
    openproject_api_key: SecretStr | None = None
    openproject_project_ids: list[int] = Field(default_factory=list)
    # Time-entry activity for every OpenProject time entry. None = time entries go to review.
    openproject_time_activity_id: int | None = None
    # Statuses employees may choose in the DSR form. Empty = status updates are off.
    dsr_status_choices: list[int] = Field(default_factory=list)
    # Forward-only go-live: only DSRs dated on or after this day are synced. Unset = nothing syncs.
    dsr_go_live_date: date | None = None
    # Task visibility (domain/task_window.py). Completed = closed in OpenProject or one of these
    # status IDs (live IDs: Tested 10, Resolved 16, Passed 17).
    completed_status_ids: list[int] = Field(default_factory=lambda: [10, 16, 17])
    # Free-text task updates in private chats, read by Claude Haiku 5.5 (services/free_text.py) and
    # shown as a pre-filled form to check and save. Needs ANTHROPIC_API_KEY. Off by default.
    free_text_updates: bool = False
    # TASKS and the DSR card list overdue tasks and tasks due within this many days, counting today.
    task_window_days: int = Field(default=7, ge=1, le=31)
    # DSR form: "pages" = one task per card with Back / Save / Next; "single" = every task on one long form.
    dsr_form_style: Literal["pages", "single"] = "pages"
    # Reassigning a task to someone else from Chat (a Reassign row on each task card). Off until the TL approves
    # the write. Needs DTB_DSR_FORM_STYLE=pages and live writes.
    reassign_enabled: bool = False

    # A task must have a due date before hours can be saved on it (set it with the Due date button or DUE [task]).
    # Turn off only to go back to accepting hours on tasks without one.
    require_due_date: bool = True

    # Adding a task from Chat (NEWTASK, and an Add a task button on the DSR card): the bot creates a work package in
    # OpenProject, assigned to the employee. Off until the TL approves the write. Needs live writes.
    create_tasks_enabled: bool = False

    # The numbered project lists from LINK and ROUTE (no name) are sent so only the admin who asked sees them,
    # because the LINK list names every client. Turn off if Chat does not show private replies in your setup.
    private_project_lists: bool = True

    # Anthropic (Claude Haiku 5.5 for DSR summaries). Read from ANTHROPIC_API_KEY, not DTB_-prefixed.
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")

    # Google Chat
    gchat_service_account_file: Path | None = None
    gchat_read_spaces: list[str] = Field(default_factory=list)  # e.g. ["spaces/AAAA"]
    gchat_lookback_hours: int = 24

    # Jibble (OAuth client credentials). Secrets are SecretStr and never printed or logged.
    # The token URL and API base URL have NO defaults: fill them from Jibble's official docs.
    jibble_client_id: SecretStr | None = None
    jibble_client_secret: SecretStr | None = None
    jibble_token_url: str | None = None
    jibble_people_base_url: str | None = None
    jibble_time_entries_base_url: str | None = None
    # Jibble project and activity for hour entries. Not invented: set only after approval.
    jibble_hour_project_id: str | None = None
    jibble_hour_activity_id: str | None = None
    # Automatic background sync. Off by default. Runs only while external writes are allowed.
    background_sync_enabled: bool = False
    background_sync_interval_seconds: int = Field(default=300, ge=30)

    # Google Chat inbound events. The audience must equal the endpoint URL configured in the
    # Chat app. Unset = every inbound event is refused.
    chat_endpoint_audience: str | None = None
    # Chat app built as a Workspace add-on: the project's add-on service account that signs
    # requests, service-<PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com.
    # Unset = add-on tokens are refused.
    chat_addon_service_account: str | None = None
    # Local times (HH:MM) for the morning plan and the evening DSR reminder.
    morning_send_time: str = "09:30"
    # Pilot: the only Chat user IDs that receive reminders or may submit a DSR. Empty = nobody.
    pilot_chat_user_ids: list[str] = Field(default_factory=list)
    # Pilot by work email as well: an employee with one of these emails is enabled from their first message
    # (the bot links their Chat ID then). Compared without case. Either list is enough.
    pilot_emails: list[str] = Field(default_factory=list)
    # The Chat app's display name (what people type after @). Must match the name in the Chat API config.
    bot_name: str = "InsightBot"
    # Space linking (T1): only these Chat users can run LINK, UNLINK and LINKED. Empty = nobody.
    bot_admin_chat_user_ids: list[str] = Field(default_factory=list)
    evening_reminder_time: str = "18:00"
    # Local time (HH:MM) after which the day's routed project posts are sent. Employees work until 20:30.
    routed_post_time: str = "20:30"

    # Employee and leave data (local files until directory / calendar access is approved)
    employees_file: Path = Path("config/employees.json")
    leave_file: Path | None = Path("config/leave.json")
    holidays_file: Path | None = Path("config/holidays.json")

    # Database (dedicated database for this project; never point at an existing one)
    # Example: postgresql+psycopg://dtb_app:<password>@localhost:5432/dtb_dev
    database_url: SecretStr | None = None
    # Tests run only against a URL whose database name contains "test".
    test_database_url: SecretStr | None = None

    # Scheduling and run behaviour
    timezone: str = "Asia/Kolkata"
    run_secret: SecretStr | None = None
    dry_run: bool = True  # safe default: never post to Chat unless explicitly disabled
    # CLOCK HH:MM shows what the bot would send at that time, for bot admins in a private chat. Off by default.
    time_simulator_enabled: bool = False
    # All external writes (Chat posts now; Jibble and OpenProject later) stay off until approved.
    allow_external_writes: bool = False


PLACEHOLDER_SUFFIXES = (".example.com", ".example.org", ".example.net")


def is_pilot(settings: "Settings", employee: Any) -> bool:
    """True when the employee may use the bot: their Chat user ID or their email is on a pilot list."""
    if employee is None:
        return False
    if employee.chat_user_id and employee.chat_user_id in set(settings.pilot_chat_user_ids):
        return True
    email = str(getattr(employee, "email", None) or "").strip().casefold()
    return bool(email) and email in {e.strip().casefold() for e in settings.pilot_emails}


def jibble_configuration_problems(settings: "Settings") -> list[str]:
    """Names of missing Jibble settings. Values are never included. No network calls."""
    problems: list[str] = []
    if settings.jibble_client_id is None:
        problems.append("DTB_JIBBLE_CLIENT_ID is missing")
    if settings.jibble_client_secret is None:
        problems.append("DTB_JIBBLE_CLIENT_SECRET is missing")
    for name, value in (("DTB_JIBBLE_TOKEN_URL", settings.jibble_token_url),
                        ("DTB_JIBBLE_PEOPLE_BASE_URL", settings.jibble_people_base_url),
                        ("DTB_JIBBLE_TIME_ENTRIES_BASE_URL", settings.jibble_time_entries_base_url)):
        if not value:
            problems.append(f"{name} is missing (use the URL from Jibble's official API docs)")
        elif not value.startswith("https://"):
            problems.append(f"{name} must start with https://")
    return problems


def live_configuration_problems(settings: "Settings") -> list[str]:
    """List every setting a live run needs that is missing or still a placeholder.

    Pure check: no network calls. An empty list means the live configuration looks complete.
    """
    problems: list[str] = []

    if settings.openproject_api_key is None:
        problems.append("DTB_OPENPROJECT_API_KEY is missing")

    base_url = settings.openproject_base_url.strip()
    if not base_url.startswith("https://"):
        problems.append("DTB_OPENPROJECT_BASE_URL must start with https://")
    host = urlparse(base_url).hostname or ""
    if not host or host.endswith(PLACEHOLDER_SUFFIXES):
        problems.append("DTB_OPENPROJECT_BASE_URL is missing or still a placeholder")

    if settings.gchat_service_account_file is None:
        problems.append("DTB_GCHAT_SERVICE_ACCOUNT_FILE is missing")
    elif not settings.gchat_service_account_file.is_file():
        problems.append("DTB_GCHAT_SERVICE_ACCOUNT_FILE does not point to an existing file")

    if settings.run_secret is None:
        problems.append("DTB_RUN_SECRET is missing")

    return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()
