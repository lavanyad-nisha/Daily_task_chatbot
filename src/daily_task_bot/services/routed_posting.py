"""Post an employee's routed DSR entries to their project Chat spaces.

Dry run is the default. A message is sent only when external writes are allowed AND dry_run is off.
Each space gets one message per employee per day, listing only the entries routed to that space.
Entries without a route are not posted; they are returned for review.

The message is a card titled "DSR 8-12-2026" (the employee's name under it), with one section per project. Each
task is its title, what was done and its status: no hours and no task numbers. The plain text version of the same
post is kept as the fallback text, which Chat shows in notifications and wherever a card cannot be shown.
"""

import html
import json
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
    card: dict[str, Any] | None = None  # the structured version of the post; None when it would be too large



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


def _line_text(line: PreviewLine, summaries: dict[int, str]) -> str:
    parts = [_title(line)]
    description = _description(line, summaries)
    if description:
        parts.append(description)
    if line.status:
        parts.append(f"Status: {line.status}")
    return "\n".join(parts)


MAX_CARD_WIDGETS = 90  # Chat allows 100 per card
MAX_CARD_BYTES = 28_000  # Chat allows 32,000
GREY = "#5F6368"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _grey(text: str) -> str:
    return f'<font color="{GREY}"><i>{_esc(text[:1].upper() + text[1:])}</i></font>'


def _task_block(line: PreviewLine, summaries: dict[int, str]) -> str:
    block = f"<b>{_esc(_title(line))}</b>"
    description = _description(line, summaries)
    if description:
        block += "<br>" + "<br>".join(_esc(part) for part in description.splitlines() if part.strip())
    if line.status:
        block += f"<br>{_grey('Status: ' + line.status)}"
    return block


def build_post_card(employee_name: str, dsr_date: date, projects: Mapping[str | None, Sequence[PreviewLine]],
                    summaries: dict[int, str]) -> dict[str, Any] | None:
    """The post as a card, or None when it would not fit one (the plain text is posted instead)."""
    sections: list[dict[str, Any]] = []
    for heading, group in projects.items():
        widgets: list[dict[str, Any]] = []
        for line in group:
            if widgets:
                widgets.append({"divider": {}})
            widgets.append({"textParagraph": {"text": _task_block(line, summaries)}})
        sections.append({"header": heading or "Other", "widgets": widgets})
    card = {"header": {"title": dsr_title(dsr_date), "subtitle": employee_name}, "sections": sections}
    widget_count = sum(len(section["widgets"]) for section in sections)
    if widget_count > MAX_CARD_WIDGETS or len(json.dumps(card).encode("utf-8")) > MAX_CARD_BYTES:
        return None
    return card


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
            if heading:  # the project is named once; the tasks under it carry no project label
                body.append(f"*{heading}*")
            body.append("\n\n".join(_line_text(line, summaries) for line in group))
        posts.append(PostPlan(
            space_id=space,
            label=result.labels[space],
            text="\n".join(body),
            work_package_ids=tuple(line.work_package_id for line in entries),
            card=build_post_card(employee_name, dsr_date, projects, summaries),
        ))
    return PostingPlan(posts=posts, flagged=result.flagged)


async def _post(gchat: Any, plan: PostPlan) -> dict[str, Any]:
    """Post the card. Chat answers 400 when it rejects a card and posts nothing, so only then is the plain
    text posted instead, which cannot make a duplicate."""
    if plan.card is None:
        return await gchat.post_message(plan.space_id, plan.text)
    body = {"cardsV2": [{"cardId": "daily-update", "card": plan.card}], "fallbackText": plan.text}
    try:
        return await gchat.post_card(plan.space_id, body)
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) != 400:
            raise
        return await gchat.post_message(plan.space_id, plan.text)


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
            response = await _post(gchat, plan)
            outcomes.append({**base, "action": "posted", "message": response.get("name")})
        except Exception as exc:  # isolate per space; keep only the error type name
            outcomes.append({**base, "action": "failed", "error": type(exc).__name__})
    return outcomes
