"""Decide which Chat space receives each OpenProject project's updates. Pure decisions over database rows.

Order for each project:
1. A sub-project route set with ROUTE in a space: that space.
2. Otherwise, the nearest client above the project (its parent chain in OpenProject). If that client has
   exactly one linked space, that space.
3. Otherwise no target here. The caller falls back to the older role-based routes, and then holds the
   update for review. A client with several spaces never has its sub-projects guessed.
"""

from collections.abc import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.db.models import Client, ProjectSpaceRoute, SpaceLink
from daily_task_bot.services.project_catalog import ancestor_ids


def resolve_project_spaces(session: Session, projects: Sequence[ProjectRecord],
                           project_ids: Iterable[int | None]) -> tuple[dict[int, str], dict[str, str]]:
    """Returns (project ID -> space ID, space ID -> label). Projects with no target are left out."""
    routes = {r.openproject_project_id: r.space_id for r in session.scalars(select(ProjectSpaceRoute))}
    links = session.scalars(select(SpaceLink)).all()
    spaces_by_client: dict[str, list[str]] = {}
    for link in links:
        spaces_by_client.setdefault(link.client_name, []).append(link.space_id)
    client_by_project = {c.openproject_project_id: c.name for c in session.scalars(select(Client))}
    labels = {link.space_id: link.client_name for link in links}

    mapping: dict[int, str] = {}
    for project_id in {pid for pid in project_ids if pid is not None}:
        if project_id in routes:
            mapping[project_id] = routes[project_id]
            continue
        for ancestor in [project_id, *ancestor_ids(projects, project_id)]:
            client_name = client_by_project.get(ancestor)
            if client_name is not None:
                spaces = spaces_by_client.get(client_name, [])
                if len(spaces) == 1:
                    mapping[project_id] = spaces[0]
                break  # the nearest client decides; several spaces means no guess
    return mapping, labels
