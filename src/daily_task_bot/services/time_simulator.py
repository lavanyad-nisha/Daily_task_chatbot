"""Time simulator: CLOCK HH:MM shows what the bot would send to one bot admin at that time.

- Read-only. Nothing is sent to Chat and nothing is saved, so it cannot block the real 09:30 or 20:30
  runs (no reminder or routed-post records are written).
- Covers the admin's own account only: their morning plan, their evening reminder status, and where
  their saved entries would be posted (with the summary text).
- Only when DTB_TIME_SIMULATOR_ENABLED=true, and only for bot admins in a private chat (checked in
  chat_events.py before this runs).
- The background jobs still follow real time. The simulator does not move them.
"""

from datetime import date, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.config import Settings
from daily_task_bot.db.models import DsrSubmission, Employee, RoutedPost
from daily_task_bot.services.chat_reminders import _already_sent, morning_text_for
from daily_task_bot.services.routed_posting import plan_routed_posts
from daily_task_bot.services.routing_job import _lines_for, merge_status_changes, status_changes_for
from daily_task_bot.services.routing_sync import load_routes, roles_by_project
from daily_task_bot.services.routing_targets import load_projects, resolve_project_spaces
from daily_task_bot.services.summarizer import summarize


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _not_reached(label: str) -> str:
    return f"[{label}] not reached at this time."


async def project_summaries_text(session: Session, op_client: Any, settings: Settings,
                                 employee: Employee, today: date) -> str:
    """The 20:30 summaries for this employee, as they would be posted. Nothing is sent."""
    statuses = await op_client.get_statuses()
    lines = merge_status_changes(
        await _lines_for(session, op_client, employee, today, statuses),
        await status_changes_for(op_client, settings, employee, today, statuses),
        await load_projects(op_client))
    if not lines:
        return "No DSR saved and no status change in OpenProject today, so nothing would be posted."
    projects = await load_projects(op_client)
    project_spaces, labels = resolve_project_spaces(session, projects, {line.project_id for line in lines})
    # Rule-based summaries only: no paid AI call per test message, and Chat's reply time limit
    # (about 30 seconds) is not at risk. The live 20:30 run uses AI first, so its wording can differ.
    summaries = {line.work_package_id: summarize(line.work_done, None).text for line in lines
                 if not line.external}
    plan = plan_routed_posts(
        employee_name=employee.name, dsr_date=today, lines=lines,
        roles_by_project=roles_by_project(session, employee.id), routes=load_routes(session),
        summaries=summaries, project_spaces=project_spaces, labels=labels,
    )
    blocks = ["(Summaries here are rule-based; the live run uses AI, so its wording can differ.)"] if plan.posts else []
    blocks += [f"Would post to {post.label} ({post.space_id}):\n{post.text}" for post in plan.posts]
    blocks += [f"Held for review, not posted: #{line.work_package_id} ({reason})"
               for line, reason in plan.flagged]
    return "\n\n".join(blocks) or "Nothing would be posted."


async def simulate_at(session: Session, op_client: Any, settings: Settings, employee: Employee,
                      at: time, today: date) -> str:
    """What the bot would do for this employee at the given local time on today's date."""
    sections = [f"Simulated time {at:%H:%M} IST on {today.isoformat()}. Nothing is sent or saved."]
    if not settings.allow_external_writes or settings.dry_run:
        sections.append("Note: live sending is off on this server (DTB_ALLOW_EXTERNAL_WRITES=false or "
                        "DTB_DRY_RUN=true), so the real bot sends none of this today. This shows what it "
                        "would send once live sending is on.")

    morning = settings.morning_send_time
    if at >= _hhmm(morning):
        statuses = await op_client.get_statuses()
        # Only this admin's tasks: reading every open task could pass Chat's reply time limit.
        packages = await op_client.get_open_work_packages(statuses, settings.openproject_project_ids or None,
                                                          assignee_id=employee.openproject_user_id)
        projects = await load_projects(op_client)
        text = morning_text_for(session, settings, employee, today, statuses, packages, projects)
        sent = (" (already sent to you today, so the real job will not send it again)"
                if _already_sent(session, employee.id, "morning", today) else ", would be sent to you")
        sections.append(f"[{morning} morning plan{sent}]\n{text}")
    else:
        sections.append(_not_reached(f"{morning} morning plan"))

    evening = settings.evening_reminder_time
    if at >= _hhmm(evening):
        submitted = session.scalar(select(DsrSubmission.id).where(
            DsrSubmission.employee_id == employee.id, DsrSubmission.dsr_date == today,
        ).limit(1)) is not None
        if submitted:
            note = "skipped, because a DSR is already saved for today."
        elif _already_sent(session, employee.id, "evening", today):
            note = "already sent to you today, so the real job will not send it again."
        else:
            note = "the DSR form would be sent to you."
        sections.append(f"[{evening} evening reminder] {note}")
    else:
        sections.append(_not_reached(f"{evening} evening reminder"))

    routed = settings.routed_post_time
    if at >= _hhmm(routed):
        text = await project_summaries_text(session, op_client, settings, employee, today)
        posted = session.scalar(select(RoutedPost.id).where(
            RoutedPost.employee_id == employee.id, RoutedPost.post_date == today).limit(1)) is not None
        if posted:
            text = "Already posted for you today; the real job does not post twice.\n\n" + text
        sections.append(f"[{routed} project-space summaries]\n{text}")
    else:
        sections.append(_not_reached(f"{routed} project-space summaries"))

    return "\n\n".join(sections)
