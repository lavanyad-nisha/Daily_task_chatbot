"""Time simulator: CLOCK HH:MM shows what the bot would send to one bot admin at that time.

- Read-only. Nothing is sent to Chat and nothing is saved, so it cannot block the real 09:30 or 20:30
  runs (no reminder or routed-post records are written).
- Covers the admin's own account only: their morning plan, their evening reminder status, and where
  their saved entries would be posted (with the summary text).
- Only when DTB_TIME_SIMULATOR_ENABLED=true, and only for bot admins in a private chat (checked in
  chat_events.py before this runs).
- The background jobs still follow real time. The simulator does not move them.
"""

import asyncio
from datetime import date, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.config import Settings
from daily_task_bot.db.models import DsrSubmission, Employee
from daily_task_bot.services.chat_reminders import morning_text_for
from daily_task_bot.services.routed_posting import plan_routed_posts
from daily_task_bot.services.routing_job import _lines_for
from daily_task_bot.services.routing_sync import load_routes, roles_by_project
from daily_task_bot.services.routing_targets import load_projects, resolve_project_spaces
from daily_task_bot.services.summarizer import make_haiku_summarizer, summarize


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _not_reached(label: str) -> str:
    return f"[{label}] not reached at this time."


async def project_summaries_text(session: Session, op_client: Any, settings: Settings,
                                 employee: Employee, today: date) -> str:
    """The 20:30 summaries for this employee, as they would be posted. Nothing is sent."""
    statuses = await op_client.get_statuses()
    lines = await _lines_for(session, op_client, employee, today, statuses)
    if not lines:
        return "No DSR saved for today, so nothing would be posted."
    projects = await load_projects(op_client)
    project_spaces, labels = resolve_project_spaces(session, projects, {line.project_id for line in lines})
    summarizer = None
    if settings.anthropic_api_key is not None:
        summarizer = make_haiku_summarizer(settings.anthropic_api_key.get_secret_value())
    summaries = {}
    for line in lines:
        # Same rule as the live run: AI first, rule-based for a summary the AI fails on.
        result = await asyncio.to_thread(summarize, line.work_done, summarizer)
        summaries[line.work_package_id] = result.text
    plan = plan_routed_posts(
        employee_name=employee.name, dsr_date=today, lines=lines,
        roles_by_project=roles_by_project(session, employee.id), routes=load_routes(session),
        summaries=summaries, project_spaces=project_spaces, labels=labels,
    )
    blocks = [f"Would post to {post.label} ({post.space_id}):\n{post.text}" for post in plan.posts]
    blocks += [f"Held for review, not posted: #{line.work_package_id} ({reason})"
               for line, reason in plan.flagged]
    return "\n\n".join(blocks) or "Nothing would be posted."


async def simulate_at(session: Session, op_client: Any, settings: Settings, employee: Employee,
                      at: time, today: date) -> str:
    """What the bot would do for this employee at the given local time on today's date."""
    sections = [f"Simulated time {at:%H:%M} IST on {today.isoformat()}. Nothing is sent or saved."]

    morning = settings.morning_send_time
    if at >= _hhmm(morning):
        statuses = await op_client.get_statuses()
        packages = await op_client.get_open_work_packages(statuses, settings.openproject_project_ids or None)
        text = morning_text_for(session, settings, employee, today, statuses, packages)
        sections.append(f"[{morning} morning plan, would be sent to you]\n{text}")
    else:
        sections.append(_not_reached(f"{morning} morning plan"))

    evening = settings.evening_reminder_time
    if at >= _hhmm(evening):
        submitted = session.scalar(select(DsrSubmission.id).where(
            DsrSubmission.employee_id == employee.id, DsrSubmission.dsr_date == today,
        ).limit(1)) is not None
        note = ("skipped, because a DSR is already saved for today." if submitted
                else "the DSR form would be sent to you.")
        sections.append(f"[{evening} evening reminder] {note}")
    else:
        sections.append(_not_reached(f"{evening} evening reminder"))

    routed = settings.routed_post_time
    if at >= _hhmm(routed):
        text = await project_summaries_text(session, op_client, settings, employee, today)
        sections.append(f"[{routed} project-space summaries]\n{text}")
    else:
        sections.append(_not_reached(f"{routed} project-space summaries"))

    return "\n\n".join(sections)
