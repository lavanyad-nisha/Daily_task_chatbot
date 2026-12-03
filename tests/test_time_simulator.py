"""CLOCK HH:MM: the time simulator shows what the bot would send to one bot admin, and records nothing.

Rolled-back DB; fake OpenProject. Parsing and refusal rules come first.
"""

import argparse
import asyncio
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import Status, WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import Employee, ReminderSent, RoutedPost
from daily_task_bot.domain.chat_commands import parse_command
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=TZ)
TODAY = date(2026, 11, 23)
OP_USER = 42
ADMIN = "users/800001"
TASKS = (101, 102)


# ---- parsing (pure) -------------------------------------------------------------------------

def test_clock_with_a_time_is_parsed():
    cmd = parse_command("CLOCK 09:30")
    assert cmd.name == "CLOCK" and cmd.args == {"time": "09:30"} and cmd.error is None


def test_clock_alone_asks_for_a_time():
    cmd = parse_command("CLOCK")
    assert cmd.name == "CLOCK" and cmd.args == {"time": None}


@pytest.mark.parametrize("text", ["CLOCK 25:00", "CLOCK 9:30", "CLOCK 09:60", "CLOCK 09:30 extra"])
def test_clock_with_a_bad_time_is_refused(text):
    cmd = parse_command(text)
    assert cmd.name == "ERROR" and "CLOCK HH:MM" in cmd.error


# ---- database behaviour (rolled back) -------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False), 10: Status(10, "Tested", False)}

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7,
                            status_is_closed=False, assignee_id=OP_USER,
                            start_date=date(2026, 11, 20), due_date=date(2026, 11, 28)) for w in TASKS]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in TASKS:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=OP_USER, status_is_closed=False, status_id=7,
                                 lock_version=1, can_update=True,
                                 start_date=date(2026, 11, 20), due_date=date(2026, 11, 28))

    async def list_projects(self):
        return []


def _settings(**overrides):
    base = {"_env_file": None, "pilot_chat_user_ids": [ADMIN], "bot_admin_chat_user_ids": [ADMIN],
            "time_simulator_enabled": True, "dsr_status_choices": [7, 10], "timezone": "Asia/Kolkata"}
    base.update(overrides)
    return Settings(**base)


def _message(text, user=ADMIN, space_type="DM"):
    space = ({"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"} if space_type == "DM"
             else {"name": "spaces/ROOM", "type": "ROOM", "spaceType": "SPACE"})
    return {"type": "MESSAGE", "user": {"name": user}, "space": space, "message": {"text": text}}


def _run(session, event, settings=None):
    return asyncio.run(handle_chat_event(event, session=session, op_client=FakeOpenProject(),
                                         settings=settings or _settings(), now=NOW))


_test_url = get_settings().test_database_url
TEST_URL = _test_url.get_secret_value() if _test_url else None
pytestmark_db = pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")


@pytest.fixture(scope="module")
def engine():
    if not TEST_URL:
        pytest.skip("DTB_TEST_DATABASE_URL not set")
    assert_test_database(TEST_URL)
    eng = make_engine(TEST_URL)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = argparse.Namespace(x=[f"url={TEST_URL}"])
    command.upgrade(cfg, "head")
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine):
    connection = engine.connect()
    transaction = connection.begin()
    s = Session(bind=connection, expire_on_commit=False)
    s.add(Employee(name="Sim Admin", email=f"time-sim-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=OP_USER, chat_user_id=ADMIN, is_active=True))
    s.flush()
    yield s
    s.close()
    transaction.rollback()
    connection.close()


def _sent_rows(session):
    employee = session.scalar(select(Employee).where(Employee.chat_user_id == ADMIN))
    reminders = session.scalars(select(ReminderSent).where(ReminderSent.employee_id == employee.id)).all()
    posts = session.scalars(select(RoutedPost).where(RoutedPost.employee_id == employee.id)).all()
    return len(reminders), len(posts)


@pytestmark_db
def test_clock_is_refused_when_the_simulator_is_off(session):
    reply = _run(session, _message("CLOCK 09:30"), _settings(time_simulator_enabled=False))
    assert reply["text"] == "The time simulator is turned off on this server."


@pytestmark_db
def test_clock_is_refused_for_someone_who_is_not_an_admin(session):
    reply = _run(session, _message("CLOCK 09:30"), _settings(bot_admin_chat_user_ids=["users/someone-else"]))
    assert reply["text"] == "Only bot admins can use CLOCK."


@pytestmark_db
def test_clock_in_a_space_gets_no_reply(session):
    # Ordinary text in a space gets no reply (by design), so CLOCK is silent there and shows nothing.
    reply = _run(session, _message("CLOCK 09:30", space_type="ROOM"))
    assert "text" not in reply


@pytestmark_db
def test_clock_at_0930_shows_the_morning_plan_and_nothing_later(session):
    reply = _run(session, _message("CLOCK 09:30"))
    text = reply["text"]
    assert "Simulated time 09:30 IST" in text and "Nothing is sent or saved" in text
    assert "[09:30 morning plan, would be sent to you]" in text
    assert "[18:00 evening reminder] not reached at this time." in text
    assert "[20:30 project-space summaries] not reached at this time." in text


@pytestmark_db
def test_clock_at_2030_shows_the_evening_reminder_and_the_space_summaries(session):
    _run(session, _message("UPDATE 101 2 export fixed"))
    reply = _run(session, _message("CLOCK 20:30"))
    text = reply["text"]
    assert "[18:00 evening reminder] skipped, because a DSR is already saved for today." in text
    assert "[20:30 project-space summaries]" in text
    assert "#101" in text  # the saved entry is shown; with no route it is held for review, not dropped


@pytestmark_db
def test_clock_records_nothing(session):
    _run(session, _message("UPDATE 101 2 export fixed"))
    before = _sent_rows(session)
    _run(session, _message("CLOCK 09:30"))
    _run(session, _message("CLOCK 20:30"))
    assert _sent_rows(session) == before == (0, 0)


@pytestmark_db
def test_clock_without_a_time_shows_the_usage(session):
    assert "Use: CLOCK HH:MM" in _run(session, _message("CLOCK"))["text"]


class CountingOpenProject(FakeOpenProject):
    def __init__(self):
        super().__init__()
        self.assignee_ids = []

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        self.assignee_ids.append(assignee_id)
        return await super().get_open_work_packages(statuses, project_ids, assignee_id)


@pytestmark_db
def test_clock_reads_only_the_admin_s_tasks_and_says_live_sending_is_off(session):
    op = CountingOpenProject()
    reply = asyncio.run(handle_chat_event(_message("CLOCK 09:30"), session=session, op_client=op,
                                          settings=_settings(), now=NOW))
    assert op.assignee_ids and all(a == OP_USER for a in op.assignee_ids)
    assert "live sending is off on this server" in reply["text"]


@pytestmark_db
def test_clock_uses_no_ai_for_the_summaries(session, monkeypatch):
    from daily_task_bot.services import summarizer
    monkeypatch.setattr(summarizer, "make_haiku_summarizer",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("AI must not be called")))
    _run(session, _message("UPDATE 101 2 export fixed"))
    text = _run(session, _message("CLOCK 20:30"), _settings(anthropic_api_key="test-key"))["text"]
    assert "[20:30 project-space summaries]" in text
