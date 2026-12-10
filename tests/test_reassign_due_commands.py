"""The REASSIGN [task] and DUE [task] commands: one small card each, never the DSR form.

Offline: a fake OpenProject and a rolled-back database.
"""

import argparse
import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.api.addon import KNOWN_ACTIONS, to_addon_response, to_chat_event
from daily_task_bot.clients.openproject import OpenProjectHttpError, Status, WorkPackageDetail
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import Employee, TaskReassignment
from daily_task_bot.domain.chat_cards import (
    REASSIGN_FUNCTION,
    SET_DATES_FUNCTION,
    assignee_field,
    due_field,
    hours_field,
    start_field,
)
from daily_task_bot.domain.chat_commands import HELP_TEXT, parse_command
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=TZ)
ME, ASHA, RAKESH = 42, 51, 52
CHAT_USER = "users/700042"
TASKS = (101, 102)
PEOPLE = [(ME, "Lavanya"), (ASHA, "Asha K"), (RAKESH, "Rakesh M")]


# ---- the commands (pure) ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text, name", [("REASSIGN 2214", "REASSIGN"), ("reassign #2214", "REASSIGN"),
                                        ("DUE 2214", "DUE"), ("due #2214", "DUE"), ("DATE 2214", "DUE"),
                                        ("dates 2214", "DUE")])
def test_the_commands_take_a_task_id(text, name):
    command = parse_command(text)
    assert command.name == name and command.args == {"task": 2214} and command.error is None


@pytest.mark.parametrize("text", ["REASSIGN", "REASSIGN abc", "REASSIGN 1 2", "DUE", "DUE abc", "DATE 1 2", "DUE 0"])
def test_a_missing_or_bad_task_gives_the_usage(text):
    command = parse_command(text)
    assert command.error and command.error.startswith("Use: ") and "[task]" in command.error


def test_help_lists_both_commands():
    assert "REASSIGN [task]" in HELP_TEXT and "DUE [task]" in HELP_TEXT


def test_the_reassign_button_survives_the_add_on_layer():
    assert REASSIGN_FUNCTION in KNOWN_ACTIONS and SET_DATES_FUNCTION in KNOWN_ACTIONS
    body = {"cardsV2": [{"card": {"sections": [{"widgets": [{"buttonList": {"buttons": [
        {"text": "Reassign", "onClick": {"action": {"function": REASSIGN_FUNCTION,
                                                    "parameters": [{"key": "task", "value": "101"}]}}}]}}]}]}}]}
    wrapped = to_addon_response(body, "https://bot.example/chat", "MESSAGE")
    action = wrapped["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]["cardsV2"][0][
        "card"]["sections"][0]["widgets"][0]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert action["function"] == "https://bot.example/chat"
    click = {"chat": {"user": {"name": CHAT_USER}, "buttonClickedPayload": {"message": {}}},
             "commonEventObject": {"parameters": {p["key"]: p["value"] for p in action["parameters"]},
                                   "formInputs": {}}}
    assert to_chat_event(click)["common"]["invokedFunction"] == REASSIGN_FUNCTION


# ---- the flow (DB-backed) ------------------------------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False)}
        self.owner = {w: ME for w in TASKS}
        self.closed: set[int] = set()
        self.allowed = {w: list(PEOPLE) for w in TASKS}
        self.dates = {w: (date(2026, 12, 1), date(2026, 12, 12)) for w in TASKS}
        self.patches: list[tuple[int, int, int]] = []
        self.date_patches: list[tuple[int, date | None, date | None]] = []
        self.fail_with: Exception | None = None
        self.list_fails = False

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7,
                            status_is_closed=False, assignee_id=self.owner[w], start_date=self.dates[w][0],
                            due_date=self.dates[w][1])
                for w in TASKS if self.owner[w] == assignee_id and w not in self.closed]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in TASKS:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=self.owner[wp_id], status_is_closed=wp_id in self.closed,
                                 status_id=7, lock_version=3, can_update=True, start_date=self.dates[wp_id][0],
                                 due_date=self.dates[wp_id][1])

    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        return {7}

    async def get_available_assignees(self, wp_id):
        if self.list_fails:
            raise OpenProjectHttpError(500, None, "down")
        return list(self.allowed[wp_id])

    async def update_work_package_assignee(self, wp_id, *, lock_version, assignee_id):
        if self.fail_with:
            raise self.fail_with
        self.patches.append((wp_id, lock_version, assignee_id))
        self.owner[wp_id] = assignee_id

    async def update_work_package_dates(self, wp_id, *, lock_version, start_date=None, due_date=None):
        self.date_patches.append((wp_id, start_date, due_date))
        start, due = self.dates[wp_id]
        self.dates[wp_id] = (start_date or start, due_date or due)


def _settings(**kw):
    base = {"_env_file": None, "pilot_chat_user_ids": [CHAT_USER], "dsr_status_choices": [7],
            "timezone": "Asia/Kolkata", "allow_external_writes": True, "dry_run": False, "reassign_enabled": True}
    base.update(kw)
    return Settings(**base)


SPACE = {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"}


def _message(text, space=SPACE):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER}, "space": space, "message": {"text": text}}


def _button(function, wp, *, inputs=None, **parameters):
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE,
            "common": {"invokedFunction": function, "parameters": {"task": str(wp), **parameters},
                       "formInputs": inputs or {}}}


def _pick(wp, person):
    return {assignee_field(wp): {"stringInputs": {"value": [person]}}}


def _ms(day: date) -> str:
    return str(int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000))


class Chat:
    def __init__(self, session):
        self.session = session
        self.op = FakeOpenProject()

    def send(self, event, **settings):
        return asyncio.run(handle_chat_event(event, session=self.session, op_client=self.op,
                                             settings=_settings(**settings), now=NOW))

    def records(self):
        return self.session.scalars(select(TaskReassignment)).all()


def _sections(card):
    return card["cardsV2"][0]["card"]["sections"]


def _widgets(card):
    return [w for s in _sections(card) for w in s.get("widgets", [])]


def _all(card):
    return json.dumps(card, ensure_ascii=False)


def _buttons(card):
    return [b for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]


def _pickers(card):
    found = {}
    for w in _widgets(card):
        for item in w.get("columns", {}).get("columnItems", []):
            for inner in item["widgets"]:
                if "dateTimePicker" in inner:
                    found[inner["dateTimePicker"]["name"]] = inner["dateTimePicker"]
    return found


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
    s.add(Employee(name="Lavanya", email=f"cmds-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=ME, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield Chat(s)
    s.close()
    transaction.rollback()
    connection.close()


# ---- REASSIGN [task] -----------------------------------------------------------------------------------

@pytestmark_db
def test_reassign_shows_only_the_dropdown_and_the_button_not_the_dsr_card(chat):
    card = chat.send(_message("REASSIGN 101"))
    assert card["cardsV2"][0]["cardId"] == "reassign-101"
    assert "Reassign task #101" in _all(card) and "Task 101" in _all(card)
    dropdowns = [w["selectionInput"] for w in _widgets(card) if "selectionInput" in w]
    assert [d["name"] for d in dropdowns] == [assignee_field(101)]
    assert [i["text"] for i in dropdowns[0]["items"]] == ["Choose a person", "Asha K", "Rakesh M"]  # not me
    assert [b["text"] for b in _buttons(card)] == ["Reassign"]
    assert _buttons(card)[0]["onClick"]["action"]["function"] == REASSIGN_FUNCTION
    assert not [w for w in _widgets(card) if "textInput" in w]  # no hours, work or remaining boxes
    assert "Due" not in _all(card) and "Next" not in _all(card) and "Save" not in _all(card)


@pytestmark_db
def test_reassign_accepts_the_number_from_the_tasks_list_too(chat):
    assert chat.send(_message("REASSIGN 2"))["cardsV2"][0]["cardId"] == "reassign-102"


@pytestmark_db
def test_reassign_of_a_task_that_is_not_yours_is_refused(chat):
    chat.op.owner[102] = RAKESH
    assert "not one of your open tasks" in chat.send(_message("REASSIGN 102"))["text"]
    assert "not one of your open tasks" in chat.send(_message("REASSIGN 9999"))["text"]


@pytestmark_db
@pytest.mark.parametrize("settings, text", [({"reassign_enabled": False}, "switched off"),
                                            ({"dry_run": True}, "switched off here"),
                                            ({"allow_external_writes": False}, "switched off here")])
def test_reassign_card_is_not_offered_while_the_feature_or_live_writes_are_off(chat, settings, text):
    assert text in chat.send(_message("REASSIGN 101"), **settings)["text"]


@pytestmark_db
def test_reassign_says_so_when_nobody_else_can_take_the_task(chat):
    chat.op.allowed[101] = [(ME, "Lavanya")]
    assert "No one else can be assigned #101" in chat.send(_message("REASSIGN 101"))["text"]


@pytestmark_db
def test_reassign_says_so_when_openproject_cannot_be_asked(chat):
    chat.op.list_fails = True
    assert "could not tell me who can take #101" in chat.send(_message("REASSIGN 101"))["text"]


@pytestmark_db
def test_the_reassign_button_gives_the_task_away_and_closes_the_card(chat):
    reply = chat.send(_button(REASSIGN_FUNCTION, 101, inputs=_pick(101, str(ASHA))))
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and reply["cardsV2"] == []
    assert "✓ #101 reassigned to Asha K. It is no longer on your list." in reply["text"]
    assert chat.op.patches == [(101, 3, ASHA)] and chat.op.owner[101] == ASHA
    [record] = chat.records()
    assert (record.work_package_id, record.to_openproject_user_id, record.from_openproject_user_id) == (101, ASHA, ME)


@pytestmark_db
def test_the_reassign_button_with_nobody_picked_keeps_the_card_and_says_why(chat):
    reply = chat.send(_button(REASSIGN_FUNCTION, 101, inputs=_pick(101, "")))
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and reply["cardsV2"][0]["cardId"] == "reassign-101"
    assert "Pick a person" in _all(reply) and "#C05621" in _all(reply)
    assert chat.op.patches == [] and chat.records() == []


@pytestmark_db
def test_openproject_refusing_keeps_the_card_with_its_reason(chat):
    chat.op.fail_with = OpenProjectHttpError(422, "x", "Assignee is invalid.")
    reply = chat.send(_button(REASSIGN_FUNCTION, 101, inputs=_pick(101, str(ASHA))))
    assert reply["cardsV2"][0]["cardId"] == "reassign-101" and "Assignee is invalid." in _all(reply)
    assert chat.records() == []


@pytestmark_db
def test_a_task_that_left_you_meanwhile_closes_the_card_with_the_reason(chat):
    chat.op.owner[101] = RAKESH
    reply = chat.send(_button(REASSIGN_FUNCTION, 101, inputs=_pick(101, str(ASHA))))
    assert reply["cardsV2"] == [] and "is not assigned to you" in reply["text"] and chat.op.patches == []


@pytestmark_db
def test_a_person_openproject_does_not_allow_is_refused_even_if_the_form_says_so(chat):
    reply = chat.send(_button(REASSIGN_FUNCTION, 101, inputs=_pick(101, "999")))
    assert "does not allow that person" in _all(reply) and chat.op.patches == []


@pytestmark_db
def test_a_bad_task_on_the_button_is_refused(chat):
    assert "not available" in chat.send(_button(REASSIGN_FUNCTION, "abc"))["text"]


# ---- DUE [task] ----------------------------------------------------------------------------------------

@pytestmark_db
def test_due_shows_only_the_two_dates_and_set_not_the_dsr_card(chat):
    card = chat.send(_message("DUE 101"))
    assert card["cardsV2"][0]["cardId"] == "due-101" and "Change dates of task #101" in _all(card)
    pickers = _pickers(card)
    assert set(pickers) == {start_field(101), due_field(101)}
    assert pickers[start_field(101)]["valueMsEpoch"] == _ms(date(2026, 12, 1))
    assert pickers[due_field(101)]["valueMsEpoch"] == _ms(date(2026, 12, 12))
    buttons = _buttons(card)
    assert [b["text"] for b in buttons] == ["Set"] and buttons[0]["onClick"]["action"]["function"] == SET_DATES_FUNCTION
    assert {p["key"]: p["value"] for p in buttons[0]["onClick"]["action"]["parameters"]}["view"] == "card"
    assert not [w for w in _widgets(card) if "textInput" in w or "selectionInput" in w]
    assert "Next" not in _all(card) and "Save" not in _all(card) and "Reassign" not in _all(card)


@pytestmark_db
def test_due_works_with_the_date_alias_and_a_list_number(chat):
    assert chat.send(_message("date 101"))["cardsV2"][0]["cardId"] == "due-101"
    assert chat.send(_message("DUE 2"))["cardsV2"][0]["cardId"] == "due-102"


@pytestmark_db
def test_due_of_a_task_that_is_not_yours_is_refused(chat):
    chat.op.owner[101] = RAKESH
    assert "not one of your open tasks" in chat.send(_message("DUE 101"))["text"]


@pytestmark_db
def test_due_card_shows_for_a_task_with_no_dates_too(chat):
    chat.op.dates[101] = (None, None)
    pickers = _pickers(chat.send(_message("DUE 101")))
    assert "valueMsEpoch" not in pickers[start_field(101)] and "valueMsEpoch" not in pickers[due_field(101)]


def _set_click(wp, *, due=None, start=None, shown="101:2026-12-01:2026-12-12"):
    inputs = {}
    if due:
        inputs[due_field(wp)] = {"dateInput": {"msSinceEpoch": _ms(due)}}
    if start:
        inputs[start_field(wp)] = {"dateInput": {"msSinceEpoch": _ms(start)}}
    return _button(SET_DATES_FUNCTION, wp, inputs=inputs, shown_dates=shown, view="card")


@pytestmark_db
def test_set_on_the_due_card_updates_openproject_and_redraws_the_card_in_place(chat):
    reply = chat.send(_set_click(101, due=date(2026, 12, 18)))
    assert chat.op.date_patches == [(101, None, date(2026, 12, 18))]
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and reply["cardsV2"][0]["cardId"] == "due-101"
    assert "Updated in OpenProject: #101 due date changed from 12 Dec to 18 Dec." in _all(reply)
    assert "#2F855A" in _all(reply)  # green
    assert _pickers(reply)[due_field(101)]["valueMsEpoch"] == _ms(date(2026, 12, 18))  # shows the new date
    assert "text" not in reply  # no separate chat message


@pytestmark_db
def test_set_on_the_due_card_with_nothing_picked_says_so_on_the_card(chat):
    reply = chat.send(_set_click(101))
    assert chat.op.date_patches == [] and reply["cardsV2"][0]["cardId"] == "due-101"
    assert "pick a start or end date first" in _all(reply) and "#C05621" in _all(reply)


@pytestmark_db
def test_set_on_the_due_card_refused_by_the_end_before_start_rule_stays_on_the_card(chat):
    reply = chat.send(_set_click(101, due=date(2026, 11, 1)))
    assert chat.op.date_patches == [] and "before it starts" in _all(reply) and reply["cardsV2"][0]["cardId"] == "due-101"


@pytestmark_db
def test_set_on_a_dsr_card_still_answers_with_a_message(chat):
    event = _set_click(101, due=date(2026, 12, 18))
    del event["common"]["parameters"]["view"]
    reply = chat.send(event)
    assert "Updated in OpenProject" in reply["text"] and "cardsV2" not in reply


# ---- both commands -------------------------------------------------------------------------------------

@pytestmark_db
@pytest.mark.parametrize("text", ["REASSIGN 101", "DUE 101", "DATE 101"])
def test_the_commands_are_private_only(chat, text):
    room = {"name": "spaces/ROOM", "type": "ROOM", "spaceType": "SPACE"}
    reply = chat.send(_message(text, space=room))
    assert "message me privately" in reply.get("text", "")


@pytestmark_db
def test_the_commands_never_return_the_dsr_form(chat):
    for text in ("REASSIGN 101", "DUE 101"):
        card = chat.send(_message(text))
        assert hours_field(101) not in _all(card) and "Daily status report" not in _all(card)
