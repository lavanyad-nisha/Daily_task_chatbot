"""Post an employee's routed DSR entries to their project Chat spaces.

Dry run is the default. A message is sent only when external writes are allowed AND dry_run is off.
Each space gets one message per employee per day, listing only the entries routed to that space.
Entries without a route are not posted; they are returned for review.

The message is a card: a header (who, which day), a one-line total, then one section per project with a block
for each task (number and name, hours, what was done, a status change). The plain text version of the same post
is kept as the fallback text, which Chat shows in notifications and wherever a card cannot be shown.
"""

import html
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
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


def _line_text(line: PreviewLine, summaries: dict[int, str]) -> str:
    name = f"#{line.work_package_id} {line.task_title}" if line.task_title else f"#{line.work_package_id}"
    if line.external:  # a status change made in OpenProject
        return f"- {name}: {line.work_done}"
    text = f"- {name}: {line.hours} h, {summaries.get(line.work_package_id, line.work_done)}"
    return f"{text} ({line.status_note})" if line.status_note else text


MAX_CARD_WIDGETS = 90  # Chat allows 100 per card
MAX_CARD_BYTES = 28_000  # Chat allows 32,000
GREY = "#5F6368"


def _h(value: Decimal) -> str:
    """2.00 -> 2, 1.50 -> 1.5"""
    text = f"{value.normalize():f}"
    return text if "." in text or "E" not in text else f"{value:f}"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _grey(text: str) -> str:
    return f'<font color="{GREY}"><i>{_esc(text[:1].upper() + text[1:])}</i></font>'


def _task_block(line: PreviewLine, summaries: dict[int, str]) -> str:
    name = f"#{line.work_package_id} {line.task_title}" if line.task_title else f"#{line.work_package_id}"
    if line.external:  # a status change made in OpenProject
        return f"<b>{_esc(name)}</b><br>{_grey(line.work_done)}"
    block = f"<b>{_esc(name)}</b> · {_h(line.hours)} h<br>{_esc(summaries.get(line.work_package_id, line.work_done))}"
    if line.status_note:
        block += f"<br>{_grey(line.status_note)}"
    return block


def build_post_card(employee_name: str, dsr_date: date, projects: Mapping[str | None, Sequence[PreviewLine]],
                    summaries: dict[int, str]) -> dict[str, Any] | None:
    """The post as a card, or None when it would not fit one (the plain text is posted instead)."""
    own = [line for group in projects.values() for line in group if not line.external]
    changes = [line for group in projects.values() for line in group if line.external]
    total = sum((line.hours for line in own), Decimal(0))
    parts = [f"<b>{len(own)} task{'s' if len(own) != 1 else ''}</b> · <b>{_h(total)} h</b> reported"]
    if changes:
        parts.append(f"{len(changes)} status update{'s' if len(changes) != 1 else ''} in OpenProject")
    sections: list[dict[str, Any]] = [{"widgets": [{"textParagraph": {"text": " · ".join(parts)}}]}]
    for heading, group in projects.items():
        widgets: list[dict[str, Any]] = []
        for index, line in enumerate(group):
            if index:
                widgets.append({"divider": {}})
            widgets.append({"textParagraph": {"text": _task_block(line, summaries)}})
        sections.append({"header": heading or "Other", "widgets": widgets})
    card = {
        "header": {"title": "Daily update", "subtitle": f"{employee_name} · {dsr_date.strftime('%a, %d %b %Y')}"},
        "sections": sections,
    }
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
        body = [f"Daily update for {dsr_date.isoformat()} from {employee_name}:"]
        projects: dict[str | None, list[PreviewLine]] = {}
        for line in entries:
            projects.setdefault(line.project, []).append(line)
        for heading, group in projects.items():
            if heading:  # the project is named once; the tasks under it carry no project label
                body.append(f"*{heading}*")
            body += [_line_text(line, summaries) for line in group]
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
