"""Chat flow against the real test database: form submission, identity, duplicates and reminders.

The OpenProject client and the Google Chat client are replaced by fakes. Nothing is sent anywhere.
Reminder code commits, so the module truncates the test database afterwards (guarded to dtb_test).
"""

import argparse
import asyncio
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from daily_task_bot.api.addon import KNOWN_ACTIONS, to_chat_event
from daily_task_bot.clients.openproject import Status, WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine, make_session_factory
from daily_task_bot.db.models import (
    DsrEntry,
    DsrSubmission,
    Employee,
    ExternalSyncRecord,
    ReminderSent,
)
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event
from daily_task_bot.services.chat_reminders import run_reminder_cycle, send_evening_reminders, send_morning_plans

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=TZ)
TODAY = date(2026, 11, 23)
CHAT_USER = "users/700"
OP_USER = 42
TABLES = ["external_sync_records", "reminders_sent", "dsr_entries", "dsr_submissions",
          "daily_plan_items", "daily_plans", "employees"]
_test_url = get_settings().test_database_url
TEST_URL = _test_url.get_secret_value() if _test_url else None


class FakeOpenProject:
    def __init__(self, assigned=(2481,), closed=()):
        self.assigned = list(assigned)
        self.closed = set(closed)
        self.statuses = {7: Status(7, "In progress", False), 11: Status(11, "Test failed", False),
                         10: Status(10, "Tested", False)}

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7, status_is_closed=False,
                            assignee_id=OP_USER, start_date=date(2026, 11, 20), due_date=date(2026, 11, 30))
                for w in self.assigned if w not in self.closed]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in self.assigned and wp_id not in self.closed:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=OP_USER, status_is_closed=wp_id in self.closed,
                                 status_id=7, lock_version=1,
                                 start_date=date(2026, 11, 20), due_date=date(2026, 11, 30))


class FakeGChat:
    def __init__(self):
        self.cards = []
        self.texts = []

    async def find_direct_message(self, chat_user_id):
        return f"spaces/dm-{chat_user_id}"

    async def post_card(self, space, body):
        self.cards.append((space, body))
        return {}

    async def post_message(self, space, text):
        self.texts.append((space, text))
        return {}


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
    yield s
    s.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def cleanup(engine):
    yield
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))


def _settings(**overrides):
    base = dict(_env_file=None, timezone="Asia/Kolkata", dsr_status_choices=[7, 11],
                dsr_go_live_date=date(2026, 11, 1), allow_external_writes=True,
                pilot_chat_user_ids=[CHAT_USER])
    base.update(overrides)
    return Settings(**base)


def _employee(session, chat=CHAT_USER, op=OP_USER, active=True):
    emp = Employee(name="Asha", email=f"chat-{uuid.uuid4().hex[:8]}@example.com",
                   openproject_user_id=op, chat_user_id=chat, is_active=active)
    session.add(emp)
    session.flush()
    return emp


def _submit_event(wp_hours, day=TODAY.isoformat(), user=CHAT_USER):
    inputs = {}
    for wp, (hours, work, status) in wp_hours.items():
        inputs[f"hours_{wp}"] = {"stringInputs": {"value": [hours]}}
        inputs[f"work_{wp}"] = {"stringInputs": {"value": [work]}}
        inputs[f"remaining_{wp}"] = {"stringInputs": {"value": ["Next step"]}}
        inputs[f"status_{wp}"] = {"stringInputs": {"value": [status]}}
    return {"type": "CARD_CLICKED", "user": {"name": user},
            "common": {"invokedFunction": "submit_dsr", "parameters": {"dsr_date": day},
                       "formInputs": inputs}}


def _handle(session, event, op=None, settings=None):
    return asyncio.run(handle_chat_event(event, session=session, op_client=op or FakeOpenProject(),
                                         settings=settings or _settings(), now=NOW))


def test_message_containing_dsr_returns_todays_card(session):
    _employee(session)
    body = _handle(session, {"type": "MESSAGE", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"}, "user": {"name": CHAT_USER},
                             "message": {"text": "DSR please"}})
    assert "cardsV2" in body


def test_unknown_chat_user_is_refused_without_details(session):
    body = _handle(session, {"type": "MESSAGE", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"}, "user": {"name": "users/999"}, "message": {"text": "dsr"}})
    assert "not linked" in body["text"] and "users/999" not in body["text"]


def test_valid_submission_records_and_confirms_the_dsr(session):
    emp = _employee(session)
    body = _handle(session, _submit_event({2481: ("2.5", "Fixed export", "7")}))
    assert "1 task(s) recorded" in body["text"]
    sub = session.scalar(select(DsrSubmission).where(DsrSubmission.employee_id == emp.id))
    assert sub.status == "confirmed" and sub.dsr_date == TODAY
    assert sub.entries[0].hours_spent == Decimal("2.5") and sub.entries[0].new_status_id == 7
    targets = {r.target for r in session.scalars(select(ExternalSyncRecord))}
    assert targets == {"openproject_time", "openproject_status", "openproject_progress", "jibble_time"}


def test_task_not_assigned_to_the_employee_refuses_the_whole_submission(session):
    emp = _employee(session)
    body = _handle(session, _submit_event({9999: ("1", "x", "")}), op=FakeOpenProject(assigned=(2481,)))
    assert "not visible" in body["text"] or "not assigned" in body["text"]
    assert session.scalar(select(DsrSubmission.id).where(DsrSubmission.employee_id == emp.id)) is None


def test_second_submission_for_the_same_day_updates_the_same_day(session):
    emp = _employee(session)
    _handle(session, _submit_event({2481: ("1", "first", "")}))
    body = _handle(session, _submit_event({2481: ("2", "again", "")}))
    assert "1 task(s) recorded" in body["text"]
    entries = session.scalars(select(DsrEntry).join(DsrSubmission)
                              .where(DsrSubmission.employee_id == emp.id)).all()
    assert len(entries) == 1 and entries[0].work_done == "again"


def test_submission_for_another_day_is_refused(session):
    _employee(session)
    body = _handle(session, _submit_event({2481: ("1", "x", "")}, day="2026-11-01"))
    assert "different day" in body["text"]


def test_blank_hours_submission_records_nothing(session):
    emp = _employee(session)
    body = _handle(session, _submit_event({2481: ("", "", "")}))
    assert "The form is empty" in body["text"] and "fill it in" in body["text"]
    assert session.scalar(select(DsrSubmission.id).where(DsrSubmission.employee_id == emp.id)) is None


def test_closed_task_refuses_submission(session):
    _employee(session)
    body = _handle(session, _submit_event({2481: ("1", "x", "")}),
                   op=FakeOpenProject(assigned=(2481,), closed=(2481,)))
    assert "closed" in body["text"]


@pytest.mark.usefixtures("cleanup")
def test_evening_reminder_is_sent_once_per_day_and_logged(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s)
        s.commit()
    gchat = FakeGChat()
    first = asyncio.run(send_evening_reminders(factory, _settings(), FakeOpenProject(), gchat, now=NOW))
    second = asyncio.run(send_evening_reminders(factory, _settings(), FakeOpenProject(), gchat, now=NOW))
    assert first == {"sent": 1, "skipped": 0, "failed": 0}
    assert second == {"sent": 0, "skipped": 1, "failed": 0}
    assert len(gchat.cards) == 1
    with factory() as s:
        assert s.scalar(select(ReminderSent.id)) is not None


@pytest.mark.usefixtures("cleanup")
def test_evening_reminder_is_still_sent_after_a_mid_day_update(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        emp = _employee(s)
        s.add(DsrSubmission(employee_id=emp.id, dsr_date=TODAY, version=1, status="draft", is_current=True))
        s.commit()
    gchat = FakeGChat()
    result = asyncio.run(send_evening_reminders(factory, _settings(), FakeOpenProject(), gchat, now=NOW))
    assert result["sent"] == 1 and len(gchat.cards) == 1


def test_reminders_do_nothing_while_external_writes_are_disabled():
    gchat = FakeGChat()
    result = asyncio.run(run_reminder_cycle(None, _settings(allow_external_writes=False),
                                            FakeOpenProject(), gchat, now=NOW))
    assert result["status"] == "skipped" and gchat.cards == [] and gchat.texts == []


@pytest.mark.parametrize("day", [28, 29], ids=["saturday", "sunday"])
def test_reminders_are_not_sent_on_weekends(day):
    gchat = FakeGChat()
    weekend = datetime(2026, 11, day, 19, 0, tzinfo=TZ)
    result = asyncio.run(run_reminder_cycle(None, _settings(holidays_file=None),
                                            FakeOpenProject(), gchat, now=weekend))
    assert result == {"status": "skipped", "reason": "not a working day"}
    assert gchat.cards == [] and gchat.texts == []


def test_reminders_are_not_sent_on_a_listed_holiday(tmp_path):
    holidays = tmp_path / "holidays.json"
    holidays.write_text('["2026-11-23"]', encoding="utf-8")  # NOW is a Monday
    gchat = FakeGChat()
    result = asyncio.run(run_reminder_cycle(None, _settings(holidays_file=holidays),
                                            FakeOpenProject(), gchat, now=NOW))
    assert result == {"status": "skipped", "reason": "not a working day"}
    assert gchat.cards == [] and gchat.texts == []


@pytest.mark.usefixtures("cleanup")
def test_reminders_still_run_on_a_normal_weekday(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s)
        s.commit()
    gchat = FakeGChat()
    result = asyncio.run(run_reminder_cycle(factory, _settings(holidays_file=None),
                                            FakeOpenProject(), gchat, now=NOW))
    assert result["status"] == "ran"


def test_employee_outside_the_pilot_is_not_served(session):
    _employee(session, chat="users/888")
    body = _handle(session, {"type": "MESSAGE", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"}, "user": {"name": "users/888"}, "message": {"text": "dsr"}})
    assert "not enabled" in body["text"]


def test_pilot_by_email_is_served_from_the_first_message_and_linked(session):
    emp = Employee(name="Ravi", email="ravi.k@example.com", openproject_user_id=OP_USER, chat_user_id=None,
                   is_active=True)
    session.add(emp)
    session.flush()
    settings = _settings(pilot_chat_user_ids=[], pilot_emails=[" Ravi.K@Example.com "])
    body = _handle(session, {"type": "MESSAGE", "space": {"name": "spaces/DM2", "spaceType": "DIRECT_MESSAGE"},
                             "user": {"name": "users/555", "email": "ravi.k@example.com"},
                             "message": {"text": "dsr"}}, settings=settings)
    assert "not enabled" not in str(body) and "cardsV2" in body
    assert emp.chat_user_id == "users/555"


def test_email_not_on_either_pilot_list_is_not_served(session):
    _employee(session, chat="users/889")
    settings = _settings(pilot_chat_user_ids=[], pilot_emails=["someone.else@example.com"])
    body = _handle(session, {"type": "MESSAGE", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"},
                             "user": {"name": "users/889"}, "message": {"text": "dsr"}}, settings=settings)
    assert "not enabled" in body["text"]


@pytest.mark.usefixtures("cleanup")
def test_reminders_go_to_pilot_emails_too(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s, chat=CHAT_USER)
        e2 = _employee(s, chat="users/998", op=78)
        _employee(s, chat="users/997", op=79)  # on neither list
        s.commit()
        email = e2.email.upper()
    gchat = FakeGChat()
    result = asyncio.run(send_evening_reminders(factory, _settings(pilot_emails=[email]), FakeOpenProject(),
                                                gchat, now=NOW))
    assert result["sent"] == 2 and len(gchat.cards) == 2


@pytest.mark.usefixtures("cleanup")
def test_reminders_go_only_to_pilot_employees(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s, chat=CHAT_USER)
        _employee(s, chat="users/999", op=77)
        s.commit()
    gchat = FakeGChat()
    result = asyncio.run(send_evening_reminders(factory, _settings(), FakeOpenProject(), gchat, now=NOW))
    assert result["sent"] == 1 and len(gchat.cards) == 1


@pytest.mark.usefixtures("cleanup")
@pytest.mark.parametrize("style", ["pages", "single"])
def test_evening_reminder_buttons_call_the_endpoint_and_work_when_clicked(engine, style):
    """Chat calls the function named on a button. For an add-on that must be the endpoint URL."""
    url = "https://bot.example.com/chat"
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s)
        s.commit()
    gchat = FakeGChat()
    settings = _settings(chat_endpoint_audience=url, dsr_form_style=style, task_window_days=14)
    asyncio.run(send_evening_reminders(factory, settings, FakeOpenProject(), gchat, now=NOW))

    def actions(node):
        if isinstance(node, dict):
            if isinstance(node.get("action"), dict):
                yield node["action"]
            for value in node.values():
                yield from actions(value)
        elif isinstance(node, list):
            for item in node:
                yield from actions(item)

    found = list(actions(gchat.cards[0][1]))
    assert found and {a["function"] for a in found} == {url}
    names = [{p["key"]: p["value"] for p in a["parameters"]}["dtb_action"] for a in found]
    assert ("dsr_page" if style == "pages" else "submit_dsr") in names
    for action in found:  # a click comes back as a known action, not "not available"
        event = to_chat_event({"chat": {"user": {"name": CHAT_USER}, "buttonClickedPayload": {}},
                               "commonEventObject": {"parameters": {p["key"]: p["value"]
                                                                    for p in action["parameters"]}}})
        assert event["common"]["invokedFunction"] in KNOWN_ACTIONS
        with factory() as s:
            assert "not available" not in str(_handle(s, event, settings=settings))


class CountingOpenProject(FakeOpenProject):
    def __init__(self):
        super().__init__(assigned=(2481,))
        self.calls = []

    async def get_statuses(self):
        self.calls.append("statuses")
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        self.calls.append(("open", assignee_id))
        return await super().get_open_work_packages(statuses, project_ids, assignee_id)


@pytest.mark.usefixtures("cleanup")
def test_morning_plan_reads_only_the_persons_tasks_and_nothing_once_sent(engine):
    factory = make_session_factory(engine)
    with factory() as s:
        _employee(s, chat=CHAT_USER)
        s.commit()
    op, gchat = CountingOpenProject(), FakeGChat()
    first = asyncio.run(send_morning_plans(factory, _settings(), op, gchat, now=NOW))
    assert first["sent"] == 1 and ("open", OP_USER) in op.calls and ("open", None) not in op.calls
    op.calls.clear()
    again = asyncio.run(send_morning_plans(factory, _settings(), op, gchat, now=NOW))
    assert again == {"sent": 0, "skipped": 1, "failed": 0} and op.calls == []  # every cycle after 09:30
