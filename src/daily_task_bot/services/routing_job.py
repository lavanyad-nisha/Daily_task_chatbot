"""Daily routed posting: refresh roles, summarise each pilot employee's saved entries, post per space.

- Dry run (the default) logs what would be posted. Nothing is sent and nothing is recorded.
- A live post is recorded in routed_posts, so the same employee, space and day is never posted twice.
  Live runs repeat every background cycle after routed_post_time, so DSRs saved later in the evening
  are posted too. Entries for spaces already posted today are not summarised again (no extra AI calls).
  A correction made after the employee's post for that space is not posted again.
- Only pilot employees with saved entries for the day are handled.
- Reads OpenProject (memberships, tasks) and writes only to the bot database, plus Chat posts when live.
"""

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from daily_task_bot.config import Settings, is_pilot
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, RoutedPost
from daily_task_bot.domain.chat_cards import project_heading
from daily_task_bot.services.chat_events import local_today
from daily_task_bot.services.dsr_preview import PreviewLine
from daily_task_bot.services.project_catalog import client_and_sub
from daily_task_bot.services.routed_posting import plan_routed_posts, send_plans
from daily_task_bot.services.routing_sync import load_routes, roles_by_project, sync_employee_roles
from daily_task_bot.services.routing_targets import load_projects, resolve_project_spaces
from daily_task_bot.services.summarizer import (
    AI_METHOD,
    AI_TIMEOUT_SECONDS,
    make_haiku_summarizer,
    summarize,
)

log = logging.getLogger("daily_task_bot.routing")

SUMMARY_TIMEOUT_SECONDS = AI_TIMEOUT_SECONDS  # one slow AI call must not hold up the background loop


def is_live(settings: Settings) -> bool:
    return settings.allow_external_writes and not settings.dry_run


def routing_done_for_today(settings: Settings, result: dict[str, Any]) -> bool:
    """Whether the background loop can stop running the routing job for the rest of the local day.

    Before routed_post_time: not done. A live run: never done, so later DSRs are posted on the next
    cycle (routed_posts prevents duplicates). Dry run or skipped: done after one run, so the summaries
    are not rebuilt every cycle.
    """
    if result.get("status") == "waiting":
        return False
    if result.get("status") == "ran" and is_live(settings):
        return False
    return True


def _clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def is_due(settings: Settings, now: datetime) -> bool:
    """True once the routed-posting time has passed, in the configured timezone."""
    local_now = now.astimezone(ZoneInfo(settings.timezone))
    return local_now.time() >= _clock(settings.routed_post_time)


async def _lines_for(session: Session, op_client: Any, employee: Employee, day, statuses) -> list[PreviewLine]:
    submission = session.scalar(select(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id,
        DsrSubmission.dsr_date == day,
        DsrSubmission.is_current.is_(True),
    ))
    if submission is None:
        return []
    entries = session.scalars(select(DsrEntry).where(DsrEntry.submission_id == submission.id)
                              .order_by(DsrEntry.id)).all()
    projects = await load_projects(op_client)
    lines: list[PreviewLine] = []
    for entry in entries:
        detail = await op_client.get_work_package(entry.work_package_id, statuses)
        if detail is None:
            lines.append(PreviewLine(entry.work_package_id, None, entry.hours_spent, entry.work_done,
                                     note="work package not visible in OpenProject"))
        else:
            # The status the person chose today, else the one the task has now.
            status_id = entry.new_status_id if entry.new_status_id is not None else detail.status_id
            known = (statuses or {}).get(status_id)
            lines.append(PreviewLine(
                entry.work_package_id, detail.project_id, entry.hours_spent, entry.work_done,
                task_title=getattr(detail, "subject", None), status=known.name if known else None,
                project=_heading(projects, detail.project_id, getattr(detail, "project_name", None))))
    return lines


def _heading(projects: list[Any], project_id: int | None, project_name: str | None) -> str | None:
    """The project heading for a task, or None when its project is not known."""
    if project_name is None and not any(p.id == project_id for p in projects):
        return None
    client, sub = client_and_sub(projects, project_id, project_name)
    return project_heading(client, sub)


def _change_text(change: Any) -> str:
    return f"status changed in OpenProject from {change.from_status} to {change.to_status}"


def merge_status_changes(lines: list[PreviewLine], changes: list[Any],
                         projects: list[Any] | None = None) -> list[PreviewLine]:
    """DSR lines, with a note on those whose status was also changed in OpenProject, plus one line for
    each changed task that is not in the DSR. Each task appears once."""
    by_task = {change.work_package_id: change for change in changes}
    merged = [replace(line, status_note=_change_text(by_task[line.work_package_id]))
              if line.work_package_id in by_task else line for line in lines]
    in_dsr = {line.work_package_id for line in lines}
    merged += [PreviewLine(change.work_package_id, change.project_id, Decimal(0), _change_text(change),
                           external=True, task_title=change.subject, status=change.to_status,
                           project=_heading(projects or [], change.project_id, change.project_name))
               for change in changes if change.work_package_id not in in_dsr]
    return merged


async def status_changes_for(op_client: Any, settings: Settings, employee: Employee, day,
                             statuses) -> list[Any]:
    """Status changes the employee made directly in OpenProject that day. [] when they cannot be read:
    the DSR posts must not depend on it."""
    try:
        return await op_client.list_status_changes(employee.openproject_user_id, day, settings.timezone,
                                                   statuses)
    except Exception as exc:  # read-only extra; the DSR entries are still posted
        log.warning("OpenProject status changes unavailable: %s", type(exc).__name__)
        return []


async def run_routing_cycle(session_factory: sessionmaker, settings: Settings, op_client: Any, gchat: Any,
                            *, now: datetime, summarizer: Any | None) -> dict[str, Any]:
    day = local_today(settings, now)
    report: dict[str, Any] = {"day": day.isoformat(), "roles": None, "employees": 0, "skipped": 0,
                              "posted": 0, "would_post": 0, "failed": 0, "flagged": 0, "already_posted": 0}

    memberships = await op_client.list_user_memberships()
    with session_factory() as session:
        report["roles"] = sync_employee_roles(session, memberships)
        session.commit()

    statuses = await op_client.get_statuses()
    projects = await load_projects(op_client)
    with session_factory() as session:
        employees = [
            e for e in session.scalars(select(Employee).where(
                Employee.is_active.is_(True), Employee.chat_user_id.is_not(None),
                Employee.openproject_user_id.is_not(None))).all()
            if is_pilot(settings, e)
        ]
        routes = load_routes(session)
        for employee in employees:
            lines = await _lines_for(session, op_client, employee, day, statuses)
            if not lines:  # no DSR: nothing is posted, not even status changes
                report["skipped"] += 1
                continue
            done_spaces = set(session.scalars(select(RoutedPost.space_id).where(
                RoutedPost.employee_id == employee.id, RoutedPost.post_date == day)))
            roles = roles_by_project(session, employee.id)
            project_spaces, labels = resolve_project_spaces(session, projects, {l.project_id for l in lines})
            # Plan first without summaries, so entries for spaces already posted are never summarised.
            draft = plan_routed_posts(employee_name=employee.name, dsr_date=day, lines=lines,
                                      roles_by_project=roles, routes=routes,
                                      project_spaces=project_spaces, labels=labels)
            pending_ids = {wp for p in draft.posts if p.space_id not in done_spaces for wp in p.work_package_ids}
            if not pending_ids:
                report["already_posted"] += 1
                continue
            report["employees"] += 1
            if not done_spaces:
                # Changes made in OpenProject itself go out with the first post of the day. They are read
                # only when there is a post to send: this job runs every minute until midnight.
                lines = merge_status_changes(
                    lines, await status_changes_for(op_client, settings, employee, day, statuses), projects)
                project_spaces, labels = resolve_project_spaces(session, projects, {l.project_id for l in lines})
            summaries = {}
            method_of = {}
            for line in lines:
                if line.work_package_id in pending_ids and not line.external:
                    # AI first for each summary; a failed one falls back to rule-based on its own.
                    # The SDK call is blocking; run it in a thread so the web server keeps answering.
                    result = await asyncio.to_thread(summarize, line.work_done, summarizer)
                    summaries[line.work_package_id] = result.text
                    method_of[line.work_package_id] = result.method
            plan = plan_routed_posts(
                employee_name=employee.name, dsr_date=day, lines=lines,
                roles_by_project=roles, routes=routes, summaries=summaries,
                project_spaces=project_spaces, labels=labels,
            )
            report["flagged"] += len(plan.flagged)
            posts = [p for p in plan.posts if p.space_id not in done_spaces]
            outcomes = await send_plans(gchat, posts, allow_writes=settings.allow_external_writes,
                                        dry_run=settings.dry_run)
            for outcome in outcomes:
                action = outcome["action"]
                if action == "posted":
                    tasks = outcome.get("tasks") or []
                    ai_count = sum(1 for wp in tasks if method_of.get(wp) == AI_METHOD)
                    summarised = sum(1 for wp in tasks if wp in method_of)
                    session.add(RoutedPost(employee_id=employee.id, space_id=outcome["space"],
                                           post_date=day, message_name=outcome.get("message"),
                                           ai_summaries=ai_count, rule_based_summaries=summarised - ai_count))
                    report["posted"] += 1
                elif action == "would_post":
                    report["would_post"] += 1
                else:
                    report["failed"] += 1
            session.commit()
    return report


async def run_routing_once(settings: Settings, session_factory: sessionmaker, *, now: datetime) -> dict[str, Any]:
    """Build clients from settings and run one routing cycle. Skips quietly when not configured or not due."""
    if not is_due(settings, now):
        return {"status": "waiting", "reason": "routed post time not reached"}
    if settings.gchat_service_account_file is None or not settings.gchat_service_account_file.is_file():
        return {"status": "skipped", "reason": "Google Chat service account file is not configured"}
    if settings.openproject_api_key is None:
        return {"status": "skipped", "reason": "OpenProject is not configured"}

    from daily_task_bot.clients.gchat import GChatClient
    from daily_task_bot.clients.openproject import OpenProjectClient

    op_client = OpenProjectClient(settings.openproject_base_url,
                                  settings.openproject_api_key.get_secret_value(), writes_enabled=False)
    gchat = GChatClient(settings.gchat_service_account_file)
    summarizer = None
    if settings.anthropic_api_key is not None:
        summarizer = make_haiku_summarizer(settings.anthropic_api_key.get_secret_value())
    try:
        report = await run_routing_cycle(session_factory, settings, op_client, gchat, now=now, summarizer=summarizer)
        return {"status": "ran", **report}
    finally:
        await gchat.aclose()
        await op_client.aclose()
