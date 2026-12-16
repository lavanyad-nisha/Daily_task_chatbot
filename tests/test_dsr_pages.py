"""The DSR as one task per card: Back / Save / Next, saved task by task (offline fake OpenProject; rolled-back DB)."""

import argparse
import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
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
    PAGE_DUE,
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
    """Every widget on the card, with the ones inside side-by-side columns brought out."""
    out = []
    for s in _sections(card):
        for w in s.get("widgets", []):
            if "columns" in w:
                out += [inner for c in w["columns"]["columnItems"] for inner in c["widgets"]]
            else:
                out.append(w)
    return out


def _buttons(card):
    """The Back / Save / Next buttons (the Due date / Reassign / + Add task row is a different set)."""
    return [b for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]
            if b["onClick"]["action"]["function"] == PAGE_FUNCTION
            and _params(b)["do"] in (PAGE_BACK, PAGE_SAVE, PAGE_NEXT, PAGE_FINISH, PAGE_OPEN)]


def _all_buttons(card):
    return [b for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]


def _params(button):
    return {p["key"]: p["value"] for p in button["onClick"]["action"]["parameters"]}


def _all_text(card):
    return json.dumps(card, ensure_ascii=False)


def test_first_card_has_save_and_next_but_no_back():
    buttons = _buttons(_page(position=1, total=3))
    assert [b["text"] for b in buttons] == ["Next", "Save"]
    assert {_params(b)["do"] for b in buttons} == {PAGE_SAVE, PAGE_NEXT}
    assert all(b["onClick"]["action"]["function"] == PAGE_FUNCTION for b in buttons)
    assert all(_params(b)["task"] == "101" and _params(b)["dsr_date"] == TODAY.isoformat() for b in buttons)


def test_middle_card_has_previous_next_save_and_last_card_finishes():
    assert [b["text"] for b in _buttons(_page(position=2, total=3))] == ["Previous", "Next", "Save"]
    last = _buttons(_page(position=3, total=3))
    assert [b["text"] for b in last] == ["Previous", "Finish", "Save"]
    assert _params(last[1])["do"] == PAGE_FINISH
    assert _params(_buttons(_page(position=2, total=3))[0])["do"] == PAGE_BACK


def test_card_shows_progress_one_task_and_the_boxes():
    card = _page(position=2, total=10, saved_count=4)
    assert "Task 2 of 10" in _all_text(card) and "4 saved" in _all_text(card)
    names = {w["textInput"]["name"] for w in _widgets(card) if "textInput" in w}
    assert names == {hours_field(101), work_field(101), remaining_hours_field(101), "pct_101", "rempct_101",
                     "proof_101"}
    assert any(w.get("selectionInput", {}).get("name") == status_field(101) for w in _widgets(card))
    assert len(_widgets(card)) < 20  # a short card, however many tasks there are
    assert len(json.dumps(card).encode()) < MAX_CARD_BYTES


def test_the_foot_has_the_three_short_buttons_then_previous_next_save_in_the_right_corner():
    card = _page(assignees=[(51, "Asha K")], can_add_task=True)
    rows = [[b["text"] for b in w["buttonList"]["buttons"]] for w in _widgets(card) if "buttonList" in w]
    assert rows == [["Due date", "Reassign", "+ Add task"], ["Next", "Save"]]
    nav = _sections(card)[-1]["widgets"][0]  # the last thing on the card
    assert nav["horizontalAlignment"] == "END" and nav["buttonList"]["buttons"][-1]["type"] == "FILLED"
    assert "horizontalAlignment" not in _sections(card)[-2]["widgets"][0]  # the three stay on the left
    assert not any(s.get("collapsible") for s in _sections(card))  # nothing folded in the middle
    assert not any("dateTimePicker" in w for w in _widgets(card))  # the dates open on their own card


def test_the_boxes_are_three_rows_of_two():
    card = _page()
    first = _sections(card)[0]["widgets"]
    rows = [[next(iter(c["widgets"][0].values()))["name"] for c in w["columns"]["columnItems"]]
            for w in first if "columns" in w]
    assert rows == [[hours_field(101), remaining_hours_field(101)], ["pct_101", "rempct_101"],
                    [work_field(101), status_field(101)]]
    labels = [[next(iter(c["widgets"][0].values()))["label"] for c in w["columns"]["columnItems"]]
              for w in first if "columns" in w]
    assert labels == [["Hours worked", "Pending hours"], ["Completed %", "Remaining % (optional)"],
                      ["Description", "Status"]]
    assert sum(1 for w in first if "decoratedText" in w) == 1  # project, number, title, status: one widget
    assert len(first) <= 7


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
    assert [b["text"] for b in buttons] == ["Previous", "Go to first unreported task"]
    assert _params(buttons[1]) == {"dsr_date": TODAY.isoformat(), "task": "102", "do": PAGE_OPEN}
    assert _params(buttons[0])["task"] == "103"


def test_summary_when_everything_is_reported_and_when_there_are_no_tasks():
    done = build_dsr_summary_card(employee_name="Asha", dsr_date=TODAY, total=2, saved_count=2, missing=[],
                                  last_task_id=2)
    assert "2 of 2 tasks saved" in _all_text(done) and [b["text"] for b in _buttons(done)] == ["Previous"]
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
            return int(label[1:].split()[0])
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


# ---- Due date, Reassign and + Add task: short buttons that open their own card -------------------------

def _dates_click(wp, do, *, start="", due=""):
    event = _click(wp, do)
    event["common"]["formInputs"].update({
        f"start_{wp}": {"dateInput": {"msSinceEpoch": start}} if start else {},
        f"due_{wp}": {"dateInput": {"msSinceEpoch": due}} if due else {}})
    return event


@pytestmark_db
def test_due_date_opens_the_dates_card_and_back_returns_to_the_task(chat):
    reply = chat.send(_click(101, "due"))
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"}
    assert "Due date" in _all_text(reply) and _shown_task(reply) == 101
    assert [b["text"] for b in _all_buttons(reply)] == ["Back", "Set dates"]
    assert any("dateTimePicker" in w for w in _widgets(reply))
    back = chat.send(_click(101, PAGE_OPEN))
    assert "Task 1 of 3" in _all_text(back) and [b["text"] for b in _buttons(back)] == ["Next", "Save"]


@pytestmark_db
def test_opening_due_date_stores_what_was_typed_first(chat):
    chat.send(_click(101, "due", hours="1", work="started"))
    assert [e.work_package_id for e in chat.entries()] == [101]


@pytestmark_db
def test_opening_due_date_with_text_but_no_hours_stays_on_the_task(chat):
    reply = chat.send(_click(101, "due", work="half typed"))
    assert "Not saved" in _all_text(reply) and "Update" not in _all_text(reply)
    assert [b["text"] for b in _buttons(reply)] == ["Next", "Save"]
    assert _boxes(reply)[work_field(101)]["value"] == "half typed"


@pytestmark_db
def test_set_dates_with_nothing_changed_goes_back_to_the_task_and_says_so(chat):
    reply = chat.send(_dates_click(101, "dates"))
    assert "No date was changed." in _all_text(reply) and "Task 1 of 3" in _all_text(reply)


# ---- Completed %, and everything going to OpenProject at once ----------------------------------------

def _pct_click(wp, do, *, hours="", work="", percent="", remaining_percent=""):
    event = _click(wp, do, hours=hours, work=work)
    event["common"]["formInputs"].update({
        f"pct_{wp}": {"stringInputs": {"value": [percent]}},
        f"rempct_{wp}": {"stringInputs": {"value": [remaining_percent]}}})
    return event


class LiveOpenProject(FakeOpenProject):
    """The fake plus the calls a live push makes. Records what it was asked to write."""

    def __init__(self):
        super().__init__()
        self.time_entries: list[dict] = []
        self.progress: list[dict] = []

    async def find_time_entry_candidates(self, *, work_package_id, user_id, spent_on):
        return []

    async def create_time_entry(self, payload):
        self.time_entries.append(payload)
        return 900 + len(self.time_entries)

    async def get_work_package(self, wp_id, statuses=None):
        detail = await super().get_work_package(wp_id, statuses)
        return None if detail is None else replace(detail, spent_hours=Decimal(2))

    async def update_work_package_progress(self, wp_id, *, lock_version, estimated_time, remaining_time,
                                           percentage_done, description=None, status_id=None):
        self.progress.append({"percent": percentage_done, "work": estimated_time, "remaining": remaining_time,
                              "status": status_id})


LIVE = {"dry_run": False, "allow_external_writes": True, "dsr_go_live_date": date(2026, 1, 1),
        "openproject_time_activity_id": 4}


@pytest.mark.parametrize("done, left, expected", [("60", "", 60), ("60%", "", 60), ("", "25", 75), ("0", "", 0),
                                                  ("75", "25", 75), ("", "", None)])
def test_completed_percent_is_read_and_remaining_percent_fills_in_for_it(done, left, expected):
    from daily_task_bot.domain.chat_cards import percent_from_inputs
    inputs = {"pct_1": {"stringInputs": {"value": [done]}}, "rempct_1": {"stringInputs": {"value": [left]}}}
    assert percent_from_inputs(inputs, 1) == (expected, None)


@pytest.mark.parametrize("done, left", [("101", ""), ("abc", ""), ("12.5", ""), ("", "-1"), ("60", "50")])
def test_a_percent_that_is_not_usable_is_an_error_naming_the_task(done, left):
    from daily_task_bot.domain.chat_cards import percent_from_inputs
    inputs = {"pct_7": {"stringInputs": {"value": [done]}}, "rempct_7": {"stringInputs": {"value": [left]}}}
    value, error = percent_from_inputs(inputs, 7)
    assert value is None and "#7" in error


@pytestmark_db
def test_the_percent_is_saved_with_the_task_and_comes_back_in_both_boxes(chat):
    reply = chat.send(_pct_click(101, PAGE_SAVE, hours="1", work="done", percent="60"))
    assert "Saved #101" in _all_text(reply)
    assert chat.entries()[0].percent_complete == 60
    boxes = _boxes(reply)
    assert boxes["pct_101"]["value"] == "60" and boxes["rempct_101"]["value"] == "40"


@pytestmark_db
def test_a_bad_percent_is_refused_and_keeps_what_was_typed(chat):
    reply = chat.send(_pct_click(101, PAGE_SAVE, hours="1", work="done", percent="150"))
    assert "Not saved" in _all_text(reply) and "#101" in _all_text(reply) and chat.entries() == []
    assert _boxes(reply)[hours_field(101)]["value"] == "1"


@pytestmark_db
def test_save_sends_the_hours_the_description_and_the_percent_to_openproject_at_once(chat):
    chat.op = LiveOpenProject()
    reply = chat.send(_pct_click(101, PAGE_SAVE, hours="1.5", work="Wrote the export", percent="60"),
                      **LIVE)
    [entry] = chat.op.time_entries
    assert entry["hours"] == "PT1H30M" and "Wrote the export" in entry["comment"]["raw"]
    assert chat.op.progress == [{"percent": 60, "work": None, "remaining": None, "status": None}]
    text = _all_text(reply)
    assert "time logged with your description" in text and "progress" in text


# ---- a due date is required before hours are saved ---------------------------------------------------

class NoDueOpenProject(FakeOpenProject):
    """Task 101 has no due date; the others do."""

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [w.model_copy(update={"due_date": None}) if w.id == 101 else w
                for w in await super().get_open_work_packages(statuses, project_ids, assignee_id)]

    async def get_work_package(self, wp_id, statuses=None):
        detail = await super().get_work_package(wp_id, statuses)
        return replace(detail, due_date=None) if detail is not None and wp_id == 101 else detail


@pytestmark_db
def test_hours_on_a_task_with_no_due_date_are_refused_until_one_is_set(chat):
    chat.op = NoDueOpenProject()
    reply = chat.send(_click(101, PAGE_SAVE, hours="1", work="done"))
    text = _all_text(reply)
    assert "#101 has no due date" in text and "Due date button" in text and "DUE 101" in text
    assert chat.entries() == []
    assert _boxes(reply)[hours_field(101)]["value"] == "1"  # what was typed is kept


@pytestmark_db
def test_other_tasks_with_a_due_date_are_unaffected(chat):
    chat.op = NoDueOpenProject()
    chat.send(_click(102, PAGE_SAVE, hours="1", work="done"))
    assert [e.work_package_id for e in chat.entries()] == [102]


@pytestmark_db
def test_the_rule_can_be_switched_off(chat):
    chat.op = NoDueOpenProject()
    chat.send(_click(101, PAGE_SAVE, hours="1", work="done"), require_due_date=False)
    assert [e.work_package_id for e in chat.entries()] == [101]


@pytestmark_db
def test_the_update_command_refuses_a_task_with_no_due_date_too(chat):
    chat.op = NoDueOpenProject()
    reply = chat.send(_message("UPDATE 101 2 fixed it"))
    assert "no due date" in json.dumps(reply) and chat.entries() == []


@pytestmark_db
def test_due_date_opens_when_hours_are_typed_on_a_task_with_no_due_date(chat):
    """Those hours cannot be saved without a due date, so the button that sets one must still open."""
    chat.op = NoDueOpenProject()
    reply = chat.send(_click(101, PAGE_DUE, hours="1.5", work="wrote it", status="8"))
    assert reply["cardsV2"][0]["cardId"] == "dates-page-101" and chat.entries() == []
    back, set_dates = [b for b in _all_buttons(reply)]
    for button in (back, set_dates):  # either way back, the boxes are filled again
        params = _params(button)
        again = chat.send({"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE, "common": {
            "invokedFunction": PAGE_FUNCTION, "parameters": params, "formInputs": {}}})
        boxes = _boxes(again)
        assert _shown_task(again) == 101 and "not saved yet" in _all_text(again)
        assert boxes[hours_field(101)]["value"] == "1.5" and boxes[work_field(101)]["value"] == "wrote it"
    assert chat.entries() == []


def test_typed_values_are_not_carried_when_they_would_not_fit_the_card():
    from daily_task_bot.domain.chat_cards import decode_typed, encode_typed
    assert encode_typed({"hours": "1", "work": "x" * 11_000}) == "" and encode_typed({"hours": None}) == ""
    assert decode_typed(encode_typed({"hours": "1", "work": "é \"q\""}))["work"] == "é \"q\""
    assert decode_typed("not json") is None and decode_typed(None) is None and decode_typed("[1]") is None


# ---- proof link: pasted in the card, posted as a comment on the task -----------------------------------

def _proof_click(wp, do, *, hours="", work="", proof="", percent=""):
    event = _pct_click(wp, do, hours=hours, work=work, percent=percent)
    event["common"]["formInputs"][f"proof_{wp}"] = {"stringInputs": {"value": [proof]}}
    return event


class CommentOpenProject(LiveOpenProject):
    """The live fake plus the task's comments: what is on the task and what was posted."""

    def __init__(self):
        super().__init__()
        self.comments: list[tuple[int, str]] = []
        self.fail_comment = False

    async def list_work_package_comments(self, wp_id):
        return [text for wp, text in self.comments if wp == wp_id]

    async def add_work_package_comment(self, wp_id, text):
        if self.fail_comment:
            from daily_task_bot.clients.openproject import OpenProjectTransportError
            raise OpenProjectTransportError("POST failed: ConnectError")
        self.comments.append((wp_id, text))


def test_the_task_card_has_an_optional_proof_link_box_filled_with_what_is_saved():
    box = _boxes(_page())["proof_101"]
    assert box["label"] == "Proof link (failed test / blocker)" and "value" not in box
    saved = _boxes(_page(saved={"proof": "https://proof.example/doc"}, is_saved=True))["proof_101"]
    assert saved["value"] == "https://proof.example/doc"


@pytestmark_db
def test_a_proof_link_is_posted_as_a_comment_on_the_task_when_saved(chat):
    chat.op = CommentOpenProject()
    reply = chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested login", proof="https://p.example/a"),
                      **LIVE)
    [(wp, text)] = chat.op.comments
    assert wp == 101 and text.startswith("Proof link: https://p.example/a\n[dtb:dsr-entry:")
    assert "proof link added to the comments of #101" in _all_text(reply)
    [entry] = chat.entries()
    assert entry.proof_link == "https://p.example/a"
    assert _boxes(chat.send(_click(101, PAGE_OPEN)))["proof_101"]["value"] == "https://p.example/a"


@pytestmark_db
def test_any_text_is_accepted_as_the_proof_not_only_a_web_address(chat):
    chat.op = CommentOpenProject()
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof=r"\\share\qa\login-fail.png"), **LIVE)
    assert chat.op.comments[0][1].startswith("Proof link: \\\\share\\qa\\login-fail.png")


@pytestmark_db
def test_no_comment_is_posted_without_a_proof_link(chat):
    chat.op = CommentOpenProject()
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested"), **LIVE)
    assert chat.op.comments == []


@pytestmark_db
def test_saving_the_same_proof_link_again_posts_nothing_more(chat):
    chat.op = CommentOpenProject()
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="https://p.example/a"), **LIVE)
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="https://p.example/a"), **LIVE)
    assert len(chat.op.comments) == 1


@pytestmark_db
def test_a_different_proof_link_later_is_a_further_comment_and_never_an_edit(chat):
    chat.op = CommentOpenProject()
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="https://p.example/a"), **LIVE)
    chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="https://p.example/b"), **LIVE)
    texts = [t for _, t in chat.op.comments]
    assert len(texts) == 2 and texts[0].startswith("Proof link: https://p.example/a")
    assert texts[1].startswith("Proof link: https://p.example/b") and texts[0] != texts[1]
    assert chat.entries()[0].proof_link == "https://p.example/b"


@pytestmark_db
def test_a_proof_link_that_could_not_be_posted_is_kept_and_retried_without_a_duplicate(chat):
    from daily_task_bot.db.models import ExternalSyncRecord
    chat.op = CommentOpenProject()
    chat.op.fail_comment = True
    reply = chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="https://p.example/a"), **LIVE)
    assert chat.op.comments == [] and "✓ Saved #101" in _all_text(reply)
    assert "proof link for #101 will be retried" in _all_text(reply)
    [record] = chat.session.scalars(select(ExternalSyncRecord).where(
        ExternalSyncRecord.target == "openproject_comment")).all()
    assert record.status == "retry_wait"
    # the link is on the task although the reply was lost: the retry finds its marker and posts nothing again
    chat.op.fail_comment = False
    chat.op.comments.append((101, f"Proof link: https://p.example/a\n[{record.idempotency_key}]"))
    from daily_task_bot.services.openproject_time_sync import process_record
    record.next_attempt_at = None
    result = asyncio.run(process_record(chat.session, record, chat.op, now=NOW, statuses=asyncio.run(
        chat.op.get_statuses()), time_activity_id=4))
    assert result.action == "reused" and len(chat.op.comments) == 1 and record.status == "sent"


@pytestmark_db
def test_a_proof_link_typed_without_hours_is_not_dropped_silently(chat):
    chat.op = CommentOpenProject()
    reply = chat.send(_proof_click(101, PAGE_SAVE, proof="https://p.example/a"), **LIVE)
    assert "enter the hours worked" in _all_text(reply) and chat.entries() == [] and chat.op.comments == []
    assert _boxes(reply)["proof_101"]["value"] == "https://p.example/a"


@pytestmark_db
def test_a_very_long_proof_is_refused_and_nothing_is_saved(chat):
    chat.op = CommentOpenProject()
    reply = chat.send(_proof_click(101, PAGE_SAVE, hours="1", work="Tested", proof="x" * 1001), **LIVE)
    assert "proof link for #101 is too long" in _all_text(reply) and chat.entries() == []
