"""Find OpenProject projects by exact name, and their sub-projects. Pure functions plus a short cache.

Name matching ignores capital letters and extra spaces, but the words and punctuation must match.
The list of projects is cached for ten seconds (long enough to serve one command, short enough that a project made a moment ago shows), so most commands do not call OpenProject at all.
A command can ask for a fresh list with `refresh`, and a name that is not found in the cached list
triggers one fresh read before it is reported as missing.
"""

import time
from collections.abc import Awaitable, Callable, Iterable

from daily_task_bot.clients.openproject import ProjectRecord

CACHE_SECONDS = 10


def normalise(name: str) -> str:
    """Lower-case and single-spaced, so 'Duroflex  -  QA' and 'duroflex - qa' compare equal."""
    return " ".join(name.split()).casefold()


def find_by_name(projects: Iterable[ProjectRecord], name: str) -> list[ProjectRecord]:
    wanted = normalise(name)
    return [p for p in projects if normalise(p.name) == wanted]


def find_by_id(projects: Iterable[ProjectRecord], project_id: int) -> ProjectRecord | None:
    return next((p for p in projects if p.id == project_id), None)


def descendants(projects: Iterable[ProjectRecord], parent_id: int) -> list[ProjectRecord]:
    """Every project under parent_id, at any depth. The parent itself is not included."""
    projects = list(projects)
    children: dict[int, list[ProjectRecord]] = {}
    for project in projects:
        if project.parent_id is not None:
            children.setdefault(project.parent_id, []).append(project)
    found: list[ProjectRecord] = []
    stack = list(children.get(parent_id, []))
    seen: set[int] = set()
    while stack:
        project = stack.pop()
        if project.id in seen:
            continue
        seen.add(project.id)
        found.append(project)
        stack.extend(children.get(project.id, []))
    return sorted(found, key=lambda p: p.id)


def ancestor_ids(projects: Iterable[ProjectRecord], project_id: int) -> list[int]:
    """The parent, grandparent and so on, nearest first. Stops at a missing or unknown parent."""
    by_id = {p.id: p for p in projects}
    chain: list[int] = []
    current = by_id.get(project_id)
    while current is not None and current.parent_id is not None and current.parent_id not in chain:
        chain.append(current.parent_id)
        current = by_id.get(current.parent_id)
    return chain


def client_and_sub(projects: Iterable[ProjectRecord], project_id: int | None,
                   project_name: str | None) -> tuple[str, str | None]:
    """(client, sub-project) for a task's project. The client is the top-level project above it.

    The sub-project is the task's own project name, or None when the task sits directly in the client.
    A project the list does not know is its own client, under its name from the task.
    """
    by_id = {p.id: p for p in projects}
    project = by_id.get(project_id) if project_id is not None else None
    if project is None:
        return (project_name or "Other", None)
    root = project
    seen = {root.id}
    while root.parent_id is not None and root.parent_id in by_id and root.parent_id not in seen:
        root = by_id[root.parent_id]
        seen.add(root.id)
    return (root.name, None if root.id == project.id else project.name)


class ProjectCatalog:
    """Holds the project list for CACHE_SECONDS. `fetch` is an async function that returns the list."""

    def __init__(self, *, ttl_seconds: float = CACHE_SECONDS, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl_seconds
        self._clock = clock
        self._projects: list[ProjectRecord] | None = None
        self._loaded_at = 0.0

    def _fresh(self) -> bool:
        return self._projects is not None and (self._clock() - self._loaded_at) < self._ttl

    async def projects(self, fetch: Callable[[], Awaitable[list[ProjectRecord]]], *,
                       refresh: bool = False) -> list[ProjectRecord]:
        if refresh or not self._fresh():
            self._projects = await fetch()
            self._loaded_at = self._clock()
        return self._projects or []

    async def find(self, fetch: Callable[[], Awaitable[list[ProjectRecord]]], name: str, *,
                   refresh: bool = False) -> list[ProjectRecord]:
        """Exact-name matches. A miss in a cached list reads OpenProject once more before giving up."""
        projects = await self.projects(fetch, refresh=refresh)
        matches = find_by_name(projects, name)
        if not matches and not refresh and self._fresh():
            projects = await self.projects(fetch, refresh=True)
            matches = find_by_name(projects, name)
        return matches


# One catalog per process, shared by the chat handler and the routing job.
CATALOG = ProjectCatalog()
