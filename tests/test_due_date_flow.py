"""A DSR form submission that changes a due date, end to end (offline fake OpenProject; rolled-back DB)."""

import argparse
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import Employee
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
OP_USER = 90011
CHAT_USER = "users/90011"
_test_url = get_settings().test_database_url
TEST_URL = _test_url.get_secret_value() if _test_url else None


class FakeOpenProject:
    def __init__(self):
        self.due_updates: list[tuple[int, date]] = []

    async def get_statuses(self):
        return {}

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=1, subject="Login UAT", status_name="In progress", status_is_closed=False,
                            status_id=7, assignee_id=OP_USER, project_id=7, due_date=date(2026, 12, 8))]

    async def get_work_package(self, wp_id, statuses=None):
        return WorkPackageDetail(id=wp_id, assignee_id=OP_USER, status_is_closed=False, status_id=7,
                                 lock_version=3, can_update=True, project_id=7, due_date=date(2026, 12, 8))

    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        return {7}

    async def update_work_package_dates(self, wp_id, *, lock_version, start_date=None, due_date=None):
        self.due_updates.append((wp_id, due_date))


def _settings():
    return Settings(_env_file=None, allow_external_writes=True, dry_run=False,
                    pilot_chat_user_ids=[CHAT_USER], dsr_status_choices=[7])


def _form(hours: str, due: date | None, work: str = "", shown_due: date | None = date(2026, 12, 8)):
    inputs = {"hours_1": {"stringInputs": {"value": [hours]}}, "work_1": {"stringInputs": {"value": [work]}}}
    if due:
        ms = str(int(datetime(due.year, due.month, due.day, tzinfo=UTC).timestamp() * 1000))
        inputs["due_1"] = {"dateInput": {"msSinceEpoch": ms}}
    return {"type": "CARD_CLICKED", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"},
            "user": {"name": CHAT_USER},
            "common": {"invokedFunction": "submit_dsr", "parameters": {"dsr_date": TODAY.isoformat(),
                                                                       "shown_dates": f"1::{shown_due or ''}"},
                       "formInputs": inputs}}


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
    s.add(Employee(name="Due Test", email=f"due-{datetime.now(UTC).timestamp()}@example.com",
                   openproject_user_id=OP_USER, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield s
    s.close()
    transaction.rollback()
    connection.close()


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_a_form_with_only_a_new_due_date_changes_it_and_is_not_called_empty(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_form("", date(2026, 12, 15)), session=session, op_client=op,
                                    settings=_settings(), now=NOW)
    assert op.due_updates == [(1, date(2026, 12, 15))]
    assert "due date changed from 8 Dec to 15 Dec" in reply["text"]
    assert "empty" not in reply["text"]


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_a_form_that_leaves_the_date_as_it_was_is_still_empty_without_hours(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_form("", date(2026, 12, 8)), session=session, op_client=op,
                                    settings=_settings(), now=NOW)
    assert op.due_updates == [] and "empty" in reply["text"]


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_hours_and_a_new_due_date_are_both_saved(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_form("2", date(2026, 12, 16), "Fixed login"), session=session,
                                    op_client=op, settings=_settings(), now=NOW)
    assert op.due_updates == [(1, date(2026, 12, 16))]
    assert "1 task(s) recorded" in reply["text"] and "due date changed from 8 Dec to 16 Dec" in reply["text"]


def _set_click(task: int, start: date | None, end: date | None):
    def ms(d):
        return str(int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000))
    inputs = {"hours_1": {"stringInputs": {"value": ["3"]}}, "work_1": {"stringInputs": {"value": ["typed, not sent"]}}}
    if start:
        inputs[f"start_{task}"] = {"dateInput": {"msSinceEpoch": ms(start)}}
    if end:
        inputs[f"due_{task}"] = {"dateInput": {"msSinceEpoch": ms(end)}}
    return {"type": "CARD_CLICKED", "space": {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"},
            "user": {"name": CHAT_USER},
            "common": {"invokedFunction": "set_dates",
                       "parameters": {"task": str(task), "shown_dates": f"{task}::2026-12-08"}, "formInputs": inputs}}


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_the_set_button_sends_the_picked_dates_at_once_and_saves_nothing_else(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_set_click(1, None, date(2026, 12, 20)), session=session, op_client=op,
                                    settings=_settings(), now=NOW)
    assert op.due_updates == [(1, date(2026, 12, 20))]
    assert "due date changed from 8 Dec to 20 Dec" in reply["text"]
    # the hours typed on the same form were not submitted or saved
    from sqlalchemy import select

    from daily_task_bot.db.models import DsrSubmission
    assert session.scalar(select(DsrSubmission.id)) is None


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_set_with_no_date_picked_asks_for_one(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_set_click(1, None, None), session=session, op_client=op,
                                    settings=_settings(), now=NOW)
    assert op.due_updates == [] and "pick a start or end date first" in reply["text"]


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_set_with_the_dates_the_task_already_has_changes_nothing(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_set_click(1, None, date(2026, 12, 8)), session=session, op_client=op,
                                    settings=_settings(), now=NOW)
    assert op.due_updates == [] and "what the form showed" in reply["text"]


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_set_reports_when_live_changes_are_off(session):
    op = FakeOpenProject()
    reply = await handle_chat_event(_set_click(1, None, date(2026, 12, 20)), session=session, op_client=op,
                                    settings=Settings(_env_file=None, pilot_chat_user_ids=[CHAT_USER]), now=NOW)
    assert op.due_updates == [] and "switched off" in reply["text"]


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_an_old_form_does_not_put_back_a_date_changed_in_openproject_since(session):
    """The form showed 8 Dec; a manager has since moved the task to 12 Dec. Submitting the form unchanged
    must not move it back."""
    from dataclasses import replace

    class Moved(FakeOpenProject):
        async def get_work_package(self, wp_id, statuses=None):
            return replace(await super().get_work_package(wp_id, statuses), due_date=date(2026, 12, 12))

    op = Moved()
    await handle_chat_event(_form("2", date(2026, 12, 8), "Fixed login"), session=session, op_client=op,
                            settings=_settings(), now=NOW)
    assert op.due_updates == []


@pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")
async def test_a_form_without_the_shown_dates_changes_no_dates(session):
    op = FakeOpenProject()
    event = _form("", date(2026, 12, 15))
    del event["common"]["parameters"]["shown_dates"]
    await handle_chat_event(event, session=session, op_client=op, settings=_settings(), now=NOW)
    assert op.due_updates == []
