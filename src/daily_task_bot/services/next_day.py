"""Next-day reminder plan: open assignments plus the employee's previous confirmed DSR.

Rules:
- The task list comes from the latest OpenProject assignments. Closed tasks are excluded.
- Tasks are grouped under their project title (for example GPL, or "GPL > Phase 2" for a sub-project).
  Under each project: Overdue, Due today, No due date. The tasks themselves carry no project label.
- The previous confirmed, current DSR is the most recent one dated before the run date.
- Each open task shows the remaining-work note from that DSR, if the task was in it.
- If the previous DSR chose a status and OpenProject shows a different one, the task is flagged.
- Nothing is written. Assignments are never changed.
"""

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.clients.openproject import ProjectRecord
from daily_task_bot.db.models import DsrEntry, DsrSubmission
from daily_task_bot.domain.chat_cards import project_heading
from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.services.project_catalog import client_and_sub


@dataclass(frozen=True)
class PreviousEntry:
    remaining_work: str | None
    chosen_status_id: int | None


@dataclass(frozen=True)
class PlanItem:
    work_package_id: int
    subject: str
    status_name: str
    remaining_note: str | None
    status_mismatch: str | None  # e.g. "DSR chose 'Test failed', OpenProject shows 'Tested'"
    client: str = "Other"
    sub_project: str | None = None
    due_date: date | None = None


@dataclass
class NextDayPlan:
    run_date: date
    previous_dsr_date: date | None
    items: list[PlanItem] = field(default_factory=list)
    no_previous_dsr: bool = False


def load_previous_entries(
    session: Session, employee_id: int, run_date: date
) -> tuple[date | None, dict[int, PreviousEntry]]:
    """The most recent confirmed, current DSR before run_date, keyed by work package."""
    submission = session.scalars(
        select(DsrSubmission)
        .where(
            DsrSubmission.employee_id == employee_id,
            DsrSubmission.dsr_date < run_date,
            DsrSubmission.status == "confirmed",
            DsrSubmission.is_current.is_(True),
        )
        .order_by(DsrSubmission.dsr_date.desc())
        .limit(1)
    ).first()
    if submission is None:
        return None, {}
    entries = session.scalars(
        select(DsrEntry).where(DsrEntry.submission_id == submission.id)
    ).all()
    return submission.dsr_date, {
        e.work_package_id: PreviousEntry(e.remaining_work, e.new_status_id) for e in entries
    }


def build_next_day_plan(
    *,
    run_date: date,
    open_assignments: list[WorkPackage],
    previous_dsr_date: date | None,
    previous_entries: dict[int, PreviousEntry],
    status_names: dict[int, str] | None = None,
    projects: list[ProjectRecord] | None = None,
) -> NextDayPlan:
    names = status_names or {}
    plan = NextDayPlan(run_date=run_date, previous_dsr_date=previous_dsr_date,
                       no_previous_dsr=previous_dsr_date is None)
    known = projects or []

    def order(w: WorkPackage) -> tuple:
        client, sub = client_and_sub(known, w.project_id, w.project_name)
        return (client.casefold(), (sub or "").casefold(), _section_index(w.due_date, run_date),
                w.due_date or date.max, w.id)

    for wp in sorted(open_assignments, key=order):
        if wp.status_is_closed:
            continue
        prev = previous_entries.get(wp.id)
        mismatch = None
        if prev and prev.chosen_status_id is not None:
            chosen = names.get(prev.chosen_status_id)
            if chosen and chosen != wp.status_name:
                mismatch = f"DSR chose '{chosen}', OpenProject shows '{wp.status_name}'"
        plan.items.append(PlanItem(
            work_package_id=wp.id,
            subject=wp.subject,
            status_name=wp.status_name,
            remaining_note=prev.remaining_work if prev else None,
            status_mismatch=mismatch,
            client=client_and_sub(known, wp.project_id, wp.project_name)[0],
            sub_project=client_and_sub(known, wp.project_id, wp.project_name)[1],
            due_date=wp.due_date,
        ))
    return plan


SECTIONS = ("Overdue", "Due today", "No due date")


def _section_index(due_date: date | None, run_date: date) -> int:
    """0 = overdue, 1 = due today, 2 = no due date."""
    if due_date is None:
        return 2
    return 0 if due_date < run_date else 1


def render_next_day_plan(plan: NextDayPlan, employee_name: str) -> str:
    lines = [f"Good morning {employee_name}, your tasks for {plan.run_date.isoformat()}."]
    if plan.no_previous_dsr:
        lines.append("No confirmed DSR found for the previous day.")
    lines.append("")
    if not plan.items:
        lines.append("No open tasks assigned to you.")
    projects: dict[str, list[PlanItem]] = {}
    for item in plan.items:
        projects.setdefault(project_heading(item.client, item.sub_project) or item.client, []).append(item)
    for heading, items in projects.items():
        lines.append(f"*{heading}*")
        for index, title in enumerate(SECTIONS):
            group = [i for i in items if _section_index(i.due_date, plan.run_date) == index]
            if not group:
                continue
            lines.append(f"{title}:")
            for item in group:
                lines.append(f"- #{item.work_package_id} {item.subject} ({item.status_name})")
                if item.remaining_note:
                    lines.append(f"  Remaining from last DSR: {item.remaining_note}")
                if item.status_mismatch:
                    lines.append(f"  Check status: {item.status_mismatch}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
