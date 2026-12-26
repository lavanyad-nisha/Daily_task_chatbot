"""Google Chat inbound events: verify the sender, then handle messages and form submissions.

Security:
- Every request must carry a Google-signed bearer token whose audience equals the configured
  endpoint URL and whose issuer is the Chat service. Anything else is refused before parsing.
- The employee is identified only by the Chat user ID in the event, which must match a
  registered employee. Nothing is trusted from form contents about identity.
- Each submitted task must be open and assigned to that employee in OpenProject. Otherwise the
  whole submission is refused and nothing is saved.
"""

import asyncio
import json
import logging
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.config import Settings, is_pilot
from daily_task_bot.db.models import (
    DsrEntry,
    DsrSubmission,
    Employee,
    ExternalSyncRecord,
    TaskCreation,
    TaskReassignment,
)
from daily_task_bot.domain.chat_cards import (
    CANCEL_UPDATE_FUNCTION,
    CONFIRM_UPDATE_FUNCTION,
    LIST_PAGE_FUNCTION,
    NEWTASK_FUNCTION,
    NEWTASK_TYPES,
    PAGE_ACTIONS,
    PAGE_BACK,
    PAGE_DATES,
    PAGE_DUE,
    PAGE_FINISH,
    PAGE_FUNCTION,
    PAGE_NEWTASK,
    PAGE_NEXT,
    PAGE_OPEN,
    PAGE_PICK,
    PAGE_REASSIGN,
    PAGE_SAVE,
    TYPED_PARAM,
    UNSAVED_NOTE,
    decode_typed,
    encode_typed,
    REASSIGN_FUNCTION,
    SET_DATES_FUNCTION,
    SUBMIT_FUNCTION,
    MAX_CARD_BYTES,
    CardTask,
    StatusChoice,
    build_dsr_card,
    assignee_from_inputs,
    new_task_inputs,
    build_dsr_summary_card,
    build_due_card,
    build_new_task_card,
    build_project_list_card,
    build_reassign_card,
    build_task_dates_card,
    build_task_form_card,
    build_task_page_card,
    build_task_reassign_card,
    typed_values,
    build_update_card,
    project_sections,
    SHOWN_DATES_PARAM,
    SINGLE_TASK_PARAM,
    changed_picks,
    closed_form,
    decode_shown_dates,
    due_label,
    fit_form,
    date_from_inputs,
    due_field,
    parse_dsr_form,
    parse_update_form,
    start_field,
)
from daily_task_bot.domain.chat_commands import HELP_TEXT, Command, parse_command
from daily_task_bot.domain.durations import HOURS_HINT, parse_hours
from daily_task_bot.domain.task_window import (
    DUE_SOON,
    NO_DUE,
    OVERDUE,
    TaskRules,
    is_completed,
    is_eligible,
    window_group,
)
from daily_task_bot.services.dsr_preview import PreviewLine, build_preview_text
from daily_task_bot.services.dsr_updates import (
    TaskChange,
    apply_form_rows,
    apply_task_change,
    changed_rows,
)
from daily_task_bot.services.openproject_time_sync import push_entry_now
from daily_task_bot.services.project_catalog import (
    CATALOG,
    client_and_sub,
    descendants,
    find_by_id,
    find_by_name,
)
from daily_task_bot.services.routing_sync import load_routes, roles_by_project
from daily_task_bot.services.routing_targets import load_projects, resolve_project_spaces
from daily_task_bot.services.space_links import (
    describe_link,
    clients_to_list,
    link_space,
    list_page,
    linked_client,
    pick_from_list,
    project_list_reply,
    route_marks,
    route_sub_project,
    sub_projects_to_list,
    unlink_space,
    unroute_sub_project,
)

CHAT_ISSUER = "chat@system.gserviceaccount.com"
log = logging.getLogger("uvicorn.error")


class ChatAuthError(Exception):
    """The request did not carry a valid Google Chat token for this endpoint."""


def verify_chat_token(token: str, audience: str | None,
                      addon_service_account: str | None = None) -> dict[str, Any]:
    """Verify a Google-signed token from Chat. Raises ChatAuthError on any problem.

    Accepted signers: Google Chat itself (plain Chat apps), or this project's own Workspace
    add-on service account (Chat apps built as add-ons). Any other signer is refused, even with
    the right audience, because another project's add-on could point at this URL.
    """
    if not audience:
        raise ChatAuthError("endpoint audience is not configured")
    try:
        claims = id_token.verify_oauth2_token(token, google_requests.Request(), audience=audience)
    except Exception as exc:  # signature, audience or expiry failure
        raise ChatAuthError(type(exc).__name__) from exc
    if claims.get("iss") == CHAT_ISSUER or claims.get("email") == CHAT_ISSUER:
        return claims
    if (addon_service_account and claims.get("email") == addon_service_account
            and claims.get("email_verified") is True):
        return claims
    raise ChatAuthError("token was not issued to Google Chat or this project's add-on")


def local_today(settings: Settings, now: datetime | None = None) -> date:
    from zoneinfo import ZoneInfo
    base = now or datetime.now(ZoneInfo(settings.timezone))
    return base.astimezone(ZoneInfo(settings.timezone)).date()


def find_employee(session: Session, event: dict[str, Any]) -> Employee | None:
    """Find the employee by Chat user ID, or link them once by their Google-verified email.

    The event body is trusted only after the Google-signed token was verified. The email link is
    made only when that employee has no Chat user ID yet, so an existing link is never replaced.
    """
    user = event.get("user") or {}
    chat_user = user.get("name")
    if not chat_user:
        return None
    employee = session.scalar(
        select(Employee).where(Employee.chat_user_id == chat_user, Employee.is_active.is_(True)))
    if employee is not None:
        return employee
    email = str(user.get("email") or "").strip().lower()
    if not email:
        return None
    employee = session.scalar(
        select(Employee).where(Employee.email == email, Employee.is_active.is_(True)))
    if employee is None or employee.chat_user_id is not None:
        return None
    employee.chat_user_id = chat_user
    session.flush()
    return employee


@dataclass(frozen=True)
class TaskOverview:
    listed: list[CardTask]  # by client, then overdue, due soon, no due date; the numbers TASKS, UPDATE, STATUS use
    all_open: list[CardTask] = field(default_factory=list)  # every open task of the person, by ID


MAX_BLANK_LISTED = 10  # tasks named in the reply after a DSR
_GROUP_ORDER = {OVERDUE: 0, DUE_SOON: 1, NO_DUE: 2}


async def task_overview(op_client: Any, employee: Employee, settings: Settings, today: date) -> TaskOverview:
    """The employee's open tasks, grouped by client.

    Listed: overdue, due within the window (task_window_days, counting today), or with no due date.
    Tasks due after the window are not listed. Order: client name, then overdue, due soon, no due date;
    each by due date, then ID. Each task carries its client (the top-level project) and its sub-project.
    """
    statuses = await op_client.get_statuses()
    packages = await op_client.get_open_work_packages(
        statuses, settings.openproject_project_ids or None, assignee_id=employee.openproject_user_id,
    )
    projects = await load_projects(op_client)
    rules = TaskRules.from_settings(settings)
    mine = [wp for wp in packages if wp.assignee_id == employee.openproject_user_id]

    def card(wp, group=None) -> CardTask:
        client, sub = client_and_sub(projects, wp.project_id, wp.project_name)
        return CardTask(wp.id, wp.subject, wp.status_name, wp.due_date, group, client, sub, wp.lock_version,
                        start_date=wp.start_date)

    listed = [card(wp, g) for wp in mine if (g := window_group(wp, today, rules)) is not None]
    listed.sort(key=lambda t: ((t.client or "").casefold(), (t.sub_project or "").casefold(), _GROUP_ORDER[t.group],
                               t.due_date or date.max, t.work_package_id))
    return TaskOverview(
        listed=listed,
        all_open=[card(wp) for wp in sorted(mine, key=lambda w: w.id) if is_eligible(wp, rules)],
    )


async def with_allowed_statuses(op_client: Any, tasks: list[CardTask]) -> list[CardTask]:
    """Each task with the statuses OpenProject allows for it right now (its own workflow, so a User story
    can have more options than a Task). A task whose list cannot be read keeps None and the general
    approved list is used for it. Reads only; a few requests at a time."""
    gate = asyncio.Semaphore(6)

    async def one(task: CardTask) -> CardTask:
        if task.lock_version is None:
            return task
        async with gate:
            try:
                allowed = await op_client.get_allowed_status_ids(task.work_package_id,
                                                                 lock_version=task.lock_version)
            except Exception as exc:  # the dropdown falls back to the approved list for this task
                log.warning("allowed statuses unavailable for #%s: %s", task.work_package_id, type(exc).__name__)
                return task
        return replace(task, status_ids=tuple(sorted(allowed)))

    return list(await asyncio.gather(*(one(t) for t in tasks)))


async def open_tasks_for(op_client: Any, employee: Employee, settings: Settings, today: date) -> list[CardTask]:
    """The listed tasks only (see task_overview). UPDATE and STATUS numbers follow this order."""
    return (await task_overview(op_client, employee, settings, today)).listed


def _day(value: date) -> str:
    return f"{value.day} {value.strftime('%b')}"


def tasks_text(tasks: list[CardTask], today: date, window_days: int) -> str:
    """The TASKS reply: grouped under each project's title; under each project an Overdue, a Due soon and a
    No due date section, numbered straight through."""
    if not tasks:
        return ("You have no open tasks assigned to you. A task is listed when it is assigned to you in "
                "OpenProject and not completed, and it is overdue, due within the next "
                f"{window_days} days, or has no due date.")
    last = today + timedelta(days=window_days - 1)
    soon_header = f"Due in the next {window_days} days ({_day(today)} - {_day(last)})"
    blocks: list[str] = []
    number = 0
    for heading, date_sections in project_sections(tasks, soon_header):
        if heading:
            blocks.append(f"*{heading}*")
        for header, group in date_sections:
            lines = [f"{header}:"] if header else []
            for task in group:
                number += 1
                lines.append(f"{number}. #{task.work_package_id} {task.subject} "
                             f"({task.status_name}, {due_label(task.due_date)})")
            blocks.append("\n".join(lines))
    return "Your tasks:\n\n" + "\n\n".join(blocks)


async def status_choices_for(op_client: Any, settings: Settings) -> list[StatusChoice]:
    statuses = await op_client.get_statuses()
    return [StatusChoice(sid, statuses[sid].name) for sid in sorted(settings.dsr_status_choices) if sid in statuses]


def _fmt_hours(hours: Decimal) -> str:
    return format(hours.normalize(), "f")


async def blank_tasks_for(session: Session, op_client: Any, settings: Settings, employee: Employee,
                          today: date) -> list[CardTask]:
    """Tasks on today's form that have nothing saved for today yet. [] when OpenProject cannot be read:
    the DSR is already saved, so this reminder must not turn the reply into an error."""
    try:
        overview = await task_overview(op_client, employee, settings, today)
    except Exception as exc:  # reminder only
        log.warning("blank-task reminder skipped: %s", type(exc).__name__)
        return []
    saved_ids = set(prefill_for(session, employee, today))
    return [t for t in overview.listed if t.work_package_id not in saved_ids]


def prefill_for(session: Session, employee: Employee, today: date) -> dict[int, dict[str, str | None]]:
    """Today's saved entries by task, so the DSR form opens with them already filled in."""
    submission = session.scalar(select(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id,
        DsrSubmission.dsr_date == today,
        DsrSubmission.is_current.is_(True),
    ))
    if submission is None:
        return {}
    return {
        e.work_package_id: {
            "hours": _fmt_hours(e.hours_spent),
            "work": e.work_done,
            "remaining": e.remaining_work,
            "remaining_hours": None if e.remaining_hours is None else _fmt_hours(e.remaining_hours),
            "percent": None if e.percent_complete is None else str(e.percent_complete),
            "proof": e.proof_link,
            "status": str(e.new_status_id) if e.new_status_id is not None else None,
        }
        for e in submission.entries
    }


async def dsr_card_for(session: Session, op_client: Any, settings: Settings, employee: Employee,
                       today: date) -> dict[str, Any]:
    overview = await task_overview(op_client, employee, settings, today)
    prefill = prefill_for(session, employee, today)
    if settings.dsr_form_style == "pages" and (overview.listed or _can_add_tasks(settings)):
        # One task per card, starting at the first task not reported yet. With no tasks the summary card opens, so
        # a person with no assigned work can still add a task.
        return await _page_card(op_client, settings, employee, today, overview.listed, prefill)
    shown, ranked = fit_form(overview.listed, frozenset(prefill))
    shown = await with_allowed_statuses(op_client, shown)  # only for tasks on the form
    choices = await status_choices_for(op_client, settings)
    while True:
        card = build_dsr_card(
            employee_name=employee.name, dsr_date=today, tasks=shown, status_choices=choices,
            window_days=settings.task_window_days, prefill=prefill,
            openproject_url=settings.openproject_base_url, hidden=len(overview.listed) - len(shown),
        )
        if len(shown) <= 1 or len(json.dumps(card).encode()) <= MAX_CARD_BYTES:
            return card
        least = ranked.pop().work_package_id  # too big for Chat: leave out the least important task
        shown = [t for t in shown if t.work_package_id != least]


def _can_add_tasks(settings: Settings) -> bool:
    """The Add a task button and NEWTASK exist only when the TL has switched them on and live writes are allowed."""
    return settings.create_tasks_enabled and immediate_status_enabled(settings)


def _summary_card(employee: Employee, today: date, listed: list[CardTask],
                  prefill: dict[int, dict[str, str | None]], note: str | None = None,
                  can_add_task: bool = False) -> dict[str, Any]:
    """The last card of the one-task-per-card DSR: what is saved and what is not filled in yet."""
    missing = [t for t in listed if t.work_package_id not in prefill]
    return build_dsr_summary_card(
        employee_name=employee.name, dsr_date=today, total=len(listed), saved_count=len(listed) - len(missing),
        missing=missing, last_task_id=listed[-1].work_package_id if listed else None, note=note,
        can_add_task=can_add_task)


async def _page_card(op_client: Any, settings: Settings, employee: Employee, today: date, listed: list[CardTask],
                     prefill: dict[int, dict[str, str | None]], *, target_id: int | None = None,
                     note: str | None = None, note_ok: bool = True,
                     typed: dict[str, str | None] | None = None) -> dict[str, Any]:
    """One task of today's DSR on its own card. Without a target it is the first task not reported yet; when
    every task is reported (or there are none) it is the summary card. `typed` keeps refused values in the boxes."""
    if target_id is None:
        task = next((t for t in listed if t.work_package_id not in prefill), None)
    else:
        task = next((t for t in listed if t.work_package_id == target_id), None)
    if task is None:
        return _summary_card(employee, today, listed, prefill, note, can_add_task=_can_add_tasks(settings))
    position = [t.work_package_id for t in listed].index(task.work_package_id) + 1
    task = (await with_allowed_statuses(op_client, [task]))[0]  # the statuses OpenProject allows for this task
    people = await _assignees_for(op_client, settings, employee, task.work_package_id)
    return build_task_page_card(
        employee_name=employee.name, dsr_date=today, task=task, position=position, total=len(listed),
        saved_count=sum(1 for t in listed if t.work_package_id in prefill),
        status_choices=await status_choices_for(op_client, settings),
        saved=typed if typed is not None else prefill.get(task.work_package_id),
        is_saved=task.work_package_id in prefill, openproject_url=settings.openproject_base_url,
        note=note, note_ok=note_ok, assignees=people, can_add_task=_can_add_tasks(settings))


async def _assignees_for(op_client: Any, settings: Settings, employee: Employee, wp_id: int
                         ) -> list[tuple[int, str]]:
    """Who the employee may give this task to: the people OpenProject allows for it, except the employee.
    [] (no Reassign row) when reassigning is off, live writes are off, or OpenProject cannot be asked."""
    if not (settings.reassign_enabled and immediate_status_enabled(settings)):
        return []
    try:
        people = await op_client.get_available_assignees(wp_id)
    except Exception as exc:  # the card still works without the Reassign row
        log.warning("assignee list unavailable for #%s: %s", wp_id, type(exc).__name__)
        return []
    return [(user_id, name) for user_id, name in people if user_id != employee.openproject_user_id]


async def _reassign_card_for(op_client: Any, settings: Settings, employee: Employee, task: CardTask,
                             note: str | None = None) -> dict[str, Any]:
    """The REASSIGN [task] card, or a short message saying why it cannot be offered."""
    wp_id = task.work_package_id
    if not settings.reassign_enabled:
        return _text("Reassigning from Chat is switched off.")
    if not immediate_status_enabled(settings):
        return _text(f"Changes to OpenProject are switched off here, so #{wp_id} cannot be reassigned.")
    try:
        people = [(i, n) for i, n in await op_client.get_available_assignees(wp_id)
                  if i != employee.openproject_user_id]
    except Exception as exc:
        log.warning("assignee list unavailable for #%s: %s", wp_id, type(exc).__name__)
        return _text(f"OpenProject could not tell me who can take #{wp_id}. Try again in a moment.")
    if not people:
        return _text(f"No one else can be assigned #{wp_id} in OpenProject.")
    return build_reassign_card(employee_name=employee.name, task=task, people=people,
                               openproject_url=settings.openproject_base_url, note=note)


async def _reassign_button(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                           employee: Employee, today: date) -> dict[str, Any]:
    """The Reassign button on the REASSIGN [task] card: give the task away. Success replaces the card with the
    result; a refusal keeps the card, with the reason above it."""
    raw_task = str((common.get("parameters") or {}).get("task") or "")
    if not raw_task.isdigit():
        return _text("That action is not available.")
    wp_id = int(raw_task)
    ok, note = await _reassign_task(common, session, op_client, settings, employee, today, wp_id)
    if ok:
        return closed_form(note)
    task = _task_by_id(await task_overview(op_client, employee, settings, today), wp_id)
    if task is None:
        return closed_form(note)
    card = await _reassign_card_for(op_client, settings, employee, task, note=note)
    return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card} if "cardsV2" in card else card


def _unsynced_hours_today(session: Session, employee: Employee, today: date, wp_id: int) -> bool:
    """True when hours saved today on this task have not reached OpenProject yet (no time entry sent for them)."""
    entry_id = session.scalar(select(DsrEntry.id).join(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id, DsrSubmission.dsr_date == today,
        DsrSubmission.is_current.is_(True), DsrEntry.work_package_id == wp_id))
    if entry_id is None:
        return False
    return session.scalar(select(ExternalSyncRecord.id).where(
        ExternalSyncRecord.dsr_entry_id == entry_id, ExternalSyncRecord.target == "openproject_time",
        ExternalSyncRecord.status == "sent").limit(1)) is None


async def _reassign_task(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                         employee: Employee, today: date, wp_id: int) -> tuple[bool, str]:
    """Give the task on the card to the person picked in the Reassign dropdown, in OpenProject, at once.

    Returns (ok, note). Nothing is trusted from the form except who was picked: the task must be visible, open
    and assigned to the employee, and the person must be one OpenProject allows for it. The change counts only
    when OpenProject shows the new assignee afterwards.
    """
    task = f"#{wp_id}"
    if not settings.reassign_enabled:
        return False, "Reassigning from Chat is switched off."
    if not immediate_status_enabled(settings):
        return False, f"Not reassigned: {task} - changes to OpenProject are switched off here."
    target = assignee_from_inputs(common.get("formInputs") or {}, wp_id)
    if target is None:
        return False, "Pick a person under Reassign first, then press Reassign."
    if target == employee.openproject_user_id:
        return False, f"{task} is already yours."
    statuses = await op_client.get_statuses()
    detail = await op_client.get_work_package(wp_id, statuses)
    if detail is None:
        return False, f"Not reassigned: {task} is not visible in OpenProject."
    if detail.assignee_id != employee.openproject_user_id:
        return False, f"Not reassigned: {task} is not assigned to you."
    if detail.status_is_closed:
        return False, f"Not reassigned: {task} is closed."
    if detail.lock_version is None:
        return False, f"Not reassigned: {task} could not be read from OpenProject. Try again."
    try:
        names = dict(await op_client.get_available_assignees(wp_id))
        if target not in names:
            return False, f"Not reassigned: OpenProject does not allow that person on {task}."
        await op_client.update_work_package_assignee(wp_id, lock_version=detail.lock_version, assignee_id=target)
        after = await op_client.get_work_package(wp_id, statuses)
    except Exception as exc:
        log.warning("reassign failed for #%s: %s", wp_id, type(exc).__name__)
        return False, f"Not reassigned: OpenProject did not accept the change for {task}{_reason(exc)}."
    if after is None or after.assignee_id != target:
        return False, f"Not reassigned: OpenProject did not change the assignee of {task}."
    try:  # OpenProject's history names the bot, so keep our own record of who asked
        session.add(TaskReassignment(work_package_id=wp_id, from_employee_id=employee.id,
                                     from_openproject_user_id=employee.openproject_user_id or 0,
                                     to_openproject_user_id=target, to_name=names[target]))
        session.commit()
    except Exception:  # the task has moved; the record must not turn that into an error
        session.rollback()
        log.exception("reassignment of #%s to user %s was not recorded", wp_id, target)
    note = f"✓ {task} reassigned to {names[target]}. It is no longer on your list."
    if _unsynced_hours_today(session, employee, today, wp_id):
        note += (" Hours you saved on it today have not reached OpenProject yet and may be flagged for review, "
                 "because it is no longer assigned to you.")
    return True, note


# ---- Add a task ---------------------------------------------------------------------------------------------

def _project_label(projects: dict[int, Any], project_id: int) -> str:
    """A sub-project's name after its main project's, "Main project › Sub-project", so the list reads grouped by
    main project and two sub-projects with similar names can be told apart."""
    project = projects[project_id]
    parent = projects.get(project.parent_id) if project.parent_id else None
    return f"{parent.name} › {project.name}" if parent else project.name


async def _member_projects(op_client: Any, employee: Employee) -> list[tuple[int, str]]:
    """(ID, label) of the sub-projects the employee is a member of. Only these can take a task for them.

    A main project (one with no parent) is never listed: tasks are created in sub-projects only. The label names
    the main project first, for reference, and the list is sorted by it."""
    ids = await op_client.list_user_project_ids(employee.openproject_user_id)
    projects = {p.id: p for p in await CATALOG.projects(op_client.list_projects)}
    if not ids <= projects.keys():  # a project made in the last hour: read OpenProject once more
        projects = {p.id: p for p in await CATALOG.projects(op_client.list_projects, refresh=True)}
    return sorted(((pid, _project_label(projects, pid)) for pid in ids
                   if pid in projects and projects[pid].parent_id is not None),
                  key=lambda item: (item[1].casefold(), item[0]))


async def _is_main_project(op_client: Any, project_id: int) -> bool:
    projects = {p.id: p for p in await CATALOG.projects(op_client.list_projects)}
    return project_id in projects and projects[project_id].parent_id is None


async def _new_task_card_for(op_client: Any, settings: Settings, employee: Employee, today: date, *,
                             from_dsr: bool, typed: dict[str, str] | None = None, note: str | None = None
                             ) -> dict[str, Any]:
    """The Add a task card, or a short message saying why it cannot be offered."""
    if not settings.create_tasks_enabled:
        return _text("Adding tasks from Chat is switched off.")
    if not immediate_status_enabled(settings):
        return _text("Changes to OpenProject are switched off here, so a task cannot be added.")
    if employee.openproject_user_id is None:
        return _text("Your OpenProject account is not linked, so a task cannot be added for you.")
    try:
        projects = await _member_projects(op_client, employee)
    except Exception as exc:
        log.warning("project list unavailable for new task: %s", type(exc).__name__)
        return _text("OpenProject could not list your projects. Try again in a moment.")
    if not projects:
        return _text("You are not a member of any OpenProject sub-project, so I cannot add a task for you. "
                     "Tasks are added in sub-projects only. Ask your project manager to add you to the "
                     "sub-project first.")
    return build_new_task_card(employee_name=employee.name, projects=projects, dsr_date=today, from_dsr=from_dsr,
                               typed=typed, note=note)


def _new_task_hours(values: dict[str, str]) -> tuple[Decimal | None, str | None]:
    """(hours, problem) from the optional Hours and Work done boxes. Both blank means no time is logged."""
    raw, work = values["hours"], values["work"]
    if not raw and not work:
        return None, None
    if not raw:
        return None, "Enter the hours worked, or clear Work done."
    hours = parse_hours(raw)
    if hours is None:
        return None, f"Hours worked must be a number or a time ({HOURS_HINT})."
    if not Decimal(0) < hours <= Decimal(24):
        return None, "Hours worked must be above 0 and at most 24."
    if not work:
        return None, "Add what you did under Work done to log hours."
    return hours, None


def _already_added_today(session: Session, settings: Settings, employee: Employee, project_id: int,
                         subject: str, today: date) -> bool:
    zone = ZoneInfo(settings.timezone)
    start = datetime.combine(today, time.min, tzinfo=zone)
    rows = session.scalars(select(TaskCreation).where(
        TaskCreation.employee_id == employee.id, TaskCreation.project_id == project_id,
        TaskCreation.created_at >= start, TaskCreation.created_at < start + timedelta(days=1)))
    wanted = " ".join(subject.split()).casefold()
    return any(" ".join(r.subject.split()).casefold() == wanted for r in rows)


# One add-a-task at a time per person, so a double click on Create cannot make the task twice: the second click
# waits, then finds the first one's record. The bot runs as one process, so a lock in memory is enough.
_CREATE_LOCKS: "WeakValueDictionary[int, asyncio.Lock]" = WeakValueDictionary()


async def _create_task(values: dict[str, str], session: Session, op_client: Any, settings: Settings,
                       employee: Employee, today: date, now: datetime | None) -> tuple[bool, str, int | None]:
    """Create the task described on the Add a task card, assigned to the employee, starting and due today.

    Returns (ok, note, new task ID). Nothing is trusted from the form except what was typed: the project must be
    one the employee belongs to (read from OpenProject now), the type must be one of the three offered and exist in
    that project, and OpenProject must accept the task in a validation-only check before anything is created. The
    task counts only when it can be read back. Hours, when given, are saved to today's DSR the usual way.
    """
    if not settings.create_tasks_enabled:
        return False, "Adding tasks from Chat is switched off.", None
    if not immediate_status_enabled(settings):
        return False, "Not added: changes to OpenProject are switched off here.", None
    user_id = employee.openproject_user_id
    if user_id is None:
        return False, "Not added: your OpenProject account is not linked.", None
    if not values["project"].isdigit():
        return False, "Choose a project first.", None
    project_id = int(values["project"])
    if values["type"] not in NEWTASK_TYPES:
        return False, "Choose a type: " + ", ".join(NEWTASK_TYPES) + ".", None
    title = " ".join(values["title"].split())
    if not title:
        return False, "Type a title for the task.", None
    if len(title) > 255:
        return False, f"The title is {len(title)} characters. OpenProject allows 255.", None
    try:
        due = date.fromisoformat(values.get("due") or "")
    except ValueError:
        return False, "Choose a due date. A task cannot be added without one.", None
    if due < today:
        return False, f"The due date cannot be before today ({today.isoformat()}).", None
    if due > date(2100, 12, 31):
        return False, "The due date must be before 2100.", None
    description = values["description"][:5000]
    hours, problem = _new_task_hours(values)
    if problem:
        return False, problem, None
    try:
        members = await _member_projects(op_client, employee)
        labels = dict(members)
        if project_id not in labels:
            if await _is_main_project(op_client, project_id):
                return False, "Not added: tasks are added in a sub-project, not in a main project. Choose one.", None
            return False, "Not added: you are not a member of that project.", None
        label = labels[project_id]
        if _already_added_today(session, settings, employee, project_id, title, today):
            return False, f'Not added: you already added "{title}" in {label} today.', None
        type_ids = {name.casefold(): type_id for type_id, name in await op_client.get_project_types(project_id)}
        type_id = type_ids.get(values["type"].casefold())
        if type_id is None:
            return False, f"Not added: {label} does not use the type {values['type']}.", None
        note_line = f"Added from Chat by {employee.name}."
        body_text = f"{description}\n\n{note_line}" if description else note_line
        problems = await op_client.validate_new_work_package(
            project_id, subject=title, type_id=type_id, assignee_id=user_id, start_date=today, due_date=due,
            description=body_text)
        if "assignee" in problems:
            return False, (f"Not added: OpenProject does not let you be assigned tasks in {label}. "
                           "Ask your project manager."), None
        if problems:
            return False, "Not added: OpenProject did not accept it (" + "; ".join(problems.values())[:200] + ").", None
        new_id = await op_client.create_work_package(
            project_id, subject=title, type_id=type_id, assignee_id=user_id, start_date=today, due_date=due,
            description=body_text)
    except Exception as exc:
        log.warning("adding a task failed: %s", type(exc).__name__)
        return False, f"Not added: OpenProject did not accept the task{_reason(exc)}.", None
    try:  # OpenProject shows the bot's account as the author, so keep our own record of who asked
        session.add(TaskCreation(employee_id=employee.id, work_package_id=new_id, project_id=project_id,
                                 project_name=label[:200], task_type=values["type"], subject=title,
                                 created_at=now or datetime.now(ZoneInfo(settings.timezone))))
        session.commit()
    except Exception:  # the task exists; the record must not turn that into an error
        session.rollback()
        log.exception("task #%s added by employee %s was not recorded", new_id, employee.id)
    lines = [f'✓ Added #{new_id} "{title}" in {label}. It is assigned to you, starts today and is due {due.strftime("%d %b")}.']
    try:
        after = await op_client.get_work_package(new_id, await op_client.get_statuses())
        if after is None or after.assignee_id != user_id:
            lines.append(f"I could not confirm #{new_id} in OpenProject. Please check it there.")
    except Exception:
        lines.append(f"I could not confirm #{new_id} in OpenProject. Please check it there.")
    if hours is not None:
        saved, problems_saving = apply_form_rows(
            session, employee=employee, today=today,
            changes=[TaskChange(new_id, hours=hours, work_done=values["work"])],
            allowed_status_ids=frozenset(settings.dsr_status_choices),
            go_live=settings.dsr_go_live_date, now=now or datetime.now())
        if saved:
            lines.append(f"✓ Saved {hours.normalize():f} h on #{new_id}.")
        else:
            lines.append(f"The task was added, but the hours were not saved: {'; '.join(problems_saving)}. "
                         "Type DSR to enter them.")
    return True, "\n".join(lines), new_id


async def _new_task_button(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                           employee: Employee, today: date, now: datetime | None) -> dict[str, Any]:
    """Create and Cancel on the Add a task card. A refusal keeps the card, filled in, with the reason above it.
    On success the new task's own DSR card opens in place (or a confirmation when that card is not available)."""
    params = common.get("parameters") or {}
    if params.get("dsr_date") != today.isoformat():
        return _text("This card is for a different day. Type NEWTASK to open it again.")
    from_dsr, action = params.get("from_dsr") == "1", params.get("do")
    if action == "cancel":
        if from_dsr:
            return {"actionResponse": {"type": "UPDATE_MESSAGE"},
                    **await dsr_card_for(session, op_client, settings, employee, today)}
        return closed_form("Cancelled. No task was added.")
    if action != "create":
        return _text("That action is not available.")
    values = new_task_inputs(common.get("formInputs") or {})
    lock = _CREATE_LOCKS.setdefault(employee.id, asyncio.Lock())
    async with lock:
        ok, note, new_id = await _create_task(values, session, op_client, settings, employee, today, now)
    if not ok:
        card = await _new_task_card_for(op_client, settings, employee, today, from_dsr=from_dsr, typed=values,
                                        note=note)
        return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card} if "cardsV2" in card else _text(note)
    if settings.dsr_form_style == "pages":
        listed = (await task_overview(op_client, employee, settings, today)).listed
        if any(t.work_package_id == new_id for t in listed):
            body = await _page_card(op_client, settings, employee, today, listed,
                                    prefill_for(session, employee, today), target_id=new_id, note=note)
            return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **body}
    return closed_form(note)


async def _save_page_task(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                          employee: Employee, today: date, now: datetime | None, wp_id: int, *, explicit: bool
                          ) -> tuple[bool, str]:
    """Save the one task on the card the person is looking at, with the same checks as the long DSR form.

    Returns (ok, note). ok False means something was refused and the person must stay on the card. Typed
    boxes are never dropped silently: a task with text but no hours is refused, not skipped.
    """
    params = common.get("parameters") or {}
    inputs = common.get("formInputs") or {}
    parsed = parse_dsr_form(inputs, frozenset(settings.dsr_status_choices))
    parsed.picked_dates = changed_picks(parsed.picked_dates, decode_shown_dates(params.get(SHOWN_DATES_PARAM)))
    entries = [e for e in parsed.entries if e.work_package_id == wp_id]
    picked = {k: v for k, v in parsed.picked_dates.items() if k == wp_id}
    if parsed.errors:
        return False, "Not saved: " + "; ".join(parsed.errors) + "."
    if not entries:
        typed = typed_values(inputs, wp_id)
        if any(typed[k] for k in ("work", "remaining", "remaining_hours", "percent", "remaining_percent",
                                  "proof", "status")):
            return False, ("Not saved: enter the hours worked to save this task. "
                           "Leave every box empty to skip it.")
        if not picked:
            return (not explicit), ("Nothing to save yet: enter the hours worked and the work done."
                                    if explicit else "")
    lines: list[str] = []
    ok = True
    if entries:
        changes = changed_rows(session, employee, today, [
            TaskChange(e.work_package_id, hours=e.hours, work_done=e.work_done, status_id=e.new_status_id,
                       remaining_work=e.remaining_work, remaining_hours=e.remaining_hours,
                       percent_complete=e.percent_complete, proof_link=e.proof_link)
            for e in entries])
        problems = await _validate_tasks(op_client, employee, [c.work_package_id for c in changes], today,
                                        TaskRules.from_settings(settings),
                                        due_picked=frozenset(k for k, v in picked.items() if v[1]))
        if problems:
            return False, "Not saved. " + "; ".join(problems)
        saved, problems = apply_form_rows(
            session, employee=employee, today=today, changes=changes,
            allowed_status_ids=frozenset(settings.dsr_status_choices),
            go_live=settings.dsr_go_live_date, now=now or datetime.now(),
        )
        if problems:
            return False, "Not saved: " + "; ".join(problems) + "."
        if saved:
            lines.append(f"✓ Saved #{wp_id}.")
            if immediate_status_enabled(settings):
                lines += await _push_now_for(session, op_client, settings, employee, today, wp_id,
                                             now or datetime.now())
        elif explicit:
            lines.append(f"#{wp_id} is already saved. Nothing changed.")
    for line in await apply_date_changes(op_client, settings, employee, picked):
        lines.append(line)
        if line.startswith("Dates not changed"):
            ok = False
    return ok, "\n".join(lines)


async def _opened_card(action: str, op_client: Any, settings: Settings, employee: Employee, today: date,
                       wp_id: int, note: str = "", typed: str = "") -> dict[str, Any]:
    """The card a task-card button opens: Add a task, the dates, or the list of people to give the task to."""
    if action == PAGE_NEWTASK:
        return await _new_task_card_for(op_client, settings, employee, today, from_dsr=True)
    task = _task_by_id(await task_overview(op_client, employee, settings, today), wp_id)
    if task is None:
        return _text(note or f"#{wp_id} is no longer on your list. Type DSR to open today's form.")
    if action == PAGE_DUE:
        return build_task_dates_card(employee_name=employee.name, dsr_date=today, task=task,
                                     openproject_url=settings.openproject_base_url, typed=typed,
                                     note=UNSAVED_NOTE if typed else None)
    people = await _assignees_for(op_client, settings, employee, wp_id)
    if not people:
        return _text(note or f"No one else can be assigned #{wp_id} in OpenProject.")
    return build_task_reassign_card(employee_name=employee.name, dsr_date=today, task=task, people=people,
                                    openproject_url=settings.openproject_base_url, note=note or None)


async def _dsr_page(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                    employee: Employee, today: date, now: datetime | None) -> dict[str, Any]:
    """A button on a one-task DSR card: Save, Next, Back, Finish, or open a task (from the summary).

    Save, Next, Back and Finish store the task on the card first. If that is refused, the person stays on the
    card with the typed values and the reason. The card is replaced in place, so no new message is posted."""
    params = common.get("parameters") or {}
    if params.get("dsr_date") != today.isoformat():
        return _text("This form is for a different day. Type DSR to open today's form.")
    raw_task = str(params.get("task") or "")
    action = params.get("do")
    if not raw_task.isdigit() or action not in PAGE_ACTIONS:
        return _text("That action is not available.")
    wp_id = int(raw_task)
    if action in (PAGE_NEWTASK, PAGE_DUE, PAGE_PICK):
        # + Add task, Due date and Reassign open their own card in place of this one. What was typed here is
        # stored first, as Next does; if that is refused, the person stays on the task with the reason.
        saved_ok, saved_note = await _save_page_task(common, session, op_client, settings, employee, today, now,
                                                     wp_id, explicit=False)
        # Due date opens even when the hours were refused for want of one: a task with no due date refuses hours until this
        # very card sets one. What was typed travels with the card and is put back in the boxes afterwards.
        typed_json = ""
        if action == PAGE_DUE and NO_DUE_DATE in saved_note:
            typed_json = encode_typed(typed_values(common.get("formInputs") or {}, wp_id))
        if saved_ok or typed_json:
            card = await _opened_card(action, op_client, settings, employee, today, wp_id, typed=typed_json)
            return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card} if "cardsV2" in card else card
        listed = (await task_overview(op_client, employee, settings, today)).listed
        body = await _page_card(op_client, settings, employee, today, listed, prefill_for(session, employee, today),
                                target_id=wp_id, note=saved_note, note_ok=False,
                                typed=typed_values(common.get("formInputs") or {}, wp_id))
        return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **body}
    note, ok = "", True
    position = 0
    if action == PAGE_REASSIGN:  # only this button gives a task away; the typed boxes are not saved
        before = [t.work_package_id for t in (await task_overview(op_client, employee, settings, today)).listed]
        position = before.index(wp_id) if wp_id in before else 0
        ok, note = await _reassign_task(common, session, op_client, settings, employee, today, wp_id)
        if not ok:  # stay on the Reassign card, with the reason above it
            card = await _opened_card(PAGE_PICK, op_client, settings, employee, today, wp_id, note)
            return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card} if "cardsV2" in card else card
    elif action != PAGE_OPEN:
        ok, note = await _save_page_task(common, session, op_client, settings, employee, today, now, wp_id,
                                         explicit=action == PAGE_SAVE)
    listed = (await task_overview(op_client, employee, settings, today)).listed
    prefill = prefill_for(session, employee, today)
    ids = [t.work_package_id for t in listed]
    target: int | None = wp_id
    summary = False
    if action == PAGE_REASSIGN and ok:  # the task has left the list: show the one that took its place
        summary = not ids
        target = ids[min(position, len(ids) - 1)] if ids else None
    elif wp_id not in ids:  # closed or reassigned since the card was shown: go to the first task not reported
        target = None
        note = (note + "\n" if note else "") + f"#{wp_id} is no longer on your list."
    elif ok and action == PAGE_NEXT:
        index = ids.index(wp_id) + 1
        summary, target = index >= len(ids), (ids[index] if index < len(ids) else None)
    elif ok and action == PAGE_BACK:
        target = ids[max(ids.index(wp_id) - 1, 0)]
    elif ok and action == PAGE_FINISH:
        summary, target = True, None
    if action == PAGE_DATES and ok and not note:
        note = "No date was changed."
    typed = (typed_values(common.get("formInputs") or {}, wp_id)
             if not ok and target == wp_id and action not in (PAGE_DATES, PAGE_REASSIGN) else None)
    if action in (PAGE_DATES, PAGE_OPEN) and target == wp_id:
        typed = decode_typed(params.get(TYPED_PARAM))  # back from the Due date card: refill the boxes
        if typed is not None:
            note = (note + "\n" if note else "") + UNSAVED_NOTE
    if summary:
        body = _summary_card(employee, today, listed, prefill, note or None, can_add_task=_can_add_tasks(settings))
    else:
        body = await _page_card(op_client, settings, employee, today, listed, prefill, target_id=target,
                                note=note or None, note_ok=ok, typed=typed)
    return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **body}


async def preview_text_for(session: Session, op_client: Any, employee: Employee, today: date) -> str:
    """Where today's saved entries would be routed. Reads only; nothing is sent or written."""
    submission = session.scalar(select(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id,
        DsrSubmission.dsr_date == today,
        DsrSubmission.is_current.is_(True),
    ))
    if submission is None:
        return f"No entries saved for {today.isoformat()} yet."
    entries = session.scalars(select(DsrEntry).where(DsrEntry.submission_id == submission.id)
                              .order_by(DsrEntry.id)).all()
    statuses = await op_client.get_statuses()
    lines: list[PreviewLine] = []
    for entry in entries:
        detail = await op_client.get_work_package(entry.work_package_id, statuses)
        if detail is None:
            lines.append(PreviewLine(entry.work_package_id, None, entry.hours_spent, entry.work_done,
                                     note="work package not visible in OpenProject"))
        else:
            lines.append(PreviewLine(entry.work_package_id, detail.project_id,
                                     entry.hours_spent, entry.work_done))
    projects = await load_projects(op_client)
    project_spaces, labels = resolve_project_spaces(session, projects, {line.project_id for line in lines})
    return build_preview_text(
        dsr_date=today, lines=lines,
        roles_by_project=roles_by_project(session, employee.id),
        routes=load_routes(session),
        project_spaces=project_spaces, labels=labels,
    )


def immediate_status_enabled(settings: Settings) -> bool:
    """A STATUS change goes to OpenProject at once only when live writes are on (not dry run)."""
    return settings.allow_external_writes and not settings.dry_run


async def _push_now_for(session: Session, op_client: Any, settings: Settings, employee: Employee,
                        today: date, work_package_id: int, now: datetime) -> list[str]:
    """Send today's saved entry for one task to OpenProject now: the time entry (hours, with the description as
    its comment), the status and % Complete. One reply line per thing that went out or needs attention; [] when
    nothing is waiting. What cannot go yet stays queued and the scheduled sync keeps trying."""
    entry = session.scalar(select(DsrEntry).join(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id,
        DsrSubmission.dsr_date == today,
        DsrSubmission.is_current.is_(True),
        DsrEntry.work_package_id == work_package_id,
    ))
    if entry is None:
        return []
    # Keep what was saved before anything is sent. If a later step fails, the records are still there, with the
    # markers that stop the hours being sent a second time.
    session.commit()
    statuses = await op_client.get_statuses()
    results = await push_entry_now(
        session, entry=entry, client=op_client, statuses=statuses,
        status_choices=frozenset(settings.dsr_status_choices),
        time_activity_id=settings.openproject_time_activity_id,
        completed_status_ids=frozenset(settings.completed_status_ids), now=now,
    )
    task = f"#{work_package_id}"
    lines: list[str] = []
    for result in results:
        line = _result_line(result, task, statuses, entry)
        if line:
            lines.append(line)
    return lines


def _result_line(result: Any, task: str, statuses: dict[int, Any], entry: DsrEntry) -> str | None:
    kind = result.target
    if kind == "openproject_status":
        if result.action in ("updated", "reused"):
            name = statuses[entry.new_status_id].name if entry.new_status_id in statuses else entry.new_status_id
            return f"Updated in OpenProject: {task} is now {name}."
        if result.action == "retry_wait":
            return f"Saved. OpenProject was unavailable, so the status of {task} will be retried automatically."
        if result.action == "needs_review":
            return f"Saved, but the status of {task} needs review in OpenProject: {result.detail}"
        if result.action == "failed_permanent":
            return f"Saved, but OpenProject did not accept the status for {task}: {result.detail}"
        return f"Saved. Status for {task}: {result.action}."
    if kind == "openproject_time":
        if result.action in ("posted", "reused"):
            return f"Updated in OpenProject: {task} time logged with your description."
        if result.action == "retry_wait":
            return f"Saved. OpenProject was unavailable, so the hours for {task} will be retried automatically."
        if result.action in ("needs_review", "failed_permanent"):
            return f"Saved, but the hours for {task} need review before they reach OpenProject: {result.detail}"
        return None
    if kind == "openproject_comment":
        if result.action in ("posted", "reused"):
            return f"Updated in OpenProject: proof link added to the comments of {task}."
        if result.action == "retry_wait":
            return f"Saved. OpenProject was unavailable, so the proof link for {task} will be retried automatically."
        if result.action in ("needs_review", "failed_permanent"):
            return f"Saved, but the proof link for {task} did not reach OpenProject: {result.detail}"
        return None
    if kind == "openproject_progress":
        if result.action == "updated":
            return f"Updated in OpenProject: {task} progress."
        if result.action == "retry_wait":
            return None  # waiting for the time entry or the status; the scheduled sync finishes it
        if result.action in ("needs_review", "failed_permanent"):
            return f"Saved, but the progress of {task} needs review in OpenProject: {result.detail}"
    return None


async def apply_date_changes(op_client: Any, settings: Settings, employee: Employee,
                             picked: dict[int, tuple[date | None, date | None]]) -> list[str]:
    """Send the start and end dates people picked to OpenProject; one reply line per task that changed.

    `picked` maps a task to (start, end), each None when its picker was empty. A date equal to the task's
    current one is not a change and says nothing. Each task is checked first: visible, open and assigned to
    this person, and the end date may not be before the start date. Nothing is sent unless live writes are
    on. One task failing does not stop the others.
    """
    lines: list[str] = []
    if not picked:
        return lines
    statuses = await op_client.get_statuses()
    for wp_id, (new_start, new_due) in sorted(picked.items()):
        task = f"#{wp_id}"
        try:
            detail = await op_client.get_work_package(wp_id, statuses)
            if detail is None:
                lines.append(f"Dates not changed: {task} is not visible in OpenProject.")
                continue
            start = new_start if new_start is not None and new_start != detail.start_date else None
            due = new_due if new_due is not None and new_due != detail.due_date else None
            if start is None and due is None:
                continue
            effective = (start or detail.start_date, due or detail.due_date)
            if detail.assignee_id != employee.openproject_user_id:
                lines.append(f"Dates not changed: {task} is not assigned to you.")
            elif detail.status_is_closed:
                lines.append(f"Dates not changed: {task} is closed.")
            elif effective[0] is not None and effective[1] is not None and effective[1] < effective[0]:
                lines.append(f"Dates not changed: {task} would end on {_day(effective[1])}, before it starts on "
                             f"{_day(effective[0])}.")
            elif not immediate_status_enabled(settings):
                lines.append(f"Dates not changed: {task} - changes to OpenProject are switched off here.")
            elif detail.lock_version is None:
                lines.append(f"Dates not changed: {task} could not be read from OpenProject. Try again.")
            else:
                await op_client.update_work_package_dates(wp_id, lock_version=detail.lock_version,
                                                          start_date=start, due_date=due)
                parts = []
                for label, new, old in (("start", start, detail.start_date), ("due", due, detail.due_date)):
                    if new is not None:
                        parts.append(f"{label} date changed from {_day(old)} to {_day(new)}" if old
                                     else f"{label} date set to {_day(new)}")
                lines.append(f"Updated in OpenProject: {task} " + " and ".join(parts) + ".")
        except Exception as exc:  # one task must not stop the others
            log.warning("date change failed for #%s: %s", wp_id, type(exc).__name__)
            lines.append(f"Dates not changed: OpenProject did not accept the change for {task}{_reason(exc)}.")
    return lines


async def _set_dates(common: dict[str, Any], op_client: Any, settings: Settings, employee: Employee,
                     today: date) -> dict[str, Any]:
    """The Set button. On a DSR card the answer is a message. On the DUE [task] card (view=card) that card is
    replaced in place with the task's new dates and the result above them."""
    reply = await _set_dates_text(common, op_client, settings, employee)
    params = common.get("parameters") or {}
    if params.get("view") != "card" or not str(params.get("task") or "").isdigit():
        return reply
    text = reply.get("text", "")
    overview = await task_overview(op_client, employee, settings, today)
    task = _task_by_id(overview, int(params["task"]))
    if task is None:  # closed or reassigned meanwhile: the card has nothing left to change
        return closed_form(text)
    card = build_due_card(employee_name=employee.name, task=task, openproject_url=settings.openproject_base_url,
                          note=text, note_ok=text.startswith("Updated in OpenProject"))
    return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **card}


async def _set_dates_text(common: dict[str, Any], op_client: Any, settings: Settings, employee: Employee
                          ) -> dict[str, Any]:
    """Send one task's picked dates to OpenProject now and say what happened.

    The form stays open and nothing else on it is read or saved. Only this task's two pickers count.
    """
    raw_task = str((common.get("parameters") or {}).get("task") or "")
    if not raw_task.isdigit():
        return _text("That action is not available.")
    wp_id = int(raw_task)
    inputs = common.get("formInputs") or {}
    picks: list[date | None] = []
    for label, name in (("start", start_field(wp_id)), ("end", due_field(wp_id))):
        try:
            picked = date_from_inputs(inputs, name)
        except ValueError:
            return _text(f"The {label} date is not a valid date. Pick it again.")
        if picked is not None and not date(2000, 1, 1) <= picked <= date(2100, 12, 31):
            return _text(f"The {label} date must be between 2000 and 2100.")
        picks.append(picked)
    if not any(picks):
        return _text(f"#{wp_id}: pick a start or end date first, then press Set.")
    picked = changed_picks({wp_id: (picks[0], picks[1])},
                           decode_shown_dates((common.get("parameters") or {}).get(SHOWN_DATES_PARAM)))
    if not picked:
        return _text(f"#{wp_id}: the dates are what the form showed. Pick a different date, then press Set.")
    lines = await apply_date_changes(op_client, settings, employee, picked)
    return _text("\n".join(lines) if lines else f"#{wp_id}: the dates are already what you picked. Nothing changed.")


def _reason(exc: Exception) -> str:
    """OpenProject's own message when it sent one (for example 'Finish date must be after start date')."""
    message = str(getattr(exc, "message", "") or "").strip()
    return f" ({message[:150]})" if message else ""


PRIVATE_ONLY_COMMANDS = frozenset({"TASKS", "DSR", "PREVIEW", "UPDATE", "STATUS", "REASSIGN", "DUE", "DATE",
                                   "DATES", "NEWTASK", "ADDTASK"})
SPACE_ADMIN_COMMANDS = frozenset({"LINK", "UNLINK", "ROUTE", "UNROUTE"})
SPACE_COMMANDS = SPACE_ADMIN_COMMANDS | {"LINKED"}


# Names the app has been shown as in Chat. Used only when Chat sends neither argumentText nor a mention.
BOT_MENTION_NAMES = ("InsightBot", "Daily Task Bot")


def message_text(event: dict[str, Any]) -> str:
    """The command text without the bot @mention.

    In a space the message must @mention the bot, and message.text then starts with
    "@InsightBot". Chat puts the text without the mention in message.argumentText.
    If argumentText is missing, the bot's mention is cut out using the message annotations,
    and failing that, a leading "@<bot name>" is removed.
    """
    message = event.get("message") or {}
    argument_text = message.get("argumentText")
    if isinstance(argument_text, str) and argument_text.strip():
        return argument_text.strip()
    raw = message.get("text") or ""
    for annotation in message.get("annotations") or []:
        user = (annotation.get("userMention") or {}).get("user") or {}
        if annotation.get("type") == "USER_MENTION" and user.get("type") == "BOT":
            try:
                start, length = int(annotation.get("startIndex") or 0), int(annotation.get("length") or 0)
            except (TypeError, ValueError):
                break
            # Indexes refer to the unstripped text, so cut before stripping.
            if 0 <= start and length > 0 and start + length <= len(raw):
                return (raw[:start] + raw[start + length:]).strip()
            break
    text = raw.strip()
    for name in BOT_MENTION_NAMES:
        mention = f"@{name}"
        if text.casefold().startswith(mention.casefold()):
            rest = text[len(mention):]
            if not rest or rest[0].isspace():  # "@InsightBot LINK", not "@InsightBotty"
                return rest.strip()
    return text


def is_private_chat(event: dict[str, Any]) -> bool:
    """True only for a direct message with the bot.

    Chat sends space.spaceType (current) and may also send the older space.type. If neither says
    "direct message", the event is treated as a space, so private commands are refused rather than
    showing someone's tasks to a whole space.
    """
    space = event.get("space") or {}
    if space.get("spaceType") == "DIRECT_MESSAGE" or space.get("type") in ("DM", "DIRECT_MESSAGE"):
        return True
    if space.get("singleUserBotDm") is True:
        return True
    if "spaceType" not in space and "type" not in space:
        log.warning("chat event has no space type; treating it as a space: %s", space.get("name"))
    return False


async def _handle_space_rules(event: dict[str, Any], *, session: Session, settings: Settings,
                              op_client: Any) -> dict[str, Any] | None:
    """Space linking and private-only commands. Returns a reply, or None to continue normally."""
    text = message_text(event)
    command = parse_command(text)
    first_word = text.split()[0].upper() if text else ""

    if is_private_chat(event):
        if first_word in SPACE_COMMANDS:
            return _text("LINK, UNLINK, ROUTE and UNROUTE work inside the client's Chat space, "
                         "not in a private chat.")
        return None

    # Inside a Chat space. Log the shape (never the message text) so space problems can be diagnosed.
    space = event.get("space") or {}
    log.info("space event: type=%s space=%s spaceType=%s user=%s command=%s",
             event.get("type"), space.get("name"), space.get("spaceType") or space.get("type"),
             (event.get("user") or {}).get("name"), first_word if first_word in SPACE_COMMANDS
             or first_word in PRIVATE_ONLY_COMMANDS else "-")
    if first_word in SPACE_COMMANDS:
        space_id = space.get("name")
        if not space_id:
            return _text("I could not read this space's ID, so nothing was changed.")
        if first_word == "LINKED":  # anyone in the space may check
            return _text(describe_link(session, space_id=space_id))
        user = (event.get("user") or {}).get("name")
        if user not in set(settings.bot_admin_chat_user_ids):
            return _text("Only bot admins can link, unlink or route this space.")
        if command.error:
            return _text(command.error)
        if command.name == "LIST_PROJECTS":
            # A typed list reads OpenProject again, so a sub-project made a minute ago is on it. Previous and Next
            # buttons reuse the list already read, so the pages stay the same list.
            command = Command("LIST_PROJECTS", {**command.args, "refresh": True})
            body = await _project_list(command, session=session, op_client=op_client, space_id=space_id)
            return {**body, "privateMessageViewer": {"name": user}} if settings.private_project_lists else body
        return _text(await _run_space_admin(command, session=session, op_client=op_client,
                                            space_id=space_id, user=user))
    # The first word decides, not the parsed command: "update" or "status" typed without a task number does not
    # parse as a command, and must still be told to go private.
    if first_word in PRIVATE_ONLY_COMMANDS:
        return _text(f"Please message me privately to use {first_word}.")
    return {}  # other messages in a space get no reply


def _task_by_id(overview: TaskOverview, wp_id: int) -> CardTask | None:
    """A task by its OpenProject ID only (a card button already carries the ID, never a list position)."""
    return next((t for t in [*overview.listed, *overview.all_open] if t.work_package_id == wp_id), None)


def _task_by_number(overview: TaskOverview, number: int) -> CardTask | None:
    """A task by its OpenProject ID (any open task of the person, also one with no dates), or else by
    its position in the TASKS list."""
    for task in [*overview.listed, *overview.all_open]:
        if task.work_package_id == number:
            return task
    if 1 <= number <= len(overview.listed):
        return overview.listed[number - 1]
    return None


def _matches(projects: list[Any], query: str) -> list[Any]:
    """Exact-name matches, or the single project with that ID when the query is a number."""
    if query.strip().isdigit():
        project = find_by_id(projects, int(query))
        return [project] if project else []
    return find_by_name(projects, query)


async def _pick_project(command: Any, *, session: Session, op_client: Any, space_id: str, user: str) -> str:
    """LINK 3 or ROUTE 3: the project at that position in the list LINK or ROUTE shows."""
    word, number = command.args["for"], command.args["number"]
    items, heading, _marks = await _list_items(word, session=session, op_client=op_client, space_id=space_id,
                                               refresh=command.args["refresh"])
    if heading is None:
        return items
    matches, problem = pick_from_list(items, number, command=word)
    if problem:
        return problem
    if word == "LINK":
        return link_space(session, space_id=space_id, query=str(number), linked_by=user, matches=matches)
    return route_sub_project(session, space_id=space_id, query=str(number), routed_by=user, sub_projects=matches)


async def _run_space_admin(command: Any, *, session: Session, op_client: Any, space_id: str, user: str) -> str:
    """LINK, UNLINK, ROUTE and UNROUTE. The OpenProject project list is cached for ten seconds."""
    query, refresh = command.args.get("query", ""), command.args.get("refresh", False)
    if command.name == "UNLINK":
        return unlink_space(session, space_id=space_id)
    if command.name == "PICK_PROJECT":
        return await _pick_project(command, session=session, op_client=op_client, space_id=space_id, user=user)
    projects = await CATALOG.projects(op_client.list_projects, refresh=refresh)
    if command.name == "LINK":
        matches = _matches(projects, query)
        if not matches:  # not in the cached list: read OpenProject once more before saying no
            projects = await CATALOG.projects(op_client.list_projects, refresh=True)
            matches = _matches(projects, query)
        return link_space(session, space_id=space_id, query=query, linked_by=user, matches=matches)
    client = linked_client(session, space_id=space_id)
    if client is None:
        return "Link this space to a client first, with LINK [client name]."
    under_client = descendants(projects, client.openproject_project_id)
    if command.name == "ROUTE":
        matches = _matches(under_client, query)
        if not matches and not refresh:  # a sub-project made in the last hour: read OpenProject once more
            projects = await CATALOG.projects(op_client.list_projects, refresh=True)
            matches = _matches(descendants(projects, client.openproject_project_id), query)
        return route_sub_project(session, space_id=space_id, query=query, routed_by=user, sub_projects=matches)
    return unroute_sub_project(session, space_id=space_id, query=query, sub_projects=under_client)


def _text(message: str) -> dict[str, Any]:
    return {"text": message}


async def _project_list(command: Any, *, session: Session, op_client: Any, space_id: str) -> dict[str, Any]:
    """LINK or ROUTE with no name: the numbered list of projects to pick from.

    A list of one page is plain text. A longer list is a card with Previous and Next buttons.
    """
    word, page, refresh = command.args["for"], command.args["page"], command.args["refresh"]
    items, heading, marks = await _list_items(word, session=session, op_client=op_client, space_id=space_id,
                                              refresh=refresh)
    if heading is None:  # no client yet: items holds the reason
        return _text(items)
    lines, total = list_page(items, page, marks)
    if total <= 1 or not lines:  # one page, an empty list, or a page past the end: the plain text says which
        return _text(project_list_reply(items, command=word, page=page, heading=heading, marks=marks))
    return build_project_list_card(command=word, heading=heading, lines=lines, page=page, pages=total)


async def _project_list_click(event: dict[str, Any], *, session: Session, op_client: Any,
                              settings: Settings) -> dict[str, Any]:
    """Previous / Next under a LINK or ROUTE list: the same card, one page over. Admins only."""
    user = (event.get("user") or {}).get("name")
    space_id = (event.get("space") or {}).get("name")
    if user not in set(settings.bot_admin_chat_user_ids):
        return _text("Only bot admins can link, unlink or route this space.")
    params = (event.get("common") or {}).get("parameters") or {}
    word, page = params.get("for"), params.get("page", "")
    if word not in ("LINK", "ROUTE") or not page.isdigit() or not space_id:
        return _text("That action is not available.")
    body = await _project_list(Command("LIST_PROJECTS", {"for": word, "page": max(int(page), 1), "refresh": False}),
                               session=session, op_client=op_client, space_id=space_id)
    return {"actionResponse": {"type": "UPDATE_MESSAGE"}, **body}


async def _list_items(word: str, *, session: Session, op_client: Any, space_id: str, refresh: bool) -> Any:
    """(items, heading, marks) for the list, or (reason, None, None) when ROUTE has no client to list under.

    The same function builds the list for LINK 3 / ROUTE 3, so the number always counts the same list.
    """
    projects = await CATALOG.projects(op_client.list_projects, refresh=refresh)
    if word == "LINK":
        return (clients_to_list(projects),
                "Which project should this space be linked to? Reply with LINK and the number, for example LINK 2.",
                None)
    client = linked_client(session, space_id=space_id)
    if client is None:
        return "Link this space to a client first, with LINK [client name].", None, None
    items = sub_projects_to_list(projects, client.openproject_project_id)
    marks = route_marks(session, space_id=space_id, sub_projects=items)
    return (items, f"Sub-projects of {client.name}. Reply with ROUTE and the number, for example ROUTE 2.", marks)


NO_DUE_DATE = "has no due date"

# Forms already saved, by the Chat message that held the form, with the reply that replaced it. Chat lets a person
# click Save again while the first click is still being processed (it can take several seconds: the time entry, the
# status, the comment and the dates all go to OpenProject). Those later clicks arrive after the task was updated,
# so they would be checked against the new state and answered with new, irrelevant messages ("Nothing was
# recorded", "has no due date"). They get the same closing reply instead, which replaces the card again and adds
# no message. The bot runs as one process, so a dictionary in memory is enough.
_SAVED_FORMS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_MAX_SAVED_FORMS = 500


def _remember_saved_form(message_name: str | None, reply: dict[str, Any]) -> dict[str, Any]:
    if message_name:
        _SAVED_FORMS[message_name] = reply
        while len(_SAVED_FORMS) > _MAX_SAVED_FORMS:
            _SAVED_FORMS.popitem(last=False)
    return reply


async def _validate_tasks(op_client: Any, employee: Employee, work_package_ids: list[int], today: date,
                         rules: TaskRules | None = None, due_picked: frozenset[int] = frozenset()) -> list[str]:
    """Why hours cannot be saved on these tasks, one text per problem. `due_picked` lists tasks whose due date
    is being set in the same request, which counts as having one."""
    rules = rules or TaskRules()
    statuses = await op_client.get_statuses()
    problems: list[str] = []
    for wp_id in work_package_ids:
        detail = await op_client.get_work_package(wp_id, statuses)
        if detail is None:
            problems.append(f"#{wp_id} is not visible in OpenProject")
        elif detail.status_is_closed:
            problems.append(f"#{wp_id} is closed")
        elif detail.assignee_id != employee.openproject_user_id:
            problems.append(f"#{wp_id} is not assigned to you")
        elif is_completed(detail, rules):
            problems.append(f"#{wp_id} is already completed")
        elif rules.require_due_date and detail.due_date is None and wp_id not in due_picked:
            problems.append(f"#{wp_id} {NO_DUE_DATE}. Set one first (the Due date button, or type "
                            f"DUE {wp_id}), then save the hours")
    return problems


async def _save_change(session: Session, op_client: Any, settings: Settings, employee: Employee,
                       today: date, change: TaskChange, now: datetime | None) -> str:
    """Save one task change (UPDATE, STATUS or a confirmed free-text update) with the usual checks.

    A status change goes to OpenProject at once when live writes are on.
    """
    message = apply_task_change(
        session, employee=employee, today=today, change=change,
        allowed_status_ids=frozenset(settings.dsr_status_choices),
        go_live=settings.dsr_go_live_date, now=now or datetime.now(),
    )
    if message.startswith("Saved task #") and immediate_status_enabled(settings):
        lines = await _push_now_for(session, op_client, settings, employee, today,
                                    change.work_package_id, now or datetime.now())
        if lines:
            return f"Saved task #{change.work_package_id}.\n" + "\n".join(lines)
    return message


NOT_UNDERSTOOD = ("Sorry, I could not tell which of your tasks you meant. Mention the task number "
                  "(for example 2232 completed), or type TASKS to see your list.")


async def _free_text_reply(text: str, interpreter: Any, op_client: Any, settings: Settings,
                           employee: Employee, today: date) -> dict[str, Any] | None:
    """A pre-filled check-and-save form, or a short 'not understood' reply. None = use the help text."""
    overview = await task_overview(op_client, employee, settings, today)
    if not overview.all_open:
        return None
    choices = await status_choices_for(op_client, settings)
    proposal = await interpreter.interpret(text, overview.all_open, choices)
    if proposal is None:
        return None  # the AI failed: the normal help text is shown
    if proposal.task is None or not proposal.has_change:
        return _text(f"{NOT_UNDERSTOOD}\n\n{HELP_TEXT}")
    return build_update_card(task=proposal.task, dsr_date=today, hours=proposal.hours,
                             work_done=proposal.work_done, status_id=proposal.status_id,
                             requested_status=proposal.requested_status, status_choices=choices)


async def _confirm_update(common: dict[str, Any], session: Session, op_client: Any, settings: Settings,
                          employee: Employee, today: date, now: datetime | None) -> dict[str, Any]:
    """Save or cancel a check-and-save form. Every value is checked again here."""
    params = common.get("parameters") or {}
    if common.get("invokedFunction") == CANCEL_UPDATE_FUNCTION:
        return closed_form("Cancelled. Nothing was saved.")
    if params.get("dsr_date") != today.isoformat():
        return _text("This form is for a different day. Send the update again.")
    raw_task = str(params.get("task") or "")
    if not raw_task.isdigit():
        return _text("That action is not available.")
    wp_id = int(raw_task)
    parsed = parse_update_form(common.get("formInputs") or {}, wp_id, frozenset(settings.dsr_status_choices))
    if parsed.errors:
        return _text("Nothing was saved: " + "; ".join(parsed.errors) + ".")
    if parsed.hours is None and parsed.work_done is None and parsed.status_id is None:
        return _text("Nothing was saved: there was nothing to change.")
    problems = await _validate_tasks(op_client, employee, [wp_id], today, TaskRules.from_settings(settings))
    if problems:
        return _text("Nothing was saved. " + "; ".join(problems))
    change = TaskChange(wp_id, hours=parsed.hours, work_done=parsed.work_done, status_id=parsed.status_id)
    message = await _save_change(session, op_client, settings, employee, today, change, now)
    if message.startswith("Saved task #"):
        return closed_form(message)
    return _text(message)


async def _clock_reply(event: dict[str, Any], *, session: Session, op_client: Any, settings: Settings,
                       employee: Employee, today: date, time_text: str | None) -> dict[str, Any]:
    """CLOCK HH:MM: show what the bot would send at that time. Bot admins in a private chat only."""
    if not settings.time_simulator_enabled:
        return _text("The time simulator is turned off on this server.")
    if not is_private_chat(event):
        return _text("Please message me privately to use CLOCK.")
    user = (event.get("user") or {}).get("name")
    if user not in set(settings.bot_admin_chat_user_ids):
        return _text("Only bot admins can use CLOCK.")
    if time_text is None:
        return _text("Use: CLOCK HH:MM, for example CLOCK 09:30 or CLOCK 20:30 (24-hour, IST).")
    from daily_task_bot.services.time_simulator import simulate_at  # lazy: avoids a circular import
    at = datetime.strptime(time_text, "%H:%M").time()
    return _text(await simulate_at(session, op_client, settings, employee, at, today))


async def handle_chat_event(
    event: dict[str, Any],
    *,
    session: Session,
    op_client: Any,
    settings: Settings,
    now: datetime | None = None,
    interpreter: Any | None = None,
) -> dict[str, Any]:
    """Return the Chat response body. The caller commits the session on success.

    interpreter (services/free_text.py) reads messages that are not a valid command, in private
    chats, when DTB_FREE_TEXT_UPDATES is on. It only proposes; the person saves.
    """
    kind = event.get("type")
    today = local_today(settings, now)

    if kind == "ADDED_TO_SPACE":
        if not is_private_chat(event):
            # Added by @mentioning the app with a command (e.g. "@Daily Task Bot LINK GPL"):
            # answer the command, not only the greeting.
            text = message_text(event)
            if text and text.split()[0].upper() in SPACE_COMMANDS:
                return await _handle_space_rules(event, session=session, settings=settings,
                                                 op_client=op_client) or {}
            return _text("Hi! I post updates here once this space is linked to a client. "
                         f"Ask a bot admin to type @{settings.bot_name} LINK [client] here. "
                         "For your own tasks and DSR, message me privately.")
        return _text("Hi! I send your daily task summary and collect your daily status report here. "
                     "Type DSR to open today's form.")

    if kind == "MESSAGE":
        chat_reply = await _handle_space_rules(event, session=session, settings=settings,
                                               op_client=op_client)
        if chat_reply is not None:
            return chat_reply

    if kind == "CARD_CLICKED" and (event.get("common") or {}).get("invokedFunction") == LIST_PAGE_FUNCTION:
        return await _project_list_click(event, session=session, op_client=op_client, settings=settings)

    employee = find_employee(session, event)
    if employee is not None and not is_pilot(settings, employee):
        log.info("chat user not in pilot list: %s (%s)", employee.chat_user_id, employee.email)
        return _text("The DSR bot is not enabled for your account yet.")
    if employee is None:
        user = event.get("user") or {}
        log.info("chat user not linked: %s (%s)", user.get("name"), user.get("email"))
        return _text("Your Chat account is not linked to a task profile. Please contact your administrator.")

    if kind == "MESSAGE":
        text = message_text(event)
        command = parse_command(text)
        if command.name == "CLOCK":
            return await _clock_reply(event, session=session, op_client=op_client, settings=settings,
                                      employee=employee, today=today, time_text=command.args.get("time"))
        if (command.error and interpreter is not None and settings.free_text_updates
                and command.name in ("HELP", "ERROR") and is_private_chat(event)
                and text.split()[0].upper() not in SPACE_COMMANDS):
            reply = await _free_text_reply(text, interpreter, op_client, settings, employee, today)
            if reply is not None:
                return reply
        if command.error:
            return _text(f"{command.error}\n\n{HELP_TEXT}")
        if command.name == "DSR":
            return await dsr_card_for(session, op_client, settings, employee, today)
        if command.name == "HELP":
            return _text(HELP_TEXT)
        if command.name == "PREVIEW":
            return _text(await preview_text_for(session, op_client, employee, today))
        if command.name == "NEWTASK":
            title = command.args.get("title", "")
            return await _new_task_card_for(op_client, settings, employee, today, from_dsr=False,
                                            typed={"title": title} if title else None)
        if command.name == "TASKS":
            overview = await task_overview(op_client, employee, settings, today)
            return _text(tasks_text(overview.listed, today, settings.task_window_days))
        overview = await task_overview(op_client, employee, settings, today)
        if command.name in ("REASSIGN", "DUE"):  # one small card for one thing, never the DSR form
            chosen = _task_by_number(overview, command.args["task"])
            if chosen is None:
                return _text("That task is not one of your open tasks. Type TASKS to see the numbers.")
            if command.name == "DUE":
                return build_due_card(employee_name=employee.name, task=chosen,
                                      openproject_url=settings.openproject_base_url)
            return await _reassign_card_for(op_client, settings, employee, chosen)
        if command.name == "UPDATE_FORM":
            chosen = _task_by_number(overview, command.args["task"])
            if chosen is None:
                return _text("That task is not one of your open tasks. Type TASKS to see the numbers.")
            chosen = (await with_allowed_statuses(op_client, [chosen]))[0]
            return build_task_form_card(
                employee_name=employee.name, dsr_date=today, task=chosen,
                status_choices=await status_choices_for(op_client, settings),
                saved=prefill_for(session, employee, today).get(chosen.work_package_id),
                openproject_url=settings.openproject_base_url,
            )
        if command.name in ("UPDATE", "STATUS"):
            chosen = _task_by_number(overview, command.args["task"])
            if chosen is None:
                return _text("That task is not one of your open tasks. Type TASKS to see the numbers.")
            wp_id = chosen.work_package_id
            if command.name == "UPDATE":
                if settings.require_due_date and chosen.due_date is None:
                    return _text(f"Not saved: #{wp_id} has no due date. Set one first (type DUE {wp_id}), "
                                 "then send the hours again.")
                change = TaskChange(wp_id, hours=command.args["hours"], work_done=command.args["work"])
            else:
                change = TaskChange(wp_id, status_id=command.args["status_id"])
            return _text(await _save_change(session, op_client, settings, employee, today, change, now))
        return _text(HELP_TEXT)

    if kind == "CARD_CLICKED":
        common = event.get("common") or {}
        if common.get("invokedFunction") in (CONFIRM_UPDATE_FUNCTION, CANCEL_UPDATE_FUNCTION):
            return await _confirm_update(common, session, op_client, settings, employee, today, now)
        if common.get("invokedFunction") == SET_DATES_FUNCTION:
            return await _set_dates(common, op_client, settings, employee, today)
        if common.get("invokedFunction") == PAGE_FUNCTION:
            return await _dsr_page(common, session, op_client, settings, employee, today, now)
        if common.get("invokedFunction") == REASSIGN_FUNCTION:
            return await _reassign_button(common, session, op_client, settings, employee, today)
        if common.get("invokedFunction") == NEWTASK_FUNCTION:
            return await _new_task_button(common, session, op_client, settings, employee, today, now)
        if common.get("invokedFunction") != SUBMIT_FUNCTION:
            return _text("That action is not available.")
        params = common.get("parameters") or {}
        message_name = (event.get("message") or {}).get("name")
        if message_name and message_name in _SAVED_FORMS:  # a second click on a form that was already saved
            return _SAVED_FORMS[message_name]
        if params.get("dsr_date") != today.isoformat():
            return _text("This form is for a different day. Type DSR to open today's form.")
        parsed = parse_dsr_form(common.get("formInputs") or {}, frozenset(settings.dsr_status_choices))
        # Only dates changed on the form: the pickers open with the task's dates at the time the form was built.
        parsed.picked_dates = changed_picks(parsed.picked_dates, decode_shown_dates(params.get(SHOWN_DATES_PARAM)))
        if parsed.errors:
            return _text("Please fix these and submit again: " + "; ".join(parsed.errors))
        if not parsed.entries:
            # A form with no hours may still carry a changed due date.
            due_lines = await apply_date_changes(op_client, settings, employee, parsed.picked_dates)
            if due_lines:
                return _remember_saved_form(message_name, closed_form("\n".join(due_lines)))
            return _text("The form is empty, so nothing was saved. Please fill it in: enter the hours and "
                         "work done for each task you worked on, then submit it. "
                         "Type DSR to open the form again.")
        changes = changed_rows(session, employee, today, [
            TaskChange(e.work_package_id, hours=e.hours, work_done=e.work_done,
                       status_id=e.new_status_id, remaining_work=e.remaining_work,
                       remaining_hours=e.remaining_hours, percent_complete=e.percent_complete,
                       proof_link=e.proof_link)
            for e in parsed.entries])
        # Only rows that change are checked: a row saved earlier today and left as it was must not
        # block the new rows, even if that task was closed or reassigned since.
        problems = await _validate_tasks(op_client, employee, [c.work_package_id for c in changes], today,
                                        TaskRules.from_settings(settings),
                                        due_picked=frozenset(k for k, v in parsed.picked_dates.items() if v[1]))
        if problems:
            return _text("Nothing was recorded. " + "; ".join(problems))
        saved, problems = apply_form_rows(
            session, employee=employee, today=today, changes=changes,
            allowed_status_ids=frozenset(settings.dsr_status_choices),
            go_live=settings.dsr_go_live_date, now=now or datetime.now(),
        )
        if saved:
            reply = f"Thanks {employee.name}. {len(saved)} task(s) recorded for {today.isoformat()}."
        elif not problems:
            reply = f"Nothing changed. Your report for {today.isoformat()} is already saved."
        else:
            reply = "Nothing was saved."
        if problems:
            reply += " Not saved: " + "; ".join(problems) + "."
        if immediate_status_enabled(settings):
            for wp_id in saved:
                for line in await _push_now_for(session, op_client, settings, employee, today, wp_id,
                                                now or datetime.now()):
                    reply += f"\n{line}"
        for line in await apply_date_changes(op_client, settings, employee, parsed.picked_dates):
            reply += f"\n{line}"
        # A single task updated by UPDATE [task] does not list the others: they are filled in later.
        single = bool(params.get(SINGLE_TASK_PARAM))
        blank = [] if single else await blank_tasks_for(session, op_client, settings, employee, today)
        if blank:
            listed = ", ".join(f"#{t.work_package_id} {t.subject}" for t in blank[:MAX_BLANK_LISTED])
            if len(blank) > MAX_BLANK_LISTED:
                listed += f" and {len(blank) - MAX_BLANK_LISTED} more"
            reply += f"\nNot filled in yet: {listed}. Type DSR to fill them in."
        # The form is done with: replace it, so it cannot be submitted again. Errors above keep it open.
        done = closed_form(reply)
        # A form where nothing could be saved is replaced too, but not remembered: the person may fix it and retry.
        return _remember_saved_form(message_name, done) if saved or not problems else done

    return _text("Sorry, I did not understand that.")
