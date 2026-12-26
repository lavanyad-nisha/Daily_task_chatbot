"""Automatic client setup: LINK by project name, ROUTE sub-projects to spaces, one-hour project cache.

Offline except the database tests, which use rolled-back transactions on the test database.
OpenProject is a fake with a fixed project list.
"""

import argparse
import asyncio
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine
from daily_task_bot.db.models import Client, ProjectSpaceRoute, SpaceLink
from daily_task_bot.domain.chat_commands import parse_command
from daily_task_bot.services import chat_events
from daily_task_bot.services.project_catalog import (
    ProjectCatalog,
    ancestor_ids,
    descendants,
    find_by_name,
    normalise,
)
from daily_task_bot.services.routing_targets import resolve_project_spaces

ROOT = Path(__file__).resolve().parent.parent
ADMIN = "users/900001"
MEMBER = "users/900002"
SPACE = "spaces/CLT1"
OTHER = "spaces/CLT2"

PROJECTS = [
    ProjectRecord(16, "GPL", None),
    ProjectRecord(50, "GPL Sub - Phase 1", 16),
    ProjectRecord(18, "L&T Valves", None),
    ProjectRecord(27, "TVS", None),
    ProjectRecord(45, "Duroflex", None),
    ProjectRecord(46, "Duroflex - QA", 45),
    ProjectRecord(47, "Duroflex - Dev", 45),
    ProjectRecord(60, "Shared Name", None),
    ProjectRecord(61, "Shared Name", None),
]


class FakeOpenProject:
    def __init__(self, projects=PROJECTS):
        self.projects = list(projects)
        self.reads = 0

    async def list_projects(self):
        self.reads += 1
        return list(self.projects)


def _settings():
    return Settings(_env_file=None, bot_admin_chat_user_ids=[ADMIN])


def _event(text, *, user=ADMIN, space=SPACE, space_type="ROOM"):
    return {"type": "MESSAGE", "user": {"name": user},
            "space": {"name": space, "type": space_type}, "message": {"text": text}}


def _run(session, event, op):
    return asyncio.run(chat_events.handle_chat_event(event, session=session, op_client=op,
                                                     settings=_settings(), now=None))["text"]


@pytest.fixture(autouse=True)
def fresh_catalog(monkeypatch):
    """Each test starts with an empty project cache."""
    monkeypatch.setattr(chat_events, "CATALOG", ProjectCatalog())


# ---- name matching and the project tree (pure) -----------------------------------------------

def test_name_matching_ignores_capitals_and_extra_spaces():
    assert normalise("  Duroflex   -  QA ") == normalise("duroflex - qa")


def test_name_matching_needs_the_whole_name():
    assert [p.id for p in find_by_name(PROJECTS, "duroflex - qa")] == [46]
    assert find_by_name(PROJECTS, "Duro") == []


def test_sub_projects_include_every_level_but_not_the_parent():
    assert [p.id for p in descendants(PROJECTS, 45)] == [46, 47]
    assert [p.id for p in descendants(PROJECTS, 16)] == [50]


def test_ancestors_are_listed_nearest_first():
    assert ancestor_ids(PROJECTS, 46) == [45]
    assert ancestor_ids(PROJECTS, 45) == []


# ---- the one-hour cache (pure, with a fake clock) ------------------------------------------

def test_project_list_is_served_from_cache_for_ten_seconds():
    clock = [0.0]
    catalog = ProjectCatalog(clock=lambda: clock[0])
    reads = []

    async def fetch():
        reads.append(1)
        return list(PROJECTS)

    asyncio.run(catalog.projects(fetch))
    asyncio.run(catalog.projects(fetch))
    assert len(reads) == 1
    clock[0] = 11
    asyncio.run(catalog.projects(fetch))
    assert len(reads) == 2
    asyncio.run(catalog.projects(fetch, refresh=True))
    assert len(reads) == 3


def test_a_missing_name_triggers_one_fresh_read_before_giving_up():
    clock = [0.0]
    catalog = ProjectCatalog(clock=lambda: clock[0])
    state = {"projects": list(PROJECTS), "reads": 0}

    async def fetch():
        state["reads"] += 1
        return list(state["projects"])

    asyncio.run(catalog.projects(fetch))  # cache filled without the new project
    state["projects"].append(ProjectRecord(70, "Brand New Client", None))
    found = asyncio.run(catalog.find(fetch, "Brand New Client"))
    assert [p.id for p in found] == [70]
    assert state["reads"] == 2


# ---- commands (pure) -----------------------------------------------------------------------

def test_link_takes_the_whole_name_including_spaces():
    cmd = parse_command("LINK L&T Valves")
    assert cmd.name == "LINK" and cmd.args == {"query": "L&T Valves", "refresh": False}


def test_link_refresh_word_asks_for_a_fresh_project_list():
    cmd = parse_command("LINK Duroflex refresh")
    assert cmd.args == {"query": "Duroflex", "refresh": True}


def test_link_and_route_with_no_name_ask_for_the_list():
    assert parse_command("LINK").name == "LIST_PROJECTS"
    assert parse_command("ROUTE").args == {"for": "ROUTE", "page": 1, "refresh": False}
    assert parse_command("LINK page 2").args["page"] == 2
    assert parse_command("LINK refresh").args["refresh"] is True


def test_a_number_after_link_or_route_picks_from_the_list():
    cmd = parse_command("LINK 3")
    assert cmd.name == "PICK_PROJECT" and cmd.args["number"] == 3 and cmd.args["for"] == "LINK"
    assert parse_command("ROUTE 12").args["number"] == 12


def test_unroute_with_no_name_still_gets_the_usage_message():
    assert parse_command("UNROUTE").error == "Use: UNROUTE [name or ID]"


def test_route_and_unroute_take_the_sub_project_name():
    assert parse_command("ROUTE Duroflex - QA").args["query"] == "Duroflex - QA"
    assert parse_command("UNROUTE Duroflex - QA").name == "UNROUTE"


# ---- database behaviour (rolled back) -------------------------------------------------------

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
    yield s
    s.close()
    transaction.rollback()
    connection.close()


@pytestmark_db
def test_link_creates_the_client_from_the_openproject_project(session):
    op = FakeOpenProject()
    assert _run(session, _event("LINK GPL"), op) == "Linked this space to GPL."
    client = session.scalar(select(Client).where(Client.name == "GPL"))
    assert client.openproject_project_id == 16 and client.created_by == ADMIN
    assert session.scalar(select(SpaceLink).where(SpaceLink.space_id == SPACE)).client_name == "GPL"


@pytestmark_db
def test_link_by_list_number_links_that_project(session):
    # Top-level projects by name: 1 Duroflex, 2 GPL, 3 L&T Valves, 4-5 Shared Name, 6 TVS.
    assert _run(session, _event("LINK 1"), FakeOpenProject()) == "Linked this space to Duroflex."


@pytestmark_db
def test_link_with_an_unknown_name_creates_nothing(session):
    reply = _run(session, _event("LINK Acme"), FakeOpenProject())
    assert reply.startswith("No project named 'Acme' in OpenProject")
    assert session.scalars(select(Client)).all() == []


@pytestmark_db
def test_link_with_several_matches_lists_the_ids_and_creates_nothing(session):
    reply = _run(session, _event("LINK Shared Name"), FakeOpenProject())
    assert "Several projects match" in reply and "60: Shared Name" in reply and "61: Shared Name" in reply
    assert session.scalars(select(Client)).all() == []


@pytestmark_db
def test_a_client_can_have_two_spaces(session):
    op = FakeOpenProject()
    assert _run(session, _event("LINK Duroflex", space=SPACE), op) == "Linked this space to Duroflex."
    assert _run(session, _event("LINK Duroflex", space=OTHER), op) == "Linked this space to Duroflex."
    assert len(session.scalars(select(Client)).all()) == 1
    assert len(session.scalars(select(SpaceLink)).all()) == 2


@pytestmark_db
def test_a_space_cannot_switch_to_another_client_without_unlinking(session):
    op = FakeOpenProject()
    _run(session, _event("LINK GPL"), op)
    assert "Type UNLINK first" in _run(session, _event("LINK TVS"), op)


@pytestmark_db
def test_only_admins_can_link_route_and_unroute(session):
    op = FakeOpenProject()
    assert "Only bot admins" in _run(session, _event("LINK GPL", user=MEMBER), op)
    _run(session, _event("LINK Duroflex"), op)
    assert "Only bot admins" in _run(session, _event("ROUTE Duroflex - QA", user=MEMBER), op)


@pytestmark_db
def test_link_is_refused_in_a_private_chat(session):
    reply = _run(session, _event("LINK GPL", space="spaces/DM1", space_type="DIRECT_MESSAGE"), FakeOpenProject())
    assert "inside the client's Chat space" in reply


@pytestmark_db
def test_route_sends_a_sub_project_to_the_space(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex"), op)
    assert _run(session, _event("ROUTE Duroflex - QA"), op) == "Routed Duroflex - QA to this space."
    route = session.scalar(select(ProjectSpaceRoute))
    assert route.openproject_project_id == 46 and route.space_id == SPACE


@pytestmark_db
def test_route_needs_a_linked_space(session):
    assert "Link this space to a client first" in _run(session, _event("ROUTE Duroflex - QA"), FakeOpenProject())


@pytestmark_db
def test_route_only_finds_sub_projects_under_the_linked_client(session):
    op = FakeOpenProject()
    _run(session, _event("LINK GPL"), op)
    assert _run(session, _event("ROUTE Duroflex - QA"), op).startswith("No sub-project named 'Duroflex - QA'")


@pytestmark_db
def test_a_sub_project_cannot_go_to_two_spaces(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex", space=SPACE), op)
    _run(session, _event("LINK Duroflex", space=OTHER), op)
    _run(session, _event("ROUTE Duroflex - QA", space=SPACE), op)
    reply = _run(session, _event("ROUTE Duroflex - QA", space=OTHER), op)
    assert "already routed to another space" in reply
    assert _run(session, _event("ROUTE Duroflex - QA", space=SPACE), op) == "Duroflex - QA is already routed to this space."


@pytestmark_db
def test_unroute_removes_the_route(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex"), op)
    _run(session, _event("ROUTE Duroflex - QA"), op)
    assert _run(session, _event("UNROUTE Duroflex - QA"), op) == "Unrouted Duroflex - QA from this space."
    assert session.scalars(select(ProjectSpaceRoute)).all() == []


@pytestmark_db
def test_unlink_also_removes_that_spaces_routes(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex"), op)
    _run(session, _event("ROUTE Duroflex - QA"), op)
    _run(session, _event("ROUTE Duroflex - Dev"), op)
    reply = _run(session, _event("UNLINK"), op)
    assert "2 sub-project route(s) removed" in reply
    assert session.scalars(select(ProjectSpaceRoute)).all() == []


@pytestmark_db
def test_linked_shows_the_routed_sub_projects(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex"), op)
    _run(session, _event("ROUTE Duroflex - QA"), op)
    assert "Routed sub-projects: Duroflex - QA." in _run(session, _event("LINKED"), op)


@pytestmark_db
def test_route_in_a_private_chat_is_refused(session):
    reply = _run(session, _event("ROUTE Duroflex - QA", space="spaces/DM1", space_type="DIRECT_MESSAGE"),
                 FakeOpenProject())
    assert "inside the client's Chat space" in reply


# ---- routing decisions (database) -----------------------------------------------------------

def _link(session, client_name, project_id, space_id):
    if session.scalar(select(Client).where(Client.name == client_name)) is None:
        session.add(Client(name=client_name, openproject_project_id=project_id, created_by=ADMIN))
    session.add(SpaceLink(space_id=space_id, client_name=client_name, openproject_project_id=project_id,
                          linked_by=ADMIN))
    session.flush()


@pytestmark_db
def test_a_sub_project_route_wins(session):
    _link(session, "Duroflex", 45, SPACE)
    _link(session, "Duroflex", 45, OTHER)
    session.add(ProjectSpaceRoute(openproject_project_id=46, space_id=OTHER, project_name="Duroflex - QA",
                                  routed_by=ADMIN))
    session.flush()
    mapping, labels = resolve_project_spaces(session, PROJECTS, [46])
    assert mapping == {46: OTHER}
    assert labels[SPACE] == "Duroflex"


@pytestmark_db
def test_a_single_space_client_sends_all_its_sub_projects_there(session):
    _link(session, "Duroflex", 45, SPACE)
    mapping, _ = resolve_project_spaces(session, PROJECTS, [46, 47])
    assert mapping == {46: SPACE, 47: SPACE}


@pytestmark_db
def test_a_multi_space_client_without_routes_is_not_guessed(session):
    _link(session, "Duroflex", 45, SPACE)
    _link(session, "Duroflex", 45, OTHER)
    mapping, _ = resolve_project_spaces(session, PROJECTS, [46])
    assert mapping == {}


@pytestmark_db
def test_a_route_also_covers_the_projects_under_it(session):
    projects = [*PROJECTS, ProjectRecord(48, "Duroflex - QA - Mobile", 46)]
    _link(session, "Duroflex", 45, SPACE)
    _link(session, "Duroflex", 45, OTHER)
    session.add(ProjectSpaceRoute(openproject_project_id=46, space_id=OTHER, project_name="Duroflex - QA",
                                  routed_by=ADMIN))
    session.flush()
    mapping, _ = resolve_project_spaces(session, projects, [48, 47])
    assert mapping == {48: OTHER}  # 47 (Dev) has no route and the client has two spaces


@pytestmark_db
def test_an_old_link_without_a_client_row_still_counts_as_linked(session):
    session.add(SpaceLink(space_id=SPACE, client_name="GPL", openproject_project_id=None, linked_by=ADMIN))
    session.flush()
    from daily_task_bot.services.space_links import describe_link, link_space
    assert describe_link(session, space_id=SPACE) == "This space is linked to GPL."
    reply = link_space(session, space_id=SPACE, query="TVS", linked_by=ADMIN, matches=[PROJECTS[3]])
    assert reply == "This space is linked to GPL. Type UNLINK first, then LINK TVS."


def test_a_routed_space_without_a_label_uses_its_id():
    from datetime import date
    from decimal import Decimal

    from daily_task_bot.services.dsr_preview import PreviewLine, build_preview_text
    text = build_preview_text(dsr_date=date(2026, 11, 30),
                              lines=[PreviewLine(1, 46, Decimal(2), "checked the QA build")],
                              roles_by_project={}, routes=[], project_spaces={46: OTHER})
    assert f"{OTHER}:" in text
    assert "Needs attention" not in text


@pytestmark_db
def test_route_finds_a_sub_project_made_after_the_list_was_cached(session):
    op = FakeOpenProject()
    _run(session, _event("LINK Duroflex"), op)
    op.projects.append(ProjectRecord(70, "Duroflex - UAT", 45))  # created in OpenProject a minute ago
    assert _run(session, _event("ROUTE Duroflex - UAT"), op) == "Routed Duroflex - UAT to this space."


@pytestmark_db
def test_the_route_list_shows_a_sub_project_made_after_the_list_was_cached(session):
    op = FakeOpenProject()
    asyncio.run(chat_events.handle_chat_event(_event("LINK Duroflex"), session=session, op_client=op,
                                              settings=_settings(), now=None))
    first = asyncio.run(chat_events.handle_chat_event(_event("ROUTE"), session=session, op_client=op,
                                                      settings=_settings(), now=None))["text"]
    assert "Duroflex - UAT" not in first
    op.projects.append(ProjectRecord(70, "Duroflex - UAT", 45))  # created in OpenProject a minute ago
    again = asyncio.run(chat_events.handle_chat_event(_event("ROUTE"), session=session, op_client=op,
                                                      settings=_settings(), now=None))["text"]
    assert "Duroflex - UAT" in again


# ---- numbered lists for LINK and ROUTE ----------------------------------------------------------

def _full(session, text, *, settings=None, **kwargs):
    return asyncio.run(chat_events.handle_chat_event(_event(text, **kwargs), session=session,
                                                     op_client=FakeOpenProject(), settings=settings or _settings(),
                                                     now=None))


@pytestmark_db
def test_link_with_no_name_lists_the_top_level_projects_by_name(session):
    reply = _full(session, "LINK")
    lines = reply["text"].splitlines()
    assert "1. Duroflex" in lines and "2. GPL" in lines and "6. TVS" in lines
    assert not any("Sub - Phase" in line or "Duroflex - QA" in line for line in lines)  # sub-projects are not clients


@pytestmark_db
def test_the_link_list_is_private_to_the_admin(session):
    reply = _full(session, "LINK")
    assert reply["privateMessageViewer"] == {"name": ADMIN}


@pytestmark_db
def test_the_list_can_be_sent_to_the_whole_space_when_private_replies_are_off(session):
    reply = _full(session, "LINK", settings=Settings(_env_file=None, bot_admin_chat_user_ids=[ADMIN],
                                                     private_project_lists=False))
    assert "privateMessageViewer" not in reply and reply["text"].startswith("Which project")


@pytestmark_db
def test_the_private_viewer_survives_the_add_on_wrapper(session):
    from daily_task_bot.api.addon import to_addon_response
    body = _full(session, "LINK")
    wrapped = to_addon_response(body, "https://bot.example/chat", "MESSAGE")
    message = wrapped["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]
    assert message["privateMessageViewer"] == {"name": ADMIN}


@pytestmark_db
def test_a_member_cannot_see_the_list(session):
    reply = _full(session, "LINK", user=MEMBER)
    assert "Only bot admins" in reply["text"] and "privateMessageViewer" not in reply


@pytestmark_db
def test_route_list_shows_only_sub_projects_of_this_spaces_client_and_marks_routes(session):
    _full(session, "LINK 1")  # Duroflex
    _full(session, "LINK Duroflex", space=OTHER)
    _full(session, "ROUTE Duroflex - QA", space=OTHER)
    reply = _full(session, "ROUTE")["text"]
    assert "1. Duroflex - Dev" in reply
    assert "2. Duroflex - QA (routed to another space)" in reply
    assert "GPL" not in reply


@pytestmark_db
def test_route_by_list_number_routes_that_sub_project(session):
    _full(session, "LINK 1")
    assert _full(session, "ROUTE 1")["text"] == "Routed Duroflex - Dev to this space."
    assert "already routed to this space" in _full(session, "ROUTE")["text"]


@pytestmark_db
def test_route_list_needs_a_linked_client(session):
    assert "Link this space to a client first" in _full(session, "ROUTE")["text"]
    assert "Link this space to a client first" in _full(session, "ROUTE 1")["text"]


@pytestmark_db
def test_a_number_outside_the_list_is_refused_and_changes_nothing(session):
    reply = _full(session, "LINK 99")["text"]
    assert "There is no number 99" in reply and "1 to 6" in reply
    assert session.scalar(select(SpaceLink).where(SpaceLink.space_id == SPACE)) is None
    assert "There is no number 0" in _full(session, "LINK 0")["text"]


@pytestmark_db
def test_list_and_pick_use_the_same_numbering(session):
    listed = _full(session, "LINK")["text"].splitlines()
    for line in listed:
        number, _, name = line.partition(". ")
        if number.isdigit() and name == "TVS":
            assert _full(session, f"LINK {number}")["text"] == "Linked this space to TVS."


MANY = [ProjectRecord(1000 + i, f"Client number {i:03d} " + "x" * 40, None) for i in range(120)]


def _many(session, event):
    return asyncio.run(chat_events.handle_chat_event(event, session=session, op_client=FakeOpenProject(MANY),
                                                     settings=_settings(), now=None))


def _card_parts(body):
    card = body["cardsV2"][0]["card"]
    widgets = card["sections"][0]["widgets"]
    text = widgets[0]["textParagraph"]["text"]
    buttons = [b for w in widgets[1:] for b in w["buttonList"]["buttons"]]
    return card["header"], text, buttons


def _click(page, *, word="LINK", user=ADMIN):
    return {"type": "CARD_CLICKED", "user": {"name": user}, "space": {"name": SPACE, "type": "ROOM"},
            "common": {"invokedFunction": "project_list_page", "parameters": {"for": word, "page": str(page)}}}


@pytestmark_db
def test_a_long_list_is_a_card_with_a_next_button_and_numbers_continue(session):
    first = _many(session, _event("LINK"))
    header, text, buttons = _card_parts(first)
    assert header["subtitle"].startswith("Page 1 of ")
    assert [b["text"] for b in buttons] == ["Next"]  # no Previous on the first page
    assert "1. Client number 000" in text and len(text) < 4000
    assert first["privateMessageViewer"] == {"name": ADMIN}

    second = _many(session, _click(2))
    header, text, buttons = _card_parts(second)
    assert second["actionResponse"] == {"type": "UPDATE_MESSAGE"}
    assert header["subtitle"].startswith("Page 2 of ")
    assert "Previous" in [b["text"] for b in buttons]
    first_number = int(text.split("<br>")[0].split(".")[0])
    assert first_number > 1  # page 2 carries on from page 1
    assert "privateMessageViewer" not in second  # an update keeps the message's own visibility
    assert _many(session, _event(f"LINK {first_number}"))["text"].startswith("Linked this space to Client number")


@pytestmark_db
def test_the_last_page_has_only_a_previous_button(session):
    header, _, _ = _card_parts(_many(session, _event("LINK")))
    last = int(header["subtitle"].split(" of ")[1])
    _, _, buttons = _card_parts(_many(session, _click(last)))
    assert [b["text"] for b in buttons] == ["Previous"]


@pytestmark_db
def test_typing_a_page_number_still_works_and_a_page_past_the_end_is_refused(session):
    assert "cardsV2" in _many(session, _event("LINK page 2"))
    assert "There is no page 99" in _many(session, _event("LINK page 99"))["text"]


@pytestmark_db
def test_only_an_admin_can_use_the_page_buttons(session):
    reply = _many(session, _click(2, user=MEMBER))
    assert "Only bot admins" in reply["text"] and "cardsV2" not in reply


@pytestmark_db
def test_route_buttons_page_the_route_list(session):
    subs = [ProjectRecord(5000 + i, f"Sub project {i:03d} " + "y" * 40, 1000) for i in range(120)]
    op = FakeOpenProject(MANY + subs)  # one fake for every call: the project list is cached
    asyncio.run(chat_events.handle_chat_event(_event("LINK Client number 000 " + "x" * 40), session=session,
                                              op_client=op, settings=_settings(), now=None))
    out = asyncio.run(chat_events.handle_chat_event(_click(2, word="ROUTE"), session=session, op_client=op,
                                                    settings=_settings(), now=None))
    header, text, _ = _card_parts(out)
    assert header["title"].startswith("Sub-projects of Client number 000") and "Sub project" in text


def test_the_page_button_survives_the_add_on_wrapper():
    from daily_task_bot.api.addon import ACTION_PARAM, to_addon_response
    from daily_task_bot.domain.chat_cards import build_project_list_card
    body = build_project_list_card(command="LINK", heading="Which?", lines=["1. A", "2. B"], page=1, pages=2)
    wrapped = to_addon_response(body, "https://bot.example/chat", "MESSAGE")
    card = wrapped["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]["cardsV2"][0]["card"]
    action = card["sections"][0]["widgets"][1]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert action["function"] == "https://bot.example/chat"
    assert {"key": ACTION_PARAM, "value": "project_list_page"} in action["parameters"]


def test_list_names_are_escaped_in_the_card():
    from daily_task_bot.domain.chat_cards import build_project_list_card
    body = build_project_list_card(command="LINK", heading="x", lines=["1. <b>Evil</b> & Co"], page=1, pages=1)
    text = body["cardsV2"][0]["card"]["sections"][0]["widgets"][0]["textParagraph"]["text"]
    assert "<b>" not in text and "&lt;b&gt;Evil&lt;/b&gt; &amp; Co" in text


@pytestmark_db
def test_the_list_is_not_available_in_a_private_chat(session):
    reply = _full(session, "LINK", space="spaces/DM1", space_type="DIRECT_MESSAGE")
    assert "work inside the client's Chat space" in reply["text"]
