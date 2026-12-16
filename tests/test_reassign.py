"""Giving a task to someone else from Chat: the card row, the OpenProject write and every refusal.

Offline: a fake OpenProject and a rolled-back database.
"""

import argparse
import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from cardutil import flat_widgets
from daily_task_bot.clients.openproject import (
    OpenProjectClient,
    OpenProjectHttpError,
    Status,
    WorkPackageDetail,
    WritesDisabledError,
)
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import DsrEntry, Employee, ExternalSyncRecord, TaskReassignment
from daily_task_bot.domain.chat_cards import (
    MAX_ASSIGNEES,
    PAGE_FUNCTION,
    PAGE_PICK,
    PAGE_REASSIGN,
    PAGE_SAVE,
    CardTask,
    StatusChoice,
    assignee_field,
    build_task_page_card,
    build_task_reassign_card,
    hours_field,
    work_field,
)
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.chat_events import handle_chat_event

BASE = "https://op.example.test"
ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=TZ)
TODAY = date(2026, 12, 10)
ME, ASHA, RAKESH = 42, 51, 52
CHAT_USER = "users/700042"
TASKS = (101, 102)
PEOPLE = [(ASHA, "Asha K"), (RAKESH, "Rakesh M")]


def _task(wp=101):
    return CardTask(wp, f"Task {wp}", "In progress", date(2026, 12, 12), "DUE_SOON")


# ---- the card row (pure) ----------------------------------------------------------------------------------

def _sections(card):
    return card["cardsV2"][0]["card"]["sections"]


def _widgets(card):
    return flat_widgets(card)


def _card(**kw):
    return build_task_page_card(employee_name="Lavanya", dsr_date=TODAY, task=_task(), position=1, total=2,
                                saved_count=0, status_choices=[StatusChoice(7, "In progress")], **kw)


def _reassign_card(people=PEOPLE):
    return build_task_reassign_card(employee_name="Lavanya", dsr_date=TODAY, task=_task(), people=people)


def test_the_reassign_card_has_a_dropdown_of_people_a_reassign_button_and_back():
    card = _reassign_card()
    widgets = _widgets(card)
    dropdown = next(w for w in widgets if "selectionInput" in w)["selectionInput"]
    assert dropdown["name"] == assignee_field(101) and dropdown["type"] == "DROPDOWN"
    assert [i["text"] for i in dropdown["items"]] == ["Choose a person", "Asha K", "Rakesh M"]
    assert [i["value"] for i in dropdown["items"]] == ["", str(ASHA), str(RAKESH)]
    assert [i["selected"] for i in dropdown["items"]] == [True, False, False]
    buttons = next(w for w in widgets if "buttonList" in w)["buttonList"]["buttons"]
    assert [b["text"] for b in buttons] == ["Reassign"]
    back = [b for w in widgets if "buttonList" in w for b in w["buttonList"]["buttons"]][-1]
    assert back["text"] == "Back"
    params = {p["key"]: p["value"] for p in buttons[0]["onClick"]["action"]["parameters"]}
    assert buttons[0]["onClick"]["action"]["function"] == PAGE_FUNCTION
    assert params == {"dsr_date": TODAY.isoformat(), "task": "101", "do": PAGE_REASSIGN}
    assert {p["key"]: p["value"] for p in back["onClick"]["action"]["parameters"]}["do"] == "open"


def test_a_long_list_is_cut_to_what_a_dropdown_can_hold():
    many = [(1000 + i, f"Person {i}") for i in range(250)]
    items = next(w for w in _widgets(_reassign_card(many)) if "selectionInput" in w)["selectionInput"]["items"]
    assert len(items) == MAX_ASSIGNEES + 1 <= 100


def _foot_buttons(card):
    """The short buttons in the row above Previous / Next / Save."""
    return [b["text"] for b in _sections(card)[-2]["widgets"][0]["buttonList"]["buttons"]]


def test_the_card_shows_the_reassign_button_only_when_there_are_people_to_pick():
    assert _foot_buttons(_card()) == ["Due date"]
    assert _foot_buttons(_card(assignees=[])) == ["Due date"]
    assert _foot_buttons(_card(assignees=PEOPLE)) == ["Due date", "Reassign"]
    assert not any("selectionInput" in w and w["selectionInput"]["name"] == assignee_field(101)
                   for w in _widgets(_card(assignees=PEOPLE)))  # the list opens on its own card


def test_save_and_next_never_give_the_task_away():
    card = _card(assignees=PEOPLE)
    actions = {p["value"] for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]
               for p in b["onClick"]["action"]["parameters"] if p["key"] == "do"}
    assert actions == {PAGE_SAVE, "next", "due", PAGE_PICK}
    assert PAGE_REASSIGN not in actions  # only the button on the Reassign card does that


# ---- the client ----------------------------------------------------------------------------------------

@respx.mock
async def test_the_assignee_patch_body_is_the_lock_version_and_the_new_assignee():
    patch = respx.patch(f"{BASE}/api/v3/work_packages/2481").mock(return_value=httpx.Response(200, json={}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        await op.update_work_package_assignee(2481, lock_version=4, assignee_id=51)
    assert json.loads(patch.calls[0].request.content) == {
        "lockVersion": 4, "_links": {"assignee": {"href": "/api/v3/users/51"}}}


@respx.mock
async def test_the_assignee_change_is_refused_while_writes_are_disabled():
    patch = respx.patch(f"{BASE}/api/v3/work_packages/2481").mock(return_value=httpx.Response(200, json={}))
    async with OpenProjectClient(BASE, "k") as op:
        with pytest.raises(WritesDisabledError):
            await op.update_work_package_assignee(2481, lock_version=4, assignee_id=51)
    assert patch.call_count == 0


@respx.mock
async def test_openproject_refusing_the_assignee_is_raised_with_its_message():
    respx.patch(f"{BASE}/api/v3/work_packages/2481").mock(return_value=httpx.Response(
        422, json={"errorIdentifier": "urn:openproject-org:api:v3:errors:PropertyConstraintViolation",
                   "message": "Assignee is invalid."}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        with pytest.raises(OpenProjectHttpError) as error:
            await op.update_work_package_assignee(2481, lock_version=4, assignee_id=51)
    assert error.value.message == "Assignee is invalid."


@respx.mock
async def test_available_assignees_are_active_users_sorted_by_name():
    route = respx.get(f"{BASE}/api/v3/work_packages/2481/available_assignees").mock(return_value=httpx.Response(
        200, json={"_embedded": {"elements": [
            {"_type": "User", "id": 52, "name": "rakesh M", "status": "active"},
            {"_type": "User", "id": 51, "name": "Asha K", "status": "active"},
            {"_type": "Group", "id": 9, "name": "Developers"},
            {"_type": "User", "id": 53, "name": "Locked Person", "status": "locked"},
            {"_type": "PlaceholderUser", "id": 54, "name": "TBD"},
            {"_type": "User", "id": 55, "name": "  "},
        ]}}))
    async with OpenProjectClient(BASE, "k") as op:  # reading needs no write permission
        assert await op.get_available_assignees(2481) == [(51, "Asha K"), (52, "rakesh M")]
    assert route.call_count == 1 and route.calls[0].request.method == "GET"


# ---- the flow (DB-backed) ------------------------------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.statuses = {7: Status(7, "In progress", False)}
        self.owner = {w: ME for w in TASKS}  # who each task is assigned to now
        self.closed: set[int] = set()
        self.allowed = {w: list(PEOPLE) for w in TASKS}
        self.patches: list[tuple[int, int, int]] = []
        self.ignore_patch = False  # OpenProject accepts the request but does not change anything
        self.fail_with: Exception | None = None

    async def get_statuses(self):
        return self.statuses

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=w, subject=f"Task {w}", status_name="In progress", status_id=7,
                            status_is_closed=False, assignee_id=self.owner[w],
                            start_date=date(2026, 12, 1), due_date=date(2026, 12, 12))
                for w in TASKS if self.owner[w] == assignee_id and w not in self.closed]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in TASKS:
            return None
        return WorkPackageDetail(id=wp_id, assignee_id=self.owner[wp_id], status_is_closed=wp_id in self.closed,
                                 status_id=7, lock_version=3, can_update=True,
                                 start_date=date(2026, 12, 1), due_date=date(2026, 12, 12))

    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        return {7}

    async def get_available_assignees(self, wp_id):
        return list(self.allowed[wp_id])

    async def update_work_package_assignee(self, wp_id, *, lock_version, assignee_id):
        if self.fail_with:
            raise self.fail_with
        self.patches.append((wp_id, lock_version, assignee_id))
        if not self.ignore_patch:
            self.owner[wp_id] = assignee_id


def _settings(**kw):
    base = {"_env_file": None, "pilot_chat_user_ids": [CHAT_USER], "dsr_status_choices": [7],
            "timezone": "Asia/Kolkata", "allow_external_writes": True, "dry_run": False,
            "reassign_enabled": True}
    base.update(kw)
    return Settings(**base)


SPACE = {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"}


def _message(text):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER}, "space": SPACE, "message": {"text": text}}


def _click(wp, do=PAGE_REASSIGN, *, person="", hours="", work=""):
    inputs = {assignee_field(wp): {"stringInputs": {"value": [person]}},
              hours_field(wp): {"stringInputs": {"value": [hours]}},
              work_field(wp): {"stringInputs": {"value": [work]}}}
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE,
            "common": {"invokedFunction": PAGE_FUNCTION,
                       "parameters": {"dsr_date": TODAY.isoformat(), "task": str(wp), "do": do},
                       "formInputs": inputs}}


def _click_pick(wp):
    return _click(wp, PAGE_PICK)


class Chat:
    def __init__(self, session):
        self.session = session
        self.op = FakeOpenProject()

    def send(self, event, **settings):
        return asyncio.run(handle_chat_event(event, session=self.session, op_client=self.op,
                                             settings=_settings(**settings), now=NOW))

    def records(self):
        return self.session.scalars(select(TaskReassignment)).all()


def _text(card):
    return json.dumps(card, ensure_ascii=False)


def _shown_task(card):
    for w in _widgets(card):
        label = w.get("decoratedText", {}).get("topLabel", "")
        if label.startswith("#"):
            return int(label[1:].split()[0])
    return None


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
    s.add(Employee(name="Lavanya", email=f"reassign-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=ME, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield Chat(s)
    s.close()
    transaction.rollback()
    connection.close()


@pytestmark_db
def test_the_migration_creates_the_reassignment_record(engine):
    assert "task_reassignments" in inspect(engine).get_table_names()


@pytestmark_db
def test_the_card_offers_the_people_openproject_allows_except_yourself(chat):
    chat.op.allowed[101] = [(ME, "Lavanya"), (ASHA, "Asha K"), (RAKESH, "Rakesh M")]
    card = chat.send(_click_pick(101))  # the Reassign button on the task card opens the list
    names = [i["text"] for w in _widgets(card) if w.get("selectionInput", {}).get("name") == assignee_field(101)
             for i in w["selectionInput"]["items"]]
    assert names == ["Choose a person", "Asha K", "Rakesh M"]
    assert "Reassign" in _foot_buttons(chat.send(_message("DSR")))


@pytestmark_db
def test_no_reassign_button_while_the_feature_is_off_or_live_writes_are_off(chat):
    for kw in ({"reassign_enabled": False}, {"allow_external_writes": False}, {"dry_run": True}):
        assert "Reassign" not in _foot_buttons(chat.send(_message("DSR"), **kw)), kw


@pytestmark_db
def test_the_card_still_opens_when_openproject_cannot_list_the_people(chat):
    async def boom(wp_id):
        raise OpenProjectHttpError(500, None, "down")
    chat.op.get_available_assignees = boom  # type: ignore[method-assign]
    card = chat.send(_message("DSR"))
    assert _shown_task(card) == 101 and "Reassign" not in _foot_buttons(card)


@pytestmark_db
def test_reassign_changes_the_assignee_at_once_and_shows_the_next_task(chat):
    reply = chat.send(_click(101, person=str(ASHA)))
    assert chat.op.patches == [(101, 3, ASHA)] and chat.op.owner[101] == ASHA
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and "text" not in reply
    assert "✓ #101 reassigned to Asha K. It is no longer on your list." in _text(reply)
    assert _shown_task(reply) == 102 and "Task 1 of 1" in _text(reply)  # the next task took its place
    [record] = chat.records()
    assert (record.work_package_id, record.to_openproject_user_id, record.to_name, record.from_openproject_user_id) \
        == (101, ASHA, "Asha K", ME)


@pytestmark_db
def test_the_task_is_not_on_the_old_assignees_list_afterwards(chat):
    chat.send(_click(101, person=str(RAKESH)))
    assert "#101" not in chat.send(_message("TASKS"))["text"]
    assert _shown_task(chat.send(_message("DSR"))) == 102


@pytestmark_db
def test_reassigning_the_last_task_shows_the_summary_with_no_tasks(chat):
    chat.op.owner[102] = ASHA  # only #101 is mine
    reply = chat.send(_click(101, person=str(ASHA)))
    assert _shown_task(reply) is None and "no open tasks" in _text(reply) and "reassigned to Asha K" in _text(reply)


@pytestmark_db
def test_the_typed_boxes_are_not_saved_by_reassign(chat):
    chat.send(_click(101, person=str(ASHA), hours="3", work="typed"))
    assert chat.session.scalars(select(DsrEntry)).all() == []


@pytestmark_db
def test_pressing_reassign_with_nobody_picked_changes_nothing(chat):
    reply = chat.send(_click(101, person=""))
    assert "Pick a person" in _text(reply) and _shown_task(reply) == 101 and chat.op.patches == []


@pytestmark_db
def test_a_refusal_keeps_you_on_the_card_with_what_you_typed(chat):
    reply = chat.send(_click(101, person="999", hours="2", work="half typed"))  # not an allowed person
    assert "does not allow that person" in _text(reply) and "#C05621" in _text(reply)
    assert _shown_task(reply) == 101 and chat.op.patches == [] and chat.records() == []
    assert "Reassign task" in _text(reply)  # still on the Reassign card, with the reason above it
    assert any(w.get("selectionInput", {}).get("name") == assignee_field(101) for w in _widgets(reply))


@pytestmark_db
@pytest.mark.parametrize("settings, text", [({"reassign_enabled": False}, "switched off"),
                                            ({"dry_run": True}, "switched off here"),
                                            ({"allow_external_writes": False}, "switched off here")])
def test_nothing_is_sent_while_the_feature_or_live_writes_are_off(chat, settings, text):
    reply = chat.send(_click(101, person=str(ASHA)), **settings)
    assert text in _text(reply) and chat.op.patches == [] and chat.records() == []


@pytestmark_db
def test_a_task_that_is_no_longer_yours_is_not_given_away(chat):
    chat.op.owner[101] = RAKESH  # someone else already took it
    reply = chat.send(_click(101, person=str(ASHA)))
    assert "is not assigned to you" in _text(reply) and chat.op.patches == []


@pytestmark_db
def test_a_closed_task_is_not_reassigned(chat):
    chat.op.closed.add(101)
    assert "is closed" in _text(chat.send(_click(101, person=str(ASHA)))) and chat.op.patches == []


@pytestmark_db
def test_you_cannot_reassign_a_task_to_yourself(chat):
    assert "already yours" in _text(chat.send(_click(101, person=str(ME)))) and chat.op.patches == []


@pytestmark_db
def test_a_non_numeric_person_is_treated_as_nobody(chat):
    assert "Pick a person" in _text(chat.send(_click(101, person="abc; drop table"))) and chat.op.patches == []


@pytestmark_db
def test_openproject_refusing_the_change_is_reported_with_its_reason(chat):
    chat.op.fail_with = OpenProjectHttpError(422, "x", "Assignee is invalid.")
    reply = chat.send(_click(101, person=str(ASHA)))
    assert "Not reassigned" in _text(reply) and "Assignee is invalid." in _text(reply)
    assert _shown_task(reply) == 101 and chat.records() == []


@pytestmark_db
def test_success_is_claimed_only_when_openproject_shows_the_new_assignee(chat):
    chat.op.ignore_patch = True  # the request is accepted, the assignee does not change
    reply = chat.send(_click(101, person=str(ASHA)))
    assert "did not change the assignee" in _text(reply) and "✓" not in _text(reply)
    assert _shown_task(reply) == 101 and chat.records() == []


@pytestmark_db
def test_a_card_from_another_day_cannot_reassign(chat):
    event = _click(101, person=str(ASHA))
    event["common"]["parameters"]["dsr_date"] = "2026-12-09"
    assert "different day" in chat.send(event)["text"] and chat.op.patches == []


@pytestmark_db
def test_hours_not_yet_in_openproject_are_mentioned_when_the_task_moves(chat):
    chat.send(_click(101, PAGE_SAVE, hours="2", work="worked on it"))  # saved, not sent to OpenProject yet
    reply = chat.send(_click(101, person=str(ASHA)))
    assert "reassigned to Asha K" in _text(reply) and "may be flagged for review" in _text(reply)
    assert chat.op.patches == [(101, 3, ASHA)]  # allowed anyway; the person is told


@pytestmark_db
def test_hours_already_sent_add_no_warning(chat):
    chat.send(_click(101, PAGE_SAVE, hours="2", work="worked on it"))
    entry = chat.session.scalars(select(DsrEntry)).one()
    employee = chat.session.scalars(select(Employee)).one()
    chat.session.add(ExternalSyncRecord(dsr_entry_id=entry.id, employee_id=employee.id, target="openproject_time",
                                        idempotency_key="reassign-test-key", payload_hash="x", status="sent",
                                        sent_at=NOW))
    chat.session.flush()
    reply = chat.send(_click(101, person=str(ASHA)))
    assert "may be flagged" not in _text(reply) and "reassigned to Asha K" in _text(reply)


@pytestmark_db
def test_no_hours_today_means_no_warning(chat):
    assert "may be flagged" not in _text(chat.send(_click(101, person=str(ASHA))))
