"""DSR preview and routing of saved entries to Chat spaces. Pure; sends nothing.

Routing rules live in domain/routing.py. Entries that cannot be routed are listed under
"Needs attention" and are held for review. They do not stop the routed entries.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from daily_task_bot.domain.routing import ROUTED, Route, resolve_route


@dataclass(frozen=True)
class PreviewLine:
    work_package_id: int
    project_id: int | None
    hours: Decimal
    work_done: str
    note: str | None = None  # why the project is unknown, e.g. "work package not visible"
    external: bool = False  # a status change made in OpenProject, not a DSR entry; work_done holds the text
    status_note: str | None = None  # a DSR entry whose status was also changed in OpenProject
    task_title: str | None = None  # the task's name, shown in the project post
    project: str | None = None  # the project heading the line sits under in the project post
    status: str | None = None  # the task's status as shown in the project post


@dataclass
class RoutingResult:
    labels: dict[str, str] = field(default_factory=dict)  # space id -> display label
    grouped: dict[str, list[PreviewLine]] = field(default_factory=dict)  # space id -> lines
    flagged: list[tuple[PreviewLine, str]] = field(default_factory=list)  # line, reason


def route_lines(
    lines: Sequence[PreviewLine],
    roles_by_project: dict[int, list[str]],
    routes: Sequence[Route],
    project_spaces: Mapping[int, str] | None = None,
    labels: Mapping[str, str] | None = None,
) -> RoutingResult:
    """project_spaces (from routing_targets) is tried first. The older role-based routes are the fallback."""
    result = RoutingResult(labels={r.chat_space_id: (r.space_label or r.chat_space_id)
                                   for r in routes if r.is_active})
    result.labels.update(labels or {})
    project_spaces = project_spaces or {}
    for line in lines:
        if line.project_id is None:
            result.flagged.append((line, line.note or "work package has no project"))
            continue
        target = project_spaces.get(line.project_id)
        if target is not None:
            result.grouped.setdefault(target, []).append(line)
            result.labels.setdefault(target, target)
            continue
        roles = roles_by_project.get(line.project_id, [])
        decision = resolve_route(line.project_id, roles, routes)
        if decision.status == ROUTED and decision.chat_space_id is not None:
            result.grouped.setdefault(decision.chat_space_id, []).append(line)
        else:
            reason = decision.reason
            if decision.candidates:
                reason += f" ({', '.join(decision.candidates)})"
            result.flagged.append((line, reason))
    return result


def build_preview_text(
    *,
    dsr_date: date,
    lines: Sequence[PreviewLine],
    roles_by_project: dict[int, list[str]],
    routes: Sequence[Route],
    project_spaces: Mapping[int, str] | None = None,
    labels: Mapping[str, str] | None = None,
) -> str:
    if not lines:
        return f"No entries saved for {dsr_date.isoformat()} yet."

    result = route_lines(lines, roles_by_project, routes, project_spaces=project_spaces, labels=labels)
    out = [f"Preview for {dsr_date.isoformat()}:"]
    for space in sorted(result.grouped, key=lambda s: result.labels[s]):
        out.append(f"\n{result.labels[space]}:")
        for line in result.grouped[space]:
            out.append(f"  - #{line.work_package_id}: {line.hours} h, {line.work_done}")
    if result.flagged:
        out.append("\nNeeds attention (held for review, not routed):")
        for line, reason in result.flagged:
            out.append(f"  - #{line.work_package_id}: {reason}")
    return "\n".join(out)
