"""Link Chat spaces to clients, and route sub-projects to spaces.

- A client is created by LINK, from the OpenProject project with the exact name. Clients live in the
  bot's database, not in the server settings.
- A space belongs to one client. A client may have several spaces.
- A sub-project under a client can be routed to one space with ROUTE. One sub-project goes to one space.
- An unlinked space gets nothing.

Admin checks and the OpenProject lookup happen in the chat handler. These functions take the matches
they are given, so they can be tested without OpenProject.
"""

from collections.abc import Mapping, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.db.models import Client, ProjectSpaceRoute, SpaceLink
from daily_task_bot.services.project_catalog import descendants, find_by_id, normalise

NOT_LINKED = "This space is not linked to a client."


def _space_link(session: Session, space_id: str) -> SpaceLink | None:
    return session.scalar(select(SpaceLink).where(SpaceLink.space_id == space_id))


def linked_client(session: Session, space_id: str) -> Client | None:
    link = _space_link(session, space_id)
    if link is None:
        return None
    return session.scalar(select(Client).where(Client.name == link.client_name))


def _choose(matches: Sequence[ProjectRecord], query: str, what: str) -> tuple[ProjectRecord | None, str | None]:
    """One match, or a reply explaining why there isn't exactly one."""
    if not matches:
        return None, f"No {what} named '{query.strip()}' in OpenProject. Check the exact name."
    if len(matches) > 1:
        listed = "; ".join(f"{p.id}: {p.name}" for p in matches)
        return None, f"Several {what}s match. Type the ID instead. {listed}"
    return matches[0], None


def link_space(session: Session, *, space_id: str, query: str, linked_by: str,
               matches: Sequence[ProjectRecord]) -> str:
    """LINK <name>. `matches` are the OpenProject projects with that exact name (or the one with that ID)."""
    project, problem = _choose(matches, query, "project")
    if problem:
        return problem
    client = session.scalar(select(Client).where(
        (Client.openproject_project_id == project.id) | (func.lower(Client.name) == normalise(project.name))))
    if client is None:
        client = Client(name=project.name, openproject_project_id=project.id, created_by=linked_by)
        session.add(client)
        session.flush()
    elif client.openproject_project_id != project.id:
        return (f"A client named {client.name} already exists for a different project. "
                f"Ask an admin to check the project names.")

    current = _space_link(session, space_id)
    if current is not None and current.client_name == client.name:
        return f"This space is already linked to {client.name}."
    if current is not None:
        return f"This space is linked to {current.client_name}. Type UNLINK first, then LINK {client.name}."
    session.add(SpaceLink(space_id=space_id, client_name=client.name,
                          openproject_project_id=client.openproject_project_id, linked_by=linked_by))
    session.flush()
    return f"Linked this space to {client.name}."


def unlink_space(session: Session, *, space_id: str) -> str:
    link = _space_link(session, space_id)
    if link is None:
        return NOT_LINKED
    name = link.client_name
    removed = session.execute(delete(ProjectSpaceRoute).where(ProjectSpaceRoute.space_id == space_id)).rowcount
    session.delete(link)
    session.flush()
    note = f" {removed} sub-project route(s) removed." if removed else ""
    return f"Unlinked this space from {name}.{note}"


def describe_link(session: Session, *, space_id: str) -> str:
    link = _space_link(session, space_id)
    if link is None:
        return NOT_LINKED
    routes = session.scalars(select(ProjectSpaceRoute).where(ProjectSpaceRoute.space_id == space_id)
                             .order_by(ProjectSpaceRoute.project_name)).all()
    text = f"This space is linked to {link.client_name}."
    if routes:
        text += " Routed sub-projects: " + "; ".join(r.project_name for r in routes) + "."
    return text


def route_sub_project(session: Session, *, space_id: str, query: str, routed_by: str,
                      sub_projects: Sequence[ProjectRecord]) -> str:
    """ROUTE <sub-project name>. `sub_projects` are the sub-projects under this space's client."""
    client = linked_client(session, space_id)
    if client is None:
        return "Link this space to a client first, with LINK <client>."
    project, problem = _choose(sub_projects, query, "sub-project")
    if problem:
        return problem
    existing = session.scalar(select(ProjectSpaceRoute).where(
        ProjectSpaceRoute.openproject_project_id == project.id))
    if existing is not None and existing.space_id == space_id:
        return f"{project.name} is already routed to this space."
    if existing is not None:
        return (f"{project.name} is already routed to another space. "
                f"Type UNROUTE {project.name} in that space first.")
    session.add(ProjectSpaceRoute(openproject_project_id=project.id, space_id=space_id,
                                  project_name=project.name, routed_by=routed_by))
    session.flush()
    return f"Routed {project.name} to this space."


def unroute_sub_project(session: Session, *, space_id: str, query: str,
                        sub_projects: Sequence[ProjectRecord]) -> str:
    """UNROUTE <sub-project name>: removes the route only if it points at this space."""
    project = find_by_id(sub_projects, int(query)) if query.strip().isdigit() else None
    if project is None:
        matches = [p for p in sub_projects if normalise(p.name) == normalise(query)]
        project, problem = _choose(matches, query, "sub-project")
        if problem:
            return problem
    route = session.scalar(select(ProjectSpaceRoute).where(
        ProjectSpaceRoute.openproject_project_id == project.id, ProjectSpaceRoute.space_id == space_id))
    if route is None:
        return f"{project.name} is not routed to this space."
    session.delete(route)
    session.flush()
    return f"Unrouted {project.name} from this space."


# ---- numbered lists for LINK and ROUTE -------------------------------------------------------
#
# LINK or ROUTE with no name shows a numbered list; "LINK 3" then picks number 3. The numbers are
# positions in a list sorted by name, so the same project list always gives the same numbers.

PAGE_CHARS = 3000  # a Chat text message holds about 4000 characters; this leaves room for the heading


def clients_to_list(projects: Sequence[ProjectRecord]) -> list[ProjectRecord]:
    """The projects a space can be linked to: the top-level ones (a client is the project at the top)."""
    return _by_name([p for p in projects if p.parent_id is None])


def sub_projects_to_list(projects: Sequence[ProjectRecord], client_id: int) -> list[ProjectRecord]:
    """Every sub-project under the client, at any depth, as ROUTE accepts them."""
    return _by_name(descendants(projects, client_id))


def _by_name(projects: Sequence[ProjectRecord]) -> list[ProjectRecord]:
    return sorted(projects, key=lambda p: (normalise(p.name), p.id))


def route_marks(session: Session, *, space_id: str, sub_projects: Sequence[ProjectRecord]) -> dict[int, str]:
    """Which listed sub-projects already have a route, so the list can say so."""
    ids = [p.id for p in sub_projects]
    if not ids:
        return {}
    routes = session.scalars(select(ProjectSpaceRoute).where(ProjectSpaceRoute.openproject_project_id.in_(ids)))
    return {r.openproject_project_id: ("already routed to this space" if r.space_id == space_id
                                       else "routed to another space") for r in routes}


def _pages(lines: Sequence[str], limit: int = PAGE_CHARS) -> list[list[str]]:
    pages: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if pages[-1] and size + len(line) + 1 > limit:
            pages.append([])
            size = 0
        pages[-1].append(line)
        size += len(line) + 1
    return pages


def list_page(items: Sequence[ProjectRecord], page: int,
              marks: Mapping[int, str] | None = None) -> tuple[list[str], int]:
    """(the numbered lines of that page, how many pages there are). Numbers run across pages, so page 2 does
    not start again at 1. A page past the end gives no lines."""
    marks = marks or {}
    lines = [f"{n}. {p.name}" + (f" ({marks[p.id]})" if p.id in marks else "")
             for n, p in enumerate(items, start=1)]
    pages = _pages(lines)
    return (pages[page - 1] if 1 <= page <= len(pages) else []), len(pages)


def project_list_reply(items: Sequence[ProjectRecord], *, command: str, page: int, heading: str,
                       marks: Mapping[int, str] | None = None) -> str:
    """One page of the numbered list as plain text."""
    if not items:
        return heading + "\n\nThere is nothing to list."
    lines, total = list_page(items, page, marks)
    if not lines:
        return f"There is no page {page}. The list has {total} page(s): type {command} page 1."
    text = f"{heading}\n\n" + "\n".join(lines)
    if total > 1:
        more = f" Type {command} page {page + 1} for the next page." if page < total else ""
        text += f"\n\nPage {page} of {total}.{more}"
    return text


def pick_from_list(items: Sequence[ProjectRecord], number: int, *, command: str) -> tuple[list[ProjectRecord], str | None]:
    """(matches, problem) for "LINK 3": the project at that position, or why there is none."""
    if not items:
        return [], f"There is nothing to pick from. Type {command} to see the list."
    if not 1 <= number <= len(items):
        return [], f"There is no number {number}. Type {command} to see the list (1 to {len(items)})."
    return [items[number - 1]], None
