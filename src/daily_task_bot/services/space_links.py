"""Link Chat spaces to clients, and route sub-projects to spaces.

- A client is created by LINK, from the OpenProject project with the exact name. Clients live in the
  bot's database, not in the server settings.
- A space belongs to one client. A client may have several spaces.
- A sub-project under a client can be routed to one space with ROUTE. One sub-project goes to one space.
- An unlinked space gets nothing.

Admin checks and the OpenProject lookup happen in the chat handler. These functions take the matches
they are given, so they can be tested without OpenProject.
"""

from collections.abc import Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.db.models import Client, ProjectSpaceRoute, SpaceLink
from daily_task_bot.services.project_catalog import find_by_id, normalise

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
