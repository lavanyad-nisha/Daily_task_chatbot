"""Decide which Chat space receives each OpenProject project's updates. Pure decisions over database rows.

Walk up from the project through its parents in OpenProject (the project itself first). The nearest
match decides:
1. A route set with ROUTE in a space, on the project or on a sub-project above it: that space. So routing
   "Duroflex QA" also routes the projects under it, unless one of them has its own route.
2. A client: if that client has exactly one linked space, that space; otherwise no target.
3. Nothing found: no target here. The caller falls back to the older role-based routes, and then holds the
   update for review. A client with several spaces never has its sub-projects guessed.
"""

import logging
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.db.models import Client, ProjectSpaceRoute, SpaceLink
from daily_task_bot.services.project_catalog import CATALOG, ancestor_ids

log = logging.getLogger("daily_task_bot.routing")


async def load_projects(op_client: Any) -> list[ProjectRecord]:
    """The cached OpenProject project list, or [] when OpenProject cannot be read.

    With [], only routes set on the project itself and the older role-based routes apply.
    """
    try:
        return await CATALOG.projects(op_client.list_projects)
    except Exception as exc:  # OpenProject unavailable: fall back for this run
        log.warning("project list unavailable: %s", type(exc).__name__)
        return []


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
        for ancestor in [project_id, *ancestor_ids(projects, project_id)]:
            if ancestor in routes:
                mapping[project_id] = routes[ancestor]
                break
            client_name = client_by_project.get(ancestor)
            if client_name is not None:
                spaces = spaces_by_client.get(client_name, [])
                if len(spaces) == 1:
                    mapping[project_id] = spaces[0]
                break  # the nearest client decides; several spaces means no guess
    return mapping, labels
