"""UPDATE <task> opens a form for that one task. UPDATE and STATUS accept the OpenProject ID or the list number.

Rolled-back DB; fake OpenProject. Offline checks for parsing and the card come first.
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

from cardutil import flat_widgets
from daily_task_bot.clients.openproject import Status, WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import DsrEntry, Employee
from daily_task_bot.domain.chat_cards import (
    NO_CHANGE,
    SINGLE_TASK_PARAM,
    SUBMIT_FUNCTION,
    CardTask,
    StatusChoice,
    build_task_form_card,
    hours_field,
    remaining_field,
    remaining_hours_field,
    status_field,
    work_field,
)
from daily_task_bot.domain.chat_commands import parse_command
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=TZ)
TODAY = date(2026, 11, 23)
OP_USER = 42
CHAT_USER = "users/700099"
TASK_IDS = (2481, 2232)  # 2232 sorts first by ID, so "UPDATE 1" means #2232


# ---- parsing (pure) ------------------------------------------------------------------------

def test_update_with_only_a_task_opens_the_form():
    cmd = parse_command("UPDATE 2232")
    assert cmd.name == "UPDATE_FORM" and cmd.args == {"task": 2232}


def test_update_with_a_position_also_opens_the_form():
    assert parse_command("UPDATE 1").name == "UPDATE_FORM"


def test_update_with_hours_and_work_still_saves_directly():
    cmd = parse_command("UPDATE 2232 2 done")
    assert cmd.name == "UPDATE" and cmd.args["task"] == 2232 and cmd.args["hours"] == 2


def test_update_with_a_non_number_task_is_refused():
    assert parse_command("UPDATE abc").error == "Use the task ID (for example 2232) or its number from TASKS."


# ---- the form card (pure) -------------------------------------------------------------------

def _inputs(card):
    widgets = flat_widgets(card)
    return {w["textInput"]["name"]: w["textInput"] for w in widgets if "textInput" in w}, widgets


def test_task_form_has_the_four_boxes_for_that_task_only():
    task = CardTask(2232, "Export fix", "In progress")
    card = build_task_form_card(employee_name="Asha", dsr_date=TODAY, task=task,
                                status_choices=[StatusChoice(7, "In progress")])
    boxes, widgets = _inputs(card)
    assert set(boxes) == {hours_field(2232), work_field(2232), remaining_hours_field(2232), "pct_2232",
                          "rempct_2232", "proof_2232"}
    assert any(w.get("selectionInput", {}).get("name") == status_field(2232) for w in widgets)
    save = widgets[-1]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert save["function"] == SUBMIT_FUNCTION
    assert save["parameters"][:1] == [{"key": "dsr_date", "value": "2026-11-23"}]


def test_task_form_is_prefilled_with_what_is_saved():
    task = CardTask(2232, "Export fix", "In progress")
    card = build_task_form_card(employee_name="Asha", dsr_date=TODAY, task=task,
                                status_choices=[StatusChoice(10, "Tested")],
                                saved={"hours": "2", "work": "done", "remaining": None, "status": "10"})
    boxes, widgets = _inputs(card)
    assert boxes[hours_field(2232)]["value"] == "2"
    assert boxes[work_field(2232)]["value"] == "done"
    assert "value" not in boxes[remaining_hours_field(2232)]
    status = next(w["selectionInput"] for w in widgets if "selectionInput" in w)
    assert next(i["value"] for i in status["items"] if i["selected"]) == "10"
    assert NO_CHANGE != "10"


# ---- database behaviour (rolled back) ------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False), 10: Status(10, "Tested", False)}

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7,
                            status_is_closed=False, assignee_id=OP_USER,
                            start_date=date(2026, 11, 20), due_date=date(2026, 11, 28)) for w in TASK_IDS]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in TASK_IDS:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=OP_USER, status_is_closed=False, status_id=7,
                                 lock_version=1, can_update=True,
                                 start_date=date(2026, 11, 20), due_date=date(2026, 11, 28))


def _settings(**kw):
    return Settings(_env_file=None, pilot_chat_user_ids=[CHAT_USER], dsr_status_choices=[7, 10],
                    timezone="Asia/Kolkata", **kw)


def _message(text):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER},
            "space": {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"},
            "message": {"text": text}}


def _save(wp, hours, work):
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER},
            "space": {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"},
            "common": {"invokedFunction": SUBMIT_FUNCTION, "parameters": {"dsr_date": TODAY.isoformat()},
                       "formInputs": {hours_field(wp): {"stringInputs": {"value": [hours]}},
                                      work_field(wp): {"stringInputs": {"value": [work]}},
                                      remaining_field(wp): {"stringInputs": {"value": [""]}},
                                      status_field(wp): {"stringInputs": {"value": [NO_CHANGE]}}}}}


def _run(session, event):
    return asyncio.run(handle_chat_event(event, session=session, op_client=FakeOpenProject(),
                                         settings=_settings(), now=NOW))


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
    s.add(Employee(name="Form Test", email=f"update-form-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=OP_USER, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield s
    s.close()
    transaction.rollback()
    connection.close()


@pytestmark_db
def test_update_with_an_id_opens_that_tasks_form(session):
    card = _run(session, _message("UPDATE 2232"))
    boxes, _ = _inputs(card)
    assert hours_field(2232) in boxes and hours_field(2481) not in boxes
    assert card["cardsV2"][0]["card"]["header"]["title"] == "Update task #2232"


@pytestmark_db
def test_update_with_a_position_opens_the_same_form(session):
    card = _run(session, _message("UPDATE 1"))
    assert card["cardsV2"][0]["card"]["header"]["title"] == "Update task #2232"


@pytestmark_db
def test_update_for_a_task_not_on_the_list_is_refused(session):
    assert "not one of your open tasks" in _run(session, _message("UPDATE 9999"))["text"]


@pytestmark_db
def test_saving_the_form_records_that_task(session):
    reply = _run(session, _save(2232, "2", "export fixed"))
    assert "1 task(s) recorded" in reply["text"]
    entry = session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 2232))
    assert entry.hours_spent == 2 and entry.work_done == "export fixed"


@pytestmark_db
def test_update_with_an_id_saves_directly(session):
    _run(session, _message("UPDATE 2481 1.5 login checked"))
    entry = session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 2481))
    assert entry.hours_spent == 1.5


@pytestmark_db
def test_empty_dsr_form_is_not_saved_and_asks_to_fill_it_in(session):
    event = {"type": "CARD_CLICKED", "user": {"name": CHAT_USER},
             "space": {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"},
             "common": {"invokedFunction": SUBMIT_FUNCTION, "parameters": {"dsr_date": TODAY.isoformat()},
                        "formInputs": {hours_field(2232): {"stringInputs": {"value": [""]}},
                                       work_field(2232): {"stringInputs": {"value": [""]}},
                                       remaining_field(2232): {"stringInputs": {"value": [""]}},
                                       status_field(2232): {"stringInputs": {"value": [NO_CHANGE]}}}}}
    reply = _run(session, event)
    assert "nothing was saved" in reply["text"].lower() and "fill it in" in reply["text"]
    assert session.scalars(select(DsrEntry)).all() == []


@pytestmark_db
def test_submit_lists_the_tasks_left_blank(session):
    reply = _run(session, _save(2232, "2", "export fixed"))
    assert "Not filled in yet: #2481 Task 2481" in reply["text"]
    assert "#2232 Task 2232" not in reply["text"].split("Not filled in yet")[-1]


@pytestmark_db
def test_saving_one_task_from_its_own_form_does_not_list_the_other_tasks(session):
    event = _save(2232, "2", "export fixed")
    event["common"]["parameters"][SINGLE_TASK_PARAM] = "1"  # what the Save of UPDATE [task] sends
    reply = _run(session, event)
    assert "1 task(s) recorded" in reply["text"] and "Not filled in yet" not in reply["text"]


@pytestmark_db
def test_a_second_click_on_a_saved_form_gets_the_same_reply_and_no_new_message(session):
    first = _save(2232, "2", "export fixed")
    first["message"] = {"name": "spaces/DM/messages/form-1"}
    stale = _save(2232, "2", "")  # a later click can carry other box values: it must not be checked again
    stale["message"] = {"name": "spaces/DM/messages/form-1"}
    reply = _run(session, first)
    assert "1 task(s) recorded" in reply["text"]
    again = _run(session, stale)
    assert again == reply and again["actionResponse"] == {"type": "UPDATE_MESSAGE"}
    assert len(session.scalars(select(DsrEntry)).all()) == 1


@pytestmark_db
def test_a_form_that_could_not_be_saved_is_not_remembered(session):
    bad = _save(2232, "2", "")  # hours without a work description
    bad["message"] = {"name": "spaces/DM/messages/form-2"}
    assert "work description" in _run(session, bad)["text"]
    good = _save(2232, "2", "export fixed")
    good["message"] = {"name": "spaces/DM/messages/form-2"}
    assert "1 task(s) recorded" in _run(session, good)["text"]


@pytestmark_db
def test_the_update_task_form_marks_its_save_as_a_single_task():
    card = build_task_form_card(employee_name="Asha", dsr_date=TODAY, task=CardTask(2232, "Export fix", "In progress"),
                                status_choices=[StatusChoice(7, "In progress")])
    save = flat_widgets(card)[-1]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert {"key": SINGLE_TASK_PARAM, "value": "1"} in save["parameters"]


@pytestmark_db
def test_submit_with_every_task_filled_lists_none(session):
    _run(session, _save(2232, "2", "export fixed"))
    reply = _run(session, _save(2481, "1", "login checked"))
    assert "Not filled in yet" not in reply["text"]


def test_task_form_links_to_the_task_and_keeps_chat_s_own_greeting_colour():
    task = CardTask(2232, "Export fix", "In progress")
    card = build_task_form_card(employee_name="Asha", dsr_date=TODAY, task=task, status_choices=[],
                                openproject_url="https://openproject.example.org/")
    _, widgets = _inputs(card)
    texts = [w["textParagraph"]["text"] for w in widgets if "textParagraph" in w]
    assert texts[0].startswith("Hi Asha") and "<font" not in texts[0]
    assert '<a href="https://openproject.example.org/work_packages/2232">Open in OpenProject</a>' in texts


def test_blank_task_reminder_is_skipped_when_openproject_fails():
    from daily_task_bot.services.chat_events import blank_tasks_for

    class Down:
        async def get_statuses(self):
            raise RuntimeError("down")

    emp = Employee(name="X", email="x@example.com", openproject_user_id=OP_USER)
    assert asyncio.run(blank_tasks_for(None, Down(), _settings(), emp, TODAY)) == []


class FakeWithUndated(FakeOpenProject):
    """Adds #3102, open and assigned but with no dates, so it is not on the TASKS list."""

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        listed = await super().get_open_work_packages(statuses, project_ids, assignee_id)
        return listed + [WorkPackage(id=3102, subject="Undated", status_name="New", status_id=7,
                                     status_is_closed=False, assignee_id=OP_USER,
                                     start_date=None, due_date=None)]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id == 3102:
            return WorkPackageDetail(id=3102, assignee_id=OP_USER, status_is_closed=False, status_id=7,
                                     lock_version=1, can_update=True, start_date=None, due_date=None)
        return await super().get_work_package(wp_id, statuses)


@pytestmark_db
def test_update_by_id_finds_an_open_task_with_no_dates_but_hours_need_a_due_date(session):
    op = FakeWithUndated()
    refused = asyncio.run(handle_chat_event(_message("UPDATE 3102 1.5 diagram"), session=session, op_client=op,
                                            settings=_settings(), now=NOW))
    assert "no due date" in refused["text"]  # a due date is required before hours are saved
    assert session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 3102)) is None
    asyncio.run(handle_chat_event(_message("UPDATE 3102 1.5 diagram"), session=session, op_client=op,
                                  settings=_settings(require_due_date=False), now=NOW))
    entry = session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 3102))
    assert entry is not None and entry.hours_spent == 1.5
    card = asyncio.run(handle_chat_event(_message("UPDATE 3102"), session=session, op_client=op,
                                         settings=_settings(), now=NOW))
    assert card["cardsV2"][0]["card"]["header"]["title"] == "Update task #3102"


class FakeReassigned(FakeOpenProject):
    """#2481 was reassigned to someone else after it was saved today."""

    async def get_work_package(self, wp_id, statuses=None):
        detail = await super().get_work_package(wp_id, statuses)
        if wp_id == 2481:
            return WorkPackageDetail(id=2481, assignee_id=OP_USER + 1, status_is_closed=False, status_id=7,
                                     lock_version=1, can_update=True,
                                     start_date=date(2026, 11, 20), due_date=date(2026, 11, 28))
        return detail


@pytestmark_db
def test_an_unchanged_saved_row_does_not_block_new_rows(session):
    _run(session, _save(2481, "1", "login checked"))
    both = _save(2232, "2", "export fixed")
    both["common"]["formInputs"].update(_save(2481, "1", "login checked")["common"]["formInputs"])
    reply = asyncio.run(handle_chat_event(both, session=session, op_client=FakeReassigned(),
                                          settings=_settings(), now=NOW))
    assert "1 task(s) recorded" in reply["text"]
    assert session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 2232)).hours_spent == 2


def test_a_zero_hour_row_next_to_a_saved_row_is_skipped_not_a_crash(session):
    # Reported on 3 Dec: a 0-hour row on a day that already had a DSR hit the database check.
    _run(session, _save(2481, "1", "login checked"))
    both = _save(2232, "0", "Not yet started")
    both["common"]["formInputs"].update(_save(2481, "1", "login checked")["common"]["formInputs"])
    reply = _run(session, both)
    assert "Nothing changed" in reply["text"]
    assert session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 2232)) is None


def test_the_save_step_refuses_hours_outside_the_range(session):
    from decimal import Decimal

    from daily_task_bot.services.dsr_updates import TaskChange, apply_task_change
    _run(session, _save(2481, "1", "login checked"))
    employee = session.scalar(select(Employee).where(Employee.chat_user_id == CHAT_USER))
    for hours in (Decimal(0), Decimal(25)):
        message = apply_task_change(session, employee=employee, today=TODAY,
                                    change=TaskChange(2232, hours=hours, work_done="x"),
                                    allowed_status_ids=frozenset(), go_live=None, now=NOW)
        assert message.startswith("Nothing was saved: hours must be above 0")
    assert session.scalar(select(DsrEntry).where(DsrEntry.work_package_id == 2232)) is None


def test_a_saved_form_is_closed_and_a_form_with_errors_stays_open(session):
    saved = _run(session, _save(2481, "1", "login checked"))
    assert saved["actionResponse"] == {"type": "UPDATE_MESSAGE"} and saved["cardsV2"] == []
    again = _run(session, _save(2481, "1", "login checked"))  # nothing changed: still closes the form
    assert again["actionResponse"]["type"] == "UPDATE_MESSAGE"
    bad = _run(session, _save(2232, "25", "too many"))  # needs fixing: the form stays for the person
    assert "actionResponse" not in bad and "must be above 0" in bad["text"]

