"""The DSR as one task per card: Back / Save / Next, saved task by task (offline fake OpenProject; rolled-back DB)."""

import argparse
import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.api.addon import KNOWN_ACTIONS, to_addon_response
from daily_task_bot.clients.openproject import Status, WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee
from daily_task_bot.domain.chat_cards import (
    MAX_CARD_BYTES,
    PAGE_BACK,
    PAGE_FINISH,
    PAGE_FUNCTION,
    PAGE_NEXT,
    PAGE_OPEN,
    PAGE_SAVE,
    CardTask,
    StatusChoice,
    build_dsr_summary_card,
    build_task_page_card,
    hours_field,
    remaining_hours_field,
    status_field,
    work_field,
)
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=TZ)
TODAY = date(2026, 12, 10)
OP_USER = 42
CHAT_USER = "users/700042"
TASKS = (101, 102, 103)
CHOICES = [StatusChoice(7, "In progress"), StatusChoice(8, "Developed")]


# ---- the cards (pure) ----------------------------------------------------------------------------------

def _task(wp=101):
    return CardTask(wp, f"Task {wp}", "In progress", date(2026, 12, 12), "DUE_SOON", "GPL", None, None, None,
                    date(2026, 12, 1))


def _page(position=1, total=3, **kw):
    return build_task_page_card(employee_name="Asha", dsr_date=TODAY, task=_task(), position=position, total=total,
                                saved_count=kw.pop("saved_count", 0), status_choices=CHOICES, **kw)


def _sections(card):
    return card["cardsV2"][0]["card"]["sections"]


def _widgets(card):
    return [w for s in _sections(card) for w in s.get("widgets", [])]


def _buttons(card):
    """The Back / Save / Next buttons (the Set button on the Due row is a different action)."""
    return [b for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]
            if b["onClick"]["action"]["function"] == PAGE_FUNCTION]


def _all_buttons(card):
    return [b for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]


def _params(button):
    return {p["key"]: p["value"] for p in button["onClick"]["action"]["parameters"]}


def _all_text(card):
    return json.dumps(card, ensure_ascii=False)


def test_first_card_has_save_and_next_but_no_back():
    buttons = _buttons(_page(position=1, total=3))
    assert [b["text"] for b in buttons] == ["Save", "Next"]
    assert {_params(b)["do"] for b in buttons} == {PAGE_SAVE, PAGE_NEXT}
    assert all(b["onClick"]["action"]["function"] == PAGE_FUNCTION for b in buttons)
    assert all(_params(b)["task"] == "101" and _params(b)["dsr_date"] == TODAY.isoformat() for b in buttons)


def test_middle_card_has_back_save_next_and_last_card_finishes():
    assert [b["text"] for b in _buttons(_page(position=2, total=3))] == ["Back", "Save", "Next"]
    last = _buttons(_page(position=3, total=3))
    assert [b["text"] for b in last] == ["Back", "Save", "Finish"]
    assert _params(last[-1])["do"] == PAGE_FINISH
    assert _params(_buttons(_page(position=2, total=3))[0])["do"] == PAGE_BACK


def test_card_shows_progress_one_task_and_the_boxes():
    card = _page(position=2, total=10, saved_count=4)
    assert "Task 2 of 10" in _all_text(card) and "4 saved" in _all_text(card)
    names = {w["textInput"]["name"] for w in _widgets(card) if "textInput" in w}
    assert names == {hours_field(101), work_field(101), remaining_hours_field(101), "remaining_101"}
    assert any(w.get("selectionInput", {}).get("name") == status_field(101) for w in _widgets(card))
    assert len(_widgets(card)) < 20  # a short card, however many tasks there are
    assert len(json.dumps(card).encode()) < MAX_CARD_BYTES


def test_card_has_the_due_row_and_the_set_button():
    card = _page()
    assert any(s.get("collapsible") and s["header"].startswith("Due") for s in _sections(card))
    assert any(b["text"] == "Set" for b in _all_buttons(card))


def test_card_prefills_saved_values_and_marks_the_task_reported():
    card = _page(saved={"hours": "2", "work": "fixed login", "status": "8"}, is_saved=True)
    boxes = {w["textInput"]["name"]: w["textInput"] for w in _widgets(card) if "textInput" in w}
    assert boxes[hours_field(101)]["value"] == "2" and boxes[work_field(101)]["value"] == "fixed login"
    chosen = next(w["selectionInput"] for w in _widgets(card) if "selectionInput" in w)
    assert next(i["value"] for i in chosen["items"] if i["selected"]) == "8"
    assert "Reported today" in _all_text(card)


def test_card_note_is_shown_in_green_or_orange():
    assert "#2F855A" in _all_text(_page(note="✓ Saved #101."))
    assert "#C05621" in _all_text(_page(note="Not saved: hours for #101 must be a number.", note_ok=False))


def test_card_text_is_escaped():
    task = CardTask(101, "<b>Hack</b> & co", "In progress")
    card = build_task_page_card(employee_name="Asha", dsr_date=TODAY, task=task, position=1, total=1, saved_count=0,
                                status_choices=CHOICES)
    assert "<b>Hack</b>" not in _all_text(card).replace("<b>&lt;b&gt;", "")
    assert "&lt;b&gt;Hack" in _all_text(card)


def test_summary_lists_what_is_missing_and_offers_a_way_back():
    card = build_dsr_summary_card(employee_name="Asha", dsr_date=TODAY, total=3, saved_count=1,
                                  missing=[_task(102), _task(103)], last_task_id=103)
    text = _all_text(card)
    assert "1 of 3 tasks saved" in text and "#102 Task 102" in text and "#103 Task 103" in text
    buttons = _buttons(card)
    assert [b["text"] for b in buttons] == ["Go to first unreported task", "Back"]
    assert _params(buttons[0]) == {"dsr_date": TODAY.isoformat(), "task": "102", "do": PAGE_OPEN}
    assert _params(buttons[1])["task"] == "103"


def test_summary_when_everything_is_reported_and_when_there_are_no_tasks():
    done = build_dsr_summary_card(employee_name="Asha", dsr_date=TODAY, total=2, saved_count=2, missing=[],
                                  last_task_id=2)
    assert "2 of 2 tasks saved" in _all_text(done) and [b["text"] for b in _buttons(done)] == ["Back"]
    empty = build_dsr_summary_card(employee_name="Asha", dsr_date=TODAY, total=0, saved_count=0, missing=[],
                                   last_task_id=None)
    assert "no open tasks" in _all_text(empty) and _buttons(empty) == []


def test_page_buttons_survive_the_add_on_layer():
    assert PAGE_FUNCTION in KNOWN_ACTIONS
    body = {"actionResponse": {"type": "UPDATE_MESSAGE"}, **_page()}
    wrapped = to_addon_response(body, "https://bot.example/chat", "CARD_CLICKED")
    message = wrapped["hostAppDataAction"]["chatDataAction"]["updateMessageAction"]["message"]
    buttons = [b for s in message["cardsV2"][0]["card"]["sections"] for w in s.get("widgets", [])
               if "buttonList" in w for b in w["buttonList"]["buttons"]]
    assert all(b["onClick"]["action"]["function"] == "https://bot.example/chat" for b in buttons)
    assert {p["value"] for b in buttons for p in b["onClick"]["action"]["parameters"]
            if p["key"] == "dtb_action"} >= {PAGE_FUNCTION}


def test_pages_is_the_default_and_single_brings_back_the_long_form():
    assert Settings(_env_file=None).dsr_form_style == "pages"
    assert Settings(_env_file=None, dsr_form_style="single").dsr_form_style == "single"


# ---- the flow (DB-backed) ------------------------------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False), 8: Status(8, "Developed", False),
                         10: Status(10, "Tested", False)}
        self.gone: set[int] = set()  # tasks that have left the list since the card was shown

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7,
                            status_is_closed=False, assignee_id=OP_USER,
                            start_date=date(2026, 12, 1), due_date=date(2026, 12, 12))
                for w in TASKS if w not in self.gone]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in TASKS:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=OP_USER, status_is_closed=wp_id in self.gone, status_id=7,
                                 lock_version=1, can_update=True,
                                 start_date=date(2026, 12, 1), due_date=date(2026, 12, 12))

    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        return {7, 8, 10}


def _settings(**kw):
    return Settings(_env_file=None, pilot_chat_user_ids=[CHAT_USER], dsr_status_choices=[7, 8, 10],
                    timezone="Asia/Kolkata", **kw)


SPACE = {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"}


def _message(text):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER}, "space": SPACE, "message": {"text": text}}


def _click(wp, do, *, hours="", work="", status="", remaining_hours="", day=TODAY):
    inputs = {hours_field(wp): {"stringInputs": {"value": [hours]}},
              work_field(wp): {"stringInputs": {"value": [work]}},
              remaining_hours_field(wp): {"stringInputs": {"value": [remaining_hours]}},
              status_field(wp): {"stringInputs": {"value": [status]}}}
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE,
            "common": {"invokedFunction": PAGE_FUNCTION,
                       "parameters": {"dsr_date": day.isoformat(), "task": str(wp), "do": do},
                       "formInputs": inputs}}


class Chat:
    def __init__(self, session):
        self.session = session
        self.op = FakeOpenProject()

    def send(self, event, **settings):
        return asyncio.run(handle_chat_event(event, session=self.session, op_client=self.op,
                                             settings=_settings(**settings), now=NOW))

    def entries(self):
        return self.session.scalars(select(DsrEntry).join(DsrSubmission)).all()


def _shown_task(card):
    """The task number on a one-task card, or None for the summary."""
    for w in _widgets(card):
        label = w.get("decoratedText", {}).get("topLabel", "")
        if label.startswith("#"):
            return int(label[1:])
    return None


def _boxes(card):
    return {w["textInput"]["name"]: w["textInput"] for w in _widgets(card) if "textInput" in w}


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
def chat(engine):
    connection = engine.connect()
    transaction = connection.begin()
    s = Session(bind=connection, expire_on_commit=False)
    s.add(Employee(name="Pages Test", email=f"pages-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=OP_USER, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield Chat(s)
    s.close()
    transaction.rollback()
    connection.close()


@pytestmark_db
def test_dsr_opens_one_task_at_the_first_task_not_reported_yet(chat):
    first = chat.send(_message("DSR"))
    assert _shown_task(first) == 101 and "Task 1 of 3" in _all_text(first)
    assert "actionResponse" not in first  # a new message, not an in-place update
    chat.send(_message("UPDATE 101 2 done"))
    second = chat.send(_message("DSR"))
    assert _shown_task(second) == 102 and "Task 2 of 3" in _all_text(second) and "1 saved" in _all_text(second)


@pytestmark_db
def test_dsr_opens_the_summary_when_every_task_is_reported(chat):
    for wp in TASKS:
        chat.send(_message(f"UPDATE {wp} 1 done"))
    card = chat.send(_message("DSR"))
    assert _shown_task(card) is None and "3 of 3 tasks saved" in _all_text(card)


@pytestmark_db
def test_single_style_still_gives_the_long_form(chat):
    card = chat.send(_message("DSR"), dsr_form_style="single")
    assert {hours_field(w) for w in TASKS} <= set(_boxes(card))


@pytestmark_db
def test_save_stores_the_task_at_once_and_stays_on_the_card(chat):
    reply = chat.send(_click(101, PAGE_SAVE, hours="2", work="fixed login", status="8"))
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and "text" not in reply
    assert _shown_task(reply) == 101 and "✓ Saved #101." in _all_text(reply)
    [entry] = chat.entries()
    assert entry.work_package_id == 101 and entry.work_done == "fixed login" and entry.new_status_id == 8
    boxes = _boxes(reply)
    assert boxes[hours_field(101)]["value"] == "2" and "1 saved" in _all_text(reply)


@pytestmark_db
def test_next_saves_what_was_typed_and_shows_the_next_task(chat):
    reply = chat.send(_click(101, PAGE_NEXT, hours="1.5", work="retested"))
    assert _shown_task(reply) == 102 and "Task 2 of 3" in _all_text(reply)
    assert "✓ Saved #101." in _all_text(reply)
    assert [e.work_package_id for e in chat.entries()] == [101]  # saved, without waiting for the last page


@pytestmark_db
def test_next_with_nothing_typed_just_moves_on(chat):
    reply = chat.send(_click(101, PAGE_NEXT))
    assert _shown_task(reply) == 102 and "Saved" not in _all_text(reply) and "Not saved" not in _all_text(reply)
    assert chat.entries() == []


@pytestmark_db
def test_tasks_do_not_depend_on_each_other(chat):
    chat.send(_click(103, PAGE_SAVE, hours="3", work="third first"))  # saved before the first two
    assert [e.work_package_id for e in chat.entries()] == [103]
    chat.send(_click(101, PAGE_SAVE, hours="1", work="then the first"))
    assert sorted(e.work_package_id for e in chat.entries()) == [101, 103]
    assert len({e.submission_id for e in chat.entries()}) == 1  # one DSR for the day


@pytestmark_db
def test_back_shows_the_previous_task_with_its_saved_values(chat):
    chat.send(_click(101, PAGE_SAVE, hours="2", work="done"))
    reply = chat.send(_click(102, PAGE_BACK))
    assert _shown_task(reply) == 101 and _boxes(reply)[hours_field(101)]["value"] == "2"
    assert "Reported today" in _all_text(reply)


@pytestmark_db
def test_back_on_the_first_task_stays_put(chat):
    assert _shown_task(chat.send(_click(101, PAGE_BACK))) == 101


@pytestmark_db
def test_next_on_the_last_task_and_finish_show_the_summary(chat):
    chat.send(_click(101, PAGE_SAVE, hours="2", work="done"))
    last = chat.send(_click(103, PAGE_NEXT, hours="1", work="last one"))
    assert _shown_task(last) is None and "2 of 3 tasks saved" in _all_text(last)
    assert "#102 Task 102" in _all_text(last)  # not filled in yet
    finished = chat.send(_click(102, PAGE_FINISH))
    assert _shown_task(finished) is None and "2 of 3 tasks saved" in _all_text(finished)


@pytestmark_db
def test_summary_buttons_open_a_task_without_saving(chat):
    reply = chat.send(_click(102, PAGE_OPEN, hours="9", work="typed but not saved"))
    assert _shown_task(reply) == 102 and chat.entries() == []


@pytestmark_db
def test_a_refused_value_keeps_you_on_the_card_with_what_you_typed(chat):
    reply = chat.send(_click(101, PAGE_NEXT, hours="abc", work="some work"))
    assert _shown_task(reply) == 101 and "Not saved" in _all_text(reply) and "must be a number" in _all_text(reply)
    boxes = _boxes(reply)
    assert boxes[hours_field(101)]["value"] == "abc" and boxes[work_field(101)]["value"] == "some work"
    assert chat.entries() == []
    assert "#C05621" in _all_text(reply)


@pytestmark_db
def test_text_without_hours_is_refused_not_dropped(chat):
    reply = chat.send(_click(101, PAGE_NEXT, work="I did things"))
    assert _shown_task(reply) == 101 and "enter the hours worked" in _all_text(reply)
    assert _boxes(reply)[work_field(101)]["value"] == "I did things"


@pytestmark_db
def test_hours_without_work_done_is_refused(chat):
    reply = chat.send(_click(101, PAGE_SAVE, hours="2"))
    assert _shown_task(reply) == 101 and "work description for #101 is required" in _all_text(reply)
    assert chat.entries() == []


@pytestmark_db
def test_save_with_empty_boxes_says_there_is_nothing_to_save(chat):
    reply = chat.send(_click(101, PAGE_SAVE))
    assert _shown_task(reply) == 101 and "Nothing to save yet" in _all_text(reply)


@pytestmark_db
def test_next_on_an_already_saved_unchanged_task_adds_no_noise(chat):
    chat.send(_click(101, PAGE_SAVE, hours="2", work="done"))
    reply = chat.send(_click(101, PAGE_NEXT, hours="2", work="done"))
    assert _shown_task(reply) == 102 and "Saved" not in _all_text(reply) and "already saved" not in _all_text(reply)
    assert len(chat.entries()) == 1


@pytestmark_db
def test_a_task_that_left_the_list_sends_you_to_the_first_unreported_task(chat):
    chat.op.gone.add(102)
    reply = chat.send(_click(102, PAGE_NEXT))
    assert _shown_task(reply) == 101 and "#102 is no longer on your list" in _all_text(reply)
    assert "Task 1 of 2" in _all_text(reply)


@pytestmark_db
def test_a_card_from_another_day_is_refused(chat):
    reply = chat.send(_click(101, PAGE_SAVE, hours="2", work="done", day=date(2026, 12, 9)))
    assert "different day" in reply["text"] and chat.entries() == []


@pytestmark_db
def test_an_unknown_button_action_is_refused(chat):
    event = _click(101, "explode", hours="2", work="done")
    assert "not available" in chat.send(event)["text"] and chat.entries() == []


@pytestmark_db
def test_a_card_for_a_non_numeric_task_is_refused(chat):
    event = _click(101, PAGE_SAVE)
    event["common"]["parameters"]["task"] = "abc"
    assert "not available" in chat.send(event)["text"]


@pytestmark_db
def test_the_evening_reminder_card_is_the_first_unreported_task(chat):
    from daily_task_bot.services.chat_events import dsr_card_for

    chat.send(_message("UPDATE 101 2 done"))
    card = asyncio.run(dsr_card_for(chat.session, chat.op, _settings(), chat.session.scalars(
        select(Employee).where(Employee.chat_user_id == CHAT_USER)).one(), TODAY))
    assert _shown_task(card) == 102


@pytestmark_db
def test_every_card_stays_small_with_many_tasks(chat):
    chat.op.get_open_work_packages = _many  # type: ignore[method-assign]
    reply = chat.send(_message("DSR"))
    assert len(json.dumps(reply).encode()) < MAX_CARD_BYTES and "Task 1 of 40" in _all_text(reply)


async def _many(statuses, project_ids=None, assignee_id=None):
    return [WorkPackage(id=500 + i, subject=f"Task {i}", status_name="In progress", status_id=7,
                        status_is_closed=False, assignee_id=OP_USER, start_date=date(2026, 12, 1),
                        due_date=date(2026, 12, 12)) for i in range(40)]
