"""Post an employee's routed DSR entries to their project Chat spaces.

Dry run is the default. A message is sent only when external writes are allowed AND dry_run is off.
Each space gets one message per employee per day, listing only the entries routed to that space.
Entries without a route are not posted; they are returned for review.

The message is plain text, like a hand-written status update: "DSR 16-12-2026" and the employee's name, then each
project in bold with one bullet per sentence of what was done. No hours, no task numbers, no status lines.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from daily_task_bot.domain.routing import Route
from daily_task_bot.services.dsr_preview import PreviewLine, RoutingResult, route_lines


@dataclass(frozen=True)
class PostPlan:
    space_id: str
    label: str
    text: str
    work_package_ids: tuple[int, ...]


@dataclass(frozen=True)
class PostingPlan:
    posts: list[PostPlan]
    flagged: list[tuple[PreviewLine, str]]


def dsr_title(day: date) -> str:
    """DSR 8-12-2026"""
    return f"DSR {day.day}-{day.month}-{day.year}"


def _title(line: PreviewLine) -> str:
    return " ".join((line.task_title or "Task").split())


def _description(line: PreviewLine, summaries: dict[int, str]) -> str | None:
    """What was done. A status change made in OpenProject has no description."""
    if line.external:
        return None
    return summaries.get(line.work_package_id, line.work_done).strip() or None


# A new sentence, but not after a list number ("1. Fixed") or a short form ("Dr. Rao", "No. 5").
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])(?<!\b\d\.)(?<!\b\d\d\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)"
                             r"(?<!\bNo\.)(?<!\bvs\.)\s+(?=[A-Z0-9])")
_LIST_MARK = re.compile(r"^\s*(?:[-*•–]|\d{1,2}[.)])\s+")  # the person's own bullet or number, replaced by ours


def _plain(text: str) -> str:
    """One line of typed text. Chat reads <...> as a link or a mention, so <users/all> would notify the space."""
    return " ".join(text.replace("<", "‹").replace(">", "›").split())


def _bullets(line: PreviewLine, summaries: dict[int, str]) -> list[str]:
    """One bullet per line or sentence of the description. A task with no description (a status change made in
    OpenProject) shows its title, so it is still mentioned."""
    description = _description(line, summaries)
    if not description:
        return [_plain(_title(line))]
    parts = [_LIST_MARK.sub("", piece) for row in description.splitlines() for piece in _SENTENCE_BREAK.split(row)]
    return [_plain(part) for part in parts if part.strip()]


def plan_routed_posts(
    *,
    employee_name: str,
    dsr_date: date,
    lines: Sequence[PreviewLine],
    roles_by_project: dict[int, list[str]],
    routes: Sequence[Route],
    summaries: dict[int, str] | None = None,
    project_spaces: Mapping[int, str] | None = None,
    labels: Mapping[str, str] | None = None,
) -> PostingPlan:
    """summaries maps work package ID to its summary. Missing entries use the employee's own text."""
    result: RoutingResult = route_lines(lines, roles_by_project, routes,
                                        project_spaces=project_spaces, labels=labels)
    summaries = summaries or {}
    posts: list[PostPlan] = []
    for space in sorted(result.grouped, key=lambda s: result.labels[s]):
        entries = result.grouped[space]
        body = [f"*{dsr_title(dsr_date)}* · {employee_name}"]
        projects: dict[str | None, list[PreviewLine]] = {}
        for line in entries:
            projects.setdefault(line.project, []).append(line)
        for heading, group in projects.items():
            body.append("")
            if heading:
                body.append(f"*{_plain(heading)}*")
            body.extend(f"- {bullet}" for line in group for bullet in _bullets(line, summaries))
        posts.append(PostPlan(
            space_id=space,
            label=result.labels[space],
            text="\n".join(body),
            work_package_ids=tuple(line.work_package_id for line in entries),
        ))
    return PostingPlan(posts=posts, flagged=result.flagged)


async def send_plans(gchat: Any, plans: Sequence[PostPlan], *, allow_writes: bool, dry_run: bool) -> list[dict]:
    """Send the plans, or report what would be sent. Never sends unless both gates are open."""
    live = allow_writes and not dry_run
    outcomes: list[dict] = []
    for plan in plans:
        base = {"space": plan.space_id, "label": plan.label, "tasks": list(plan.work_package_ids)}
        if not live:
            outcomes.append({**base, "action": "would_post"})
            continue
        try:
            response = await gchat.post_message(plan.space_id, plan.text)
            outcomes.append({**base, "action": "posted", "message": response.get("name")})
        except Exception as exc:  # isolate per space; keep only the error type name
            outcomes.append({**base, "action": "failed", "error": type(exc).__name__})
    return outcomes
