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

def test_project_list_is_served_from_cache_for_an_hour():
    clock = [0.0]
    catalog = ProjectCatalog(clock=lambda: clock[0])
    reads = []

    async def fetch():
        reads.append(1)
        return list(PROJECTS)

    asyncio.run(catalog.projects(fetch))
    asyncio.run(catalog.projects(fetch))
    assert len(reads) == 1
    clock[0] = 3601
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


def test_link_with_no_name_gets_the_usage_message():
    assert parse_command("LINK").error == "Use: LINK [name or ID]"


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
def test_link_by_project_id_works(session):
    assert _run(session, _event("LINK 45"), FakeOpenProject()) == "Linked this space to Duroflex."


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
