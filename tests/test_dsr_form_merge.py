"""The DSR form pre-fills today's saved updates, and submitting it adds to today's DSR. Rolled-back DB; fake OpenProject."""

import argparse
import asyncio
from datetime import date, datetime
from decimal import Decimal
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
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, ExternalSyncRecord
from daily_task_bot.domain.chat_cards import (
    NO_CHANGE,
    SUBMIT_FUNCTION,
    hours_field,
    remaining_field,
    status_field,
    work_field,
)
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=TZ)
TODAY = date(2026, 11, 23)
OP_USER = 42
CHAT_USER = "users/700042"
TASKS = (101, 102, 103)


class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False), 10: Status(10, "Tested", False),
                         11: Status(11, "Test failed", False)}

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


def _settings():
    return Settings(_env_file=None, pilot_chat_user_ids=[CHAT_USER], dsr_status_choices=[7, 10, 11],
                    timezone="Asia/Kolkata",
                    dsr_form_style="single")  # these tests are about the one long form


def _message(text):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER},
            "space": {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"},
            "message": {"text": text}}


def _submit(rows):
    """rows: {task: (hours, work, remaining, status)}. A blank hours value means the row is left out."""
    inputs = {}
    for wp, (hours, work, remaining, status) in rows.items():
        inputs[hours_field(wp)] = {"stringInputs": {"value": [hours]}}
        inputs[work_field(wp)] = {"stringInputs": {"value": [work]}}
        inputs[remaining_field(wp)] = {"stringInputs": {"value": [remaining]}}
        inputs[status_field(wp)] = {"stringInputs": {"value": [status]}}
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER},
            "space": {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"},
            "common": {"invokedFunction": SUBMIT_FUNCTION, "parameters": {"dsr_date": TODAY.isoformat()},
                       "formInputs": inputs}}


def _run(session, event):
    return asyncio.run(handle_chat_event(event, session=session, op_client=FakeOpenProject(),
                                         settings=_settings(), now=NOW))


def _text_inputs(card):
    widgets = [w for section in card["cardsV2"][0]["card"]["sections"] for w in section.get("widgets", [])]
    return {w["textInput"]["name"]: w["textInput"] for w in widgets if "textInput" in w}


def _selected_status(card, wp):
    widgets = [w for section in card["cardsV2"][0]["card"]["sections"] for w in section.get("widgets", [])]
    box = next(w["selectionInput"] for w in widgets if w.get("selectionInput", {}).get("name") == status_field(wp))
    return next(item["value"] for item in box["items"] if item["selected"])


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
    s.add(Employee(name="Form Merge Test", email=f"form-merge-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=OP_USER, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield s
    s.close()
    transaction.rollback()
    connection.close()


def _entries(session):
    return session.scalars(select(DsrEntry).join(DsrSubmission)).all()


@pytestmark_db
def test_card_opens_with_today_s_saved_update_already_filled_in(session):
    _run(session, _message("UPDATE 1 2 done"))  # task 1 is #101
    card = _run(session, _message("DSR"))
    boxes = _text_inputs(card)
    assert boxes[hours_field(101)]["value"] == "2"
    assert boxes[work_field(101)]["value"] == "done"
    assert hours_field(102) in boxes and "value" not in boxes[hours_field(102)]


@pytestmark_db
def test_card_selects_the_saved_status(session):
    _run(session, _message("UPDATE 1 2 done"))
    _run(session, _message("STATUS 1 10"))
    card = _run(session, _message("DSR"))
    assert _selected_status(card, 101) == "10"
    assert _selected_status(card, 102) == NO_CHANGE


@pytestmark_db
def test_form_submit_after_an_update_adds_the_other_rows_to_the_same_day(session):
    _run(session, _message("UPDATE 1 2 done"))  # #101 saved first
    reply = _run(session, _submit({
        101: ("2", "done", "", NO_CHANGE),       # unchanged, filled in from the card
        102: ("1", "retested login", "next", "10"),
        103: ("", "", "", NO_CHANGE),            # blank, left out
    }))
    assert reply["text"].startswith("Thanks ") and "1 task(s) recorded" in reply["text"]  # #101 unchanged
    assert "already recorded" not in reply["text"]
    entries = _entries(session)
    assert sorted(e.work_package_id for e in entries) == [101, 102]
    assert len({e.submission_id for e in entries}) == 1  # one DSR for the day


@pytestmark_db
def test_form_row_for_a_sent_task_is_saved_and_the_extra_hours_are_queued(session):
    _run(session, _message("UPDATE 1 2 done"))
    entry = _entries(session)[0]
    session.add(ExternalSyncRecord(dsr_entry_id=entry.id, employee_id=entry.submission.employee_id,
                                   target="openproject_time", idempotency_key="test-key-101",
                                   payload_hash="a" * 64, status="sent", sent_at=datetime.now(TZ)))
    session.flush()
    reply = _run(session, _submit({101: ("3", "changed", "", NO_CHANGE)}))
    assert "Not saved" not in reply["text"] and "1 task(s) recorded" in reply["text"]
    assert entry.hours_spent == Decimal(3) and entry.work_done == "changed"
    extra = [r for r in session.scalars(select(ExternalSyncRecord).where(
        ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.revision > 0))]
    assert [(r.hours, r.status) for r in extra] == [(Decimal(1), "pending")]  # 1 h more than OpenProject has


@pytestmark_db
def test_form_row_with_fewer_hours_than_openproject_has_is_reported_not_changed(session):
    _run(session, _message("UPDATE 1 2 done"))
    entry = _entries(session)[0]
    session.add(_send(entry))
    session.flush()
    reply = _run(session, _submit({101: ("1", "changed", "", NO_CHANGE)}))
    assert "Not saved: #101 OpenProject already has 2 h" in reply["text"]
    assert entry.hours_spent == Decimal(2)


def _send(entry):
    return ExternalSyncRecord(dsr_entry_id=entry.id, employee_id=entry.submission.employee_id,
                              target="openproject_time", idempotency_key=f"test-sent-{entry.id}",
                              payload_hash="a" * 64, status="sent", sent_at=datetime.now(TZ))


@pytestmark_db
def test_an_unchanged_sent_row_from_the_pre_filled_form_is_skipped_quietly(session):
    _run(session, _message("UPDATE 1 2 done"))
    entry = _entries(session)[0]
    session.add(_send(entry))
    session.flush()
    reply = _run(session, _submit({101: ("2", "done", "", NO_CHANGE), 102: ("1", "retested", "", NO_CHANGE)}))
    assert "1 task(s) recorded" in reply["text"]
    assert "Not saved" not in reply["text"]


@pytestmark_db
def test_submitting_the_pre_filled_form_unchanged_says_nothing_changed(session):
    _run(session, _message("UPDATE 1 2 done"))
    reply = _run(session, _submit({101: ("2", "done", "", NO_CHANGE)}))
    assert reply["text"].startswith("Nothing changed.")
