"""Adding a task from Chat: the OpenProject calls, the card, the command, the DSR button and every refusal.

Offline: a fake OpenProject (and respx for the client's own requests) and a rolled-back database.
"""

import argparse
import asyncio
import json
from datetime import UTC, date, datetime, timedelta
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
from daily_task_bot.api.addon import ACTION_PARAM, KNOWN_ACTIONS, to_addon_response
from daily_task_bot.clients.openproject import (
    OpenProjectClient,
    OpenProjectHttpError,
    ProjectRecord,
    Status,
    WorkPackageDetail,
    WritesDisabledError,
)
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import DsrEntry, Employee, TaskCreation
from daily_task_bot.domain.chat_cards import (
    MAX_NEWTASK_PROJECTS,
    NEWTASK_FUNCTION,
    NEWTASK_TYPES,
    NT_DESC,
    NT_HOURS,
    NT_PROJECT,
    NT_DUE,
    NT_TITLE,
    NT_TYPE,
    NT_WORK,
    PAGE_FUNCTION,
    PAGE_NEWTASK,
    CardTask,
    StatusChoice,
    build_dsr_summary_card,
    build_new_task_card,
    build_task_page_card,
)
from daily_task_bot.domain.chat_commands import parse_command
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services import chat_events
from daily_task_bot.services.chat_events import handle_chat_event
from daily_task_bot.services.project_catalog import ProjectCatalog

BASE = "https://op.example.test"
ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=TZ)
TODAY = date(2026, 12, 15)
ME = 42
CHAT_USER = "users/700042"
CLIENT_ID, PRISM, MAQ_QA, SERVICE_DESK, NOT_MINE, SERVICE_SUB = 18, 46, 39, 22, 99, 23
PROJECTS = [ProjectRecord(CLIENT_ID, "L&T Valves", None), ProjectRecord(PRISM, "L&TV_PRISM_Support", CLIENT_ID),
            ProjectRecord(MAQ_QA, "L&TV_MAQ_QA", CLIENT_ID), ProjectRecord(SERVICE_DESK, "TYN_Service Desk", None),
            ProjectRecord(NOT_MINE, "Someone Else's Project", SERVICE_DESK),
            ProjectRecord(SERVICE_SUB, "TYN_Support_QA", SERVICE_DESK)]
TYPES = [(1, "Task"), (5, "Epic"), (6, "User story"), (7, "Bug")]


def _status_dict():
    return {7: Status(7, "In progress", False), 1: Status(1, "New", False)}


# ---- the client (respx) ---------------------------------------------------------------------------------------

@respx.mock
async def test_the_create_body_is_the_title_dates_type_assignee_and_description():
    post = respx.post(f"{BASE}/api/v3/projects/46/work_packages").mock(
        return_value=httpx.Response(201, json={"id": 3500}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        new_id = await op.create_work_package(46, subject="BRD discussion", type_id=1, assignee_id=42,
                                              start_date=TODAY, due_date=TODAY, description="Notes")
    assert new_id == 3500
    assert json.loads(post.calls[0].request.content) == {
        "subject": "BRD discussion", "startDate": "2026-12-15", "dueDate": "2026-12-15",
        "description": {"raw": "Notes"},
        "_links": {"type": {"href": "/api/v3/types/1"}, "assignee": {"href": "/api/v3/users/42"}}}


@respx.mock
async def test_creating_is_refused_while_writes_are_disabled():
    post = respx.post(f"{BASE}/api/v3/projects/46/work_packages").mock(return_value=httpx.Response(201, json={"id": 1}))
    async with OpenProjectClient(BASE, "k") as op:
        with pytest.raises(WritesDisabledError):
            await op.create_work_package(46, subject="x", type_id=1, assignee_id=42, start_date=TODAY, due_date=TODAY)
    assert post.call_count == 0


@respx.mock
async def test_openproject_refusing_the_task_is_raised_with_its_message():
    respx.post(f"{BASE}/api/v3/projects/46/work_packages").mock(return_value=httpx.Response(
        422, json={"errorIdentifier": "urn:openproject-org:api:v3:errors:PropertyConstraintViolation",
                   "message": "Type is invalid."}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        with pytest.raises(OpenProjectHttpError) as error:
            await op.create_work_package(46, subject="x", type_id=1, assignee_id=42, start_date=TODAY, due_date=TODAY)
    assert error.value.message == "Type is invalid."


@respx.mock
async def test_the_check_posts_to_the_form_and_never_creates_anything():
    form = respx.post(f"{BASE}/api/v3/projects/46/work_packages/form").mock(return_value=httpx.Response(200, json={
        "_embedded": {"validationErrors": {"assignee": {"message": "The chosen user is not allowed."}}}}))
    create = respx.post(f"{BASE}/api/v3/projects/46/work_packages").mock(return_value=httpx.Response(201, json={"id": 1}))
    async with OpenProjectClient(BASE, "k") as op:  # a check needs no write permission
        problems = await op.validate_new_work_package(46, subject="x", type_id=1, assignee_id=42,
                                                      start_date=TODAY, due_date=TODAY)
    assert problems == {"assignee": "The chosen user is not allowed."}
    assert form.call_count == 1 and create.call_count == 0


@respx.mock
async def test_a_task_that_would_be_accepted_has_no_problems():
    respx.post(f"{BASE}/api/v3/projects/46/work_packages/form").mock(
        return_value=httpx.Response(200, json={"_embedded": {"validationErrors": {}}}))
    async with OpenProjectClient(BASE, "k") as op:
        assert await op.validate_new_work_package(46, subject="x", type_id=1, assignee_id=42,
                                                  start_date=TODAY, due_date=TODAY) == {}


@respx.mock
async def test_project_types_are_read_with_a_get():
    route = respx.get(f"{BASE}/api/v3/projects/46/types").mock(return_value=httpx.Response(200, json={
        "_embedded": {"elements": [{"id": 1, "name": "Task"}, {"id": 7, "name": "Bug"}]}}))
    async with OpenProjectClient(BASE, "k") as op:
        assert await op.get_project_types(46) == [(1, "Task"), (7, "Bug")]
    assert route.calls[0].request.method == "GET"


@respx.mock
async def test_a_users_projects_come_from_a_filtered_membership_list_users_only():
    def member(project, user):
        return {"_links": {"project": {"href": f"/api/v3/projects/{project}"},
                           "principal": {"href": f"/api/v3/users/{user}"}}}
    route = respx.get(f"{BASE}/api/v3/memberships").mock(return_value=httpx.Response(200, json={
        "total": 3, "_embedded": {"elements": [
            member(46, 42), member(39, 42),
            {"_links": {"project": {"href": "/api/v3/projects/7"}, "principal": {"href": "/api/v3/groups/9"}}}]}}))
    async with OpenProjectClient(BASE, "k") as op:
        assert await op.list_user_project_ids(42) == {46, 39}
    assert json.loads(route.calls[0].request.url.params["filters"]) == [
        {"principal": {"operator": "=", "values": ["42"]}}]


# ---- the command and the card (pure) ------------------------------------------------------------------------

def test_newtask_and_addtask_open_the_card_and_words_after_them_become_the_title():
    assert parse_command("NEWTASK").name == "NEWTASK" and parse_command("NEWTASK").args == {"title": ""}
    assert parse_command("addtask BRD discussion for L&T").args == {"title": "BRD discussion for L&T"}


def _widgets(card):
    return flat_widgets(card)


def _boxes(card):
    return {(w.get("selectionInput") or w.get("textInput"))["name"]: (w.get("selectionInput") or w.get("textInput"))
            for w in _widgets(card) if "selectionInput" in w or "textInput" in w}


def _card(**kw):
    base = {"employee_name": "Lavanya", "projects": [(PRISM, "L&T Valves › L&TV_PRISM_Support")], "dsr_date": TODAY,
            "from_dsr": False}
    base.update(kw)
    return build_new_task_card(**base)


def test_the_card_has_a_project_dropdown_a_type_dropdown_and_the_text_boxes():
    boxes = _boxes(_card())
    assert [i["text"] for i in boxes[NT_PROJECT]["items"]] == ["Choose a project", "L&T Valves › L&TV_PRISM_Support"]
    assert boxes[NT_PROJECT]["items"][0]["selected"] and boxes[NT_PROJECT]["type"] == "DROPDOWN"
    assert [i["value"] for i in boxes[NT_TYPE]["items"]] == list(NEWTASK_TYPES) == ["Task", "Bug", "User story"]
    assert [i["selected"] for i in boxes[NT_TYPE]["items"]] == [True, False, False]  # Task is the default
    assert {NT_TITLE, NT_DESC, NT_HOURS, NT_WORK} <= set(boxes)


def test_typed_values_stay_in_the_boxes_after_a_refusal():
    typed = {"project": str(PRISM), "type": "Bug", "title": "BRD", "description": "d", "hours": "2", "work": "w"}
    boxes = _boxes(_card(typed=typed, note="Not added: x"))
    assert [i["selected"] for i in boxes[NT_PROJECT]["items"]] == [False, True]
    assert [i["selected"] for i in boxes[NT_TYPE]["items"]] == [False, True, False]
    assert boxes[NT_TITLE]["value"] == "BRD" and boxes[NT_HOURS]["value"] == "2" and boxes[NT_WORK]["value"] == "w"
    assert "Not added: x" in json.dumps(_card(typed=typed, note="Not added: x"))


def test_create_and_cancel_carry_where_the_card_was_opened_from():
    for from_dsr, flag in ((True, "1"), (False, "0")):
        buttons = [b for w in _widgets(_card(from_dsr=from_dsr)) if "buttonList" in w for b in w["buttonList"]["buttons"]]
        assert [b["text"] for b in buttons] == ["Cancel", "Create task"]  # the main button in the right corner
        for button, do in zip(buttons, ("cancel", "create")):
            action = button["onClick"]["action"]
            params = {p["key"]: p["value"] for p in action["parameters"]}
            assert action["function"] == NEWTASK_FUNCTION
            assert params == {"dsr_date": TODAY.isoformat(), "from_dsr": flag, "do": do}


def test_a_long_project_list_is_cut_to_what_a_dropdown_can_hold():
    many = [(1000 + i, f"Project {i}") for i in range(250)]
    assert len(_boxes(_card(projects=many))[NT_PROJECT]["items"]) == MAX_NEWTASK_PROJECTS + 1 <= 100


def test_the_add_a_task_button_is_on_the_task_card_and_summary_only_when_allowed():
    task = CardTask(101, "Task", "In progress", date(2026, 12, 20), "DUE_SOON")

    def page(**kw):
        return build_task_page_card(employee_name="L", dsr_date=TODAY, task=task, position=1, total=2, saved_count=0,
                                    status_choices=[StatusChoice(7, "In progress")], **kw)

    def labels(card):
        return [b["text"] for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]

    assert "+ Add task" not in labels(page())
    assert "+ Add task" in labels(page(can_add_task=True))
    sections = page(can_add_task=True)["cardsV2"][0]["card"]["sections"]
    assert [b["text"] for b in sections[-2]["widgets"][0]["buttonList"]["buttons"]] == ["Due date", "+ Add task"]
    assert [b["text"] for b in sections[-1]["widgets"][0]["buttonList"]["buttons"]] == ["Next", "Save"]
    summary = build_dsr_summary_card(employee_name="L", dsr_date=TODAY, total=0, saved_count=0, missing=[],
                                     last_task_id=None, can_add_task=True)
    [button] = [b for w in _widgets(summary) if "buttonList" in w for b in w["buttonList"]["buttons"]]
    params = {p["key"]: p["value"] for p in button["onClick"]["action"]["parameters"]}
    assert button["text"] == "+ Add task" and params["do"] == PAGE_NEWTASK and params["task"] == "0"


def test_the_buttons_survive_the_add_on_wrapper():
    assert NEWTASK_FUNCTION in KNOWN_ACTIONS
    wrapped = to_addon_response(_card(), "https://bot.example/chat", "MESSAGE")
    card = wrapped["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]["cardsV2"][0]["card"]
    action = card["sections"][0]["widgets"][-1]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert action["function"] == "https://bot.example/chat"
    assert {"key": ACTION_PARAM, "value": NEWTASK_FUNCTION} in action["parameters"]


# ---- the flow (DB-backed) -------------------------------------------------------------------------------------

class FakeOpenProject:
    def __init__(self):
        self.member_of = {PRISM, MAQ_QA}
        self.types = {PRISM: list(TYPES), MAQ_QA: list(TYPES), SERVICE_SUB: [(21, "IT Support")]}
        self.problems: dict[str, str] = {}
        self.created: list[dict] = []
        self.next_id = 3500
        self.fail_create: Exception | None = None
        self.confirm_wrong_owner = False
        self.tasks: dict[int, tuple[str, int]] = {}  # new task ID -> (subject, owner)
        self.checks = 0

    async def get_statuses(self):
        return _status_dict()

    async def list_projects(self):
        return list(PROJECTS)

    async def list_user_project_ids(self, user_id):
        return set(self.member_of) if user_id == ME else set()

    async def get_project_types(self, project_id):
        return list(self.types.get(project_id, []))

    async def validate_new_work_package(self, project_id, **kw):
        self.checks += 1
        return dict(self.problems)

    async def create_work_package(self, project_id, *, subject, type_id, assignee_id, start_date, due_date,
                                  description=None):
        if self.fail_create:
            raise self.fail_create
        new_id = self.next_id
        self.next_id += 1
        self.created.append({"id": new_id, "project": project_id, "subject": subject, "type": type_id,
                             "assignee": assignee_id, "start": start_date, "due": due_date, "description": description})
        self.tasks[new_id] = (subject, assignee_id)
        return new_id

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [WorkPackage(id=i, subject=s, status_name="New", status_id=1, status_is_closed=False,
                            assignee_id=o, start_date=TODAY, due_date=TODAY)
                for i, (s, o) in self.tasks.items() if o == assignee_id]

    async def get_work_package(self, wp_id, statuses=None):
        if wp_id not in self.tasks:
            return None
        owner = 999 if self.confirm_wrong_owner else self.tasks[wp_id][1]
        return WorkPackageDetail(id=wp_id, assignee_id=owner, status_is_closed=False, status_id=1, lock_version=1,
                                 can_update=True, start_date=TODAY, due_date=TODAY)

    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        return {7}

    async def get_available_assignees(self, wp_id):
        return []


def _settings(**kw):
    base = {"_env_file": None, "pilot_chat_user_ids": [CHAT_USER], "dsr_status_choices": [7],
            "timezone": "Asia/Kolkata", "allow_external_writes": True, "dry_run": False,
            "create_tasks_enabled": True}
    base.update(kw)
    return Settings(**base)


SPACE = {"name": "spaces/DM", "type": "DM", "spaceType": "DIRECT_MESSAGE"}


def _message(text):
    return {"type": "MESSAGE", "user": {"name": CHAT_USER}, "space": SPACE, "message": {"text": text}}


def _inputs(due=TODAY, **kw):
    """The card's boxes. `due` is the date picked (today unless given); None leaves the picker empty."""
    values = {NT_PROJECT: str(PRISM), NT_TYPE: "Task", NT_TITLE: "BRD discussion for L&T phase 2", NT_DESC: "",
              NT_HOURS: "", NT_WORK: ""}
    values.update({{"project": NT_PROJECT, "type": NT_TYPE, "title": NT_TITLE, "description": NT_DESC,
                    "hours": NT_HOURS, "work": NT_WORK}[k]: v for k, v in kw.items()})
    inputs = {name: {"stringInputs": {"value": [value]}} for name, value in values.items()}
    if due is not None:
        inputs[NT_DUE] = {"dateInput": {"msSinceEpoch": str(int(
            datetime(due.year, due.month, due.day, tzinfo=UTC).timestamp() * 1000))}}
    return inputs


def _create(do="create", from_dsr="0", day=TODAY, **kw):
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE,
            "common": {"invokedFunction": NEWTASK_FUNCTION,
                       "parameters": {"dsr_date": day.isoformat(), "from_dsr": from_dsr, "do": do},
                       "formInputs": _inputs(**kw)}}


def _open_from_dsr():
    return {"type": "CARD_CLICKED", "user": {"name": CHAT_USER}, "space": SPACE,
            "common": {"invokedFunction": PAGE_FUNCTION,
                       "parameters": {"dsr_date": TODAY.isoformat(), "task": "0", "do": PAGE_NEWTASK},
                       "formInputs": {}}}


class Chat:
    def __init__(self, session):
        self.session = session
        self.op = FakeOpenProject()

    def send(self, event, **settings):
        return asyncio.run(handle_chat_event(event, session=self.session, op_client=self.op,
                                             settings=_settings(**settings), now=NOW))

    def records(self):
        return self.session.scalars(select(TaskCreation)).all()


def _text(body):
    return json.dumps(body, ensure_ascii=False)


_test_url = get_settings().test_database_url
TEST_URL = _test_url.get_secret_value() if _test_url else None
pytestmark_db = pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")


@pytest.fixture(autouse=True)
def fresh_catalog(monkeypatch):
    monkeypatch.setattr(chat_events, "CATALOG", ProjectCatalog())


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
    s.add(Employee(name="Lavanya", email=f"newtask-{datetime.now(TZ).timestamp()}@example.com",
                   openproject_user_id=ME, chat_user_id=CHAT_USER, is_active=True))
    s.flush()
    yield Chat(s)
    s.close()
    transaction.rollback()
    connection.close()


@pytestmark_db
def test_the_migration_creates_the_task_creation_record(engine):
    assert "task_creations" in inspect(engine).get_table_names()


@pytestmark_db
def test_newtask_lists_only_projects_the_employee_belongs_to_by_name(chat):
    card = chat.send(_message("NEWTASK"))
    items = [i["text"] for i in _boxes(card)[NT_PROJECT]["items"]]
    assert items == ["Choose a project", "L&T Valves › L&TV_MAQ_QA", "L&T Valves › L&TV_PRISM_Support"]
    assert "Someone Else's Project" not in _text(card)


@pytestmark_db
def test_a_main_project_is_never_offered_even_when_the_person_is_a_member(chat):
    chat.op.member_of = {CLIENT_ID, SERVICE_DESK, PRISM}  # two main projects and one sub-project
    items = [i["text"] for i in _boxes(chat.send(_message("NEWTASK")))[NT_PROJECT]["items"]]
    assert items == ["Choose a project", "L&T Valves › L&TV_PRISM_Support"]
    assert "TYN_Service Desk" not in " ".join(items)


@pytestmark_db
def test_a_person_only_in_main_projects_is_told_tasks_go_in_sub_projects(chat):
    chat.op.member_of = {CLIENT_ID, SERVICE_DESK}
    assert "sub-project" in chat.send(_message("NEWTASK"))["text"]


@pytestmark_db
def test_a_main_project_posted_by_hand_is_refused_and_nothing_is_created(chat):
    chat.op.member_of = {CLIENT_ID, PRISM}
    reply = _text(chat.send(_create(project=str(CLIENT_ID))))
    assert "sub-project, not in a main project" in reply and chat.op.created == []


@pytestmark_db
def test_words_after_newtask_fill_the_title(chat):
    card = chat.send(_message("NEWTASK BRD discussion for L&T phase 2"))
    assert _boxes(card)[NT_TITLE]["value"] == "BRD discussion for L&T phase 2"


@pytestmark_db
def test_nothing_is_offered_while_the_feature_or_live_writes_are_off(chat):
    for kw, words in (({"create_tasks_enabled": False}, "switched off"), ({"allow_external_writes": False}, "switched off"),
                      ({"dry_run": True}, "switched off")):
        reply = chat.send(_message("NEWTASK"), **kw)
        assert "cardsV2" not in reply and words in reply["text"], kw
    assert chat.op.created == []


@pytestmark_db
def test_a_person_in_no_project_is_told_to_ask_their_project_manager(chat):
    chat.op.member_of = set()
    assert "not a member of any OpenProject sub-project" in chat.send(_message("NEWTASK"))["text"]


@pytestmark_db
def test_the_card_still_asks_again_later_when_openproject_cannot_list_projects(chat):
    async def boom(user_id):
        raise OpenProjectHttpError(500, None, "down")
    chat.op.list_user_project_ids = boom  # type: ignore[method-assign]
    assert "Try again in a moment" in chat.send(_message("NEWTASK"))["text"]


@pytestmark_db
def test_the_dsr_card_offers_the_button_only_when_adding_is_on(chat):
    chat.op.tasks[3400] = ("Existing", ME)
    on = chat.send(_message("DSR"))
    off = chat.send(_message("DSR"), create_tasks_enabled=False)
    labels = lambda card: [b["text"] for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]
    assert "+ Add task" in labels(on) and "+ Add task" not in labels(off)


@pytestmark_db
def test_a_person_with_no_tasks_still_gets_the_button_on_the_dsr_summary(chat):
    card = chat.send(_message("DSR"))
    labels = [b["text"] for w in _widgets(card) if "buttonList" in w for b in w["buttonList"]["buttons"]]
    assert labels == ["+ Add task"]


@pytestmark_db
def test_the_button_opens_the_card_in_place_and_cancel_goes_back_to_the_dsr(chat):
    opened = chat.send(_open_from_dsr())
    assert opened["actionResponse"] == {"type": "UPDATE_MESSAGE"} and NT_PROJECT in _boxes(opened)
    back = chat.send(_create(do="cancel", from_dsr="1"))
    assert back["actionResponse"] == {"type": "UPDATE_MESSAGE"} and NT_PROJECT not in _boxes(back)


@pytestmark_db
def test_cancel_from_the_command_just_closes_the_card(chat):
    reply = chat.send(_create(do="cancel"))
    assert "No task was added" in reply["text"] and chat.op.created == []


@pytestmark_db
def test_create_adds_the_task_for_the_employee_starting_and_due_today(chat):
    reply = chat.send(_create(description="Reviewed the BRD"))
    [made] = chat.op.created
    assert (made["project"], made["subject"], made["type"], made["assignee"], made["start"], made["due"]) == (
        PRISM, "BRD discussion for L&T phase 2", 1, ME, TODAY, TODAY)
    assert made["description"] == "Reviewed the BRD\n\nAdded from Chat by Lavanya."
    assert chat.op.checks == 1  # validated before it was created
    assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"}
    assert "✓ Added #3500" in _text(reply) and "Task 1 of 1" in _text(reply)  # its own DSR card opens
    [record] = chat.records()
    assert (record.work_package_id, record.project_id, record.task_type, record.subject) == (
        3500, PRISM, "Task", "BRD discussion for L&T phase 2")


@pytestmark_db
def test_the_due_date_picked_on_the_card_is_the_one_created(chat):
    later = TODAY + timedelta(days=9)
    reply = chat.send(_create(due=later))
    [made] = chat.op.created
    assert (made["start"], made["due"]) == (TODAY, later)
    assert f"is due {later.strftime('%d %b')}" in _text(reply)


@pytestmark_db
def test_a_task_cannot_be_added_without_a_due_date(chat):
    reply = _text(chat.send(_create(due=None)))
    assert "Choose a due date" in reply and chat.op.created == []


@pytestmark_db
def test_a_due_date_before_today_is_refused(chat):
    reply = _text(chat.send(_create(due=TODAY - timedelta(days=1))))
    assert "cannot be before today" in reply and chat.op.created == []


def test_the_card_has_a_required_due_date_picker_that_starts_on_today():
    widgets = _widgets(_card())
    [picker] = [w["dateTimePicker"] for w in widgets if "dateTimePicker" in w]
    assert picker["name"] == NT_DUE and "required" in picker["label"]
    assert picker["valueMsEpoch"] == str(int(datetime(TODAY.year, TODAY.month, TODAY.day,
                                                      tzinfo=UTC).timestamp() * 1000))


@pytestmark_db
def test_the_new_task_is_on_the_task_list_straight_away(chat):
    chat.send(_create())
    assert "#3500" in chat.send(_message("TASKS"))["text"]


@pytestmark_db
def test_the_type_dropdown_picks_bug_or_user_story(chat):
    chat.send(_create(type="Bug", title="Login fails"))
    chat.send(_create(type="User story", title="Export to Excel"))
    assert [m["type"] for m in chat.op.created] == [7, 6]


@pytestmark_db
def test_hours_and_work_done_log_time_on_the_new_task_in_the_same_step(chat):
    reply = chat.send(_create(hours="2.5", work="Reviewed the BRD with the client"))
    assert "✓ Saved 2.5 h on #3500." in _text(reply)
    entry = chat.session.scalars(select(DsrEntry).where(DsrEntry.work_package_id == 3500)).one()
    assert str(entry.hours_spent) == "2.50" and entry.work_done == "Reviewed the BRD with the client"


@pytestmark_db
def test_hours_without_work_done_or_the_reverse_are_refused_and_nothing_is_created(chat):
    for kw, words in (({"hours": "2"}, "Work done"), ({"work": "did things"}, "Enter the hours"),
                      ({"hours": "abc", "work": "x"}, "must be a number"), ({"hours": "25", "work": "x"}, "at most 24")):
        reply = chat.send(_create(**kw))
        assert words in _text(reply), kw
        assert _boxes(reply)[NT_TITLE]["value"] == "BRD discussion for L&T phase 2"  # the card keeps what was typed
    assert chat.op.created == [] and chat.records() == []


@pytestmark_db
def test_every_refusal_keeps_the_card_filled_in_and_creates_nothing(chat):
    cases = [({"project": ""}, "Choose a project"), ({"title": "   "}, "Type a title"),
             ({"title": "x" * 300}, "255"), ({"type": "Epic"}, "Choose a type"),
             ({"project": str(NOT_MINE)}, "not a member"), ({"project": "abc"}, "Choose a project")]
    for kw, words in cases:
        reply = chat.send(_create(**kw))
        assert words in _text(reply), kw
        assert reply["actionResponse"] == {"type": "UPDATE_MESSAGE"} and NT_PROJECT in _boxes(reply), kw
    assert chat.op.created == [] and chat.records() == []


@pytestmark_db
def test_a_project_the_person_does_not_belong_to_is_refused_even_if_the_form_names_it(chat):
    chat.op.types[NOT_MINE] = list(TYPES)
    assert "not a member of that project" in _text(chat.send(_create(project=str(NOT_MINE))))
    assert chat.op.created == []


@pytestmark_db
def test_a_project_without_the_chosen_type_is_refused(chat):
    chat.op.member_of = {SERVICE_SUB}
    assert "does not use the type Task" in _text(chat.send(_create(project=str(SERVICE_SUB))))
    assert chat.op.created == []


@pytestmark_db
def test_openproject_refusing_the_assignee_gives_a_plain_message_and_creates_nothing(chat):
    chat.op.problems = {"assignee": "The chosen user is not allowed to be 'Assignee' for this work package."}
    reply = chat.send(_create())
    assert "does not let you be assigned tasks" in _text(reply) and "project manager" in _text(reply)
    assert chat.op.created == [] and chat.records() == []


@pytestmark_db
def test_any_other_validation_problem_is_shown_and_nothing_is_created(chat):
    chat.op.problems = {"subject": "Subject can't be blank."}
    assert "Subject can't be blank." in _text(chat.send(_create()))
    assert chat.op.created == []


@pytestmark_db
def test_the_same_title_in_the_same_project_twice_in_a_day_is_refused(chat):
    chat.send(_create(title="Client call"))
    reply = chat.send(_create(title="  client   CALL "))
    assert "already added" in _text(reply) and len(chat.op.created) == 1
    chat.send(_create(title="Client call", project=str(MAQ_QA)))  # another project is a different task
    assert len(chat.op.created) == 2


@pytestmark_db
def test_there_is_no_daily_limit(chat):
    for n in range(8):
        chat.send(_create(title=f"Unplanned work {n}"))
    assert len(chat.op.created) == 8 and len(chat.records()) == 8


@pytestmark_db
def test_openproject_failing_on_create_keeps_the_card_and_records_nothing(chat):
    chat.op.fail_create = OpenProjectHttpError(500, None, "boom")
    reply = chat.send(_create())
    assert "Not added" in _text(reply) and NT_PROJECT in _boxes(reply)
    assert chat.records() == []


@pytestmark_db
def test_a_task_that_cannot_be_read_back_is_still_recorded_and_the_person_is_told(chat):
    chat.op.confirm_wrong_owner = True
    reply = chat.send(_create())
    assert "could not confirm #3500" in _text(reply) and len(chat.records()) == 1


@pytestmark_db
def test_a_card_from_another_day_is_refused(chat):
    reply = chat.send(_create(day=date(2026, 12, 14)))
    assert "different day" in reply["text"] and chat.op.created == []


@pytestmark_db
def test_the_command_is_private_only(chat):
    event = _message("NEWTASK")
    event["space"] = {"name": "spaces/ROOM", "type": "ROOM", "spaceType": "SPACE"}
    event["message"]["argumentText"] = "NEWTASK"
    assert "privately" in chat.send(event)["text"] and chat.op.created == []


@pytestmark_db
def test_a_person_not_linked_to_openproject_cannot_add_a_task(chat):
    employee = chat.session.scalars(select(Employee)).first()
    employee.openproject_user_id = None
    chat.session.flush()
    reply = chat.send(_message("NEWTASK"))
    assert "not linked" in reply["text"] or "not linked" in _text(reply)
    assert chat.op.created == []


@pytestmark_db
def test_a_double_click_on_create_makes_one_task(engine):
    """Two clicks handled at the same time, each with its own database session, as on the server."""
    email = f"newtask-double-{datetime.now(TZ).timestamp()}@example.com"
    with Session(engine) as s:
        s.add(Employee(name="Lavanya", email=email, openproject_user_id=ME, chat_user_id=CHAT_USER, is_active=True))
        s.commit()
    op = FakeOpenProject()
    real_create = op.create_work_package

    async def slow_create(*args, **kw):
        await asyncio.sleep(0.05)
        return await real_create(*args, **kw)
    op.create_work_package = slow_create

    async def click():
        with Session(engine) as s:
            reply = await handle_chat_event(_create(), session=s, op_client=op, settings=_settings(), now=NOW)
            s.commit()
            return reply

    async def both():
        return await asyncio.gather(click(), click())
    try:
        replies = asyncio.run(both())
        assert len(op.created) == 1
        assert sum("you already added" in _text(r) for r in replies) == 1
    finally:
        with Session(engine) as s:
            emp = s.scalar(select(Employee).where(Employee.email == email))
            for row in s.scalars(select(TaskCreation).where(TaskCreation.employee_id == emp.id)):
                s.delete(row)
            s.flush()
            s.delete(emp)
            s.commit()
