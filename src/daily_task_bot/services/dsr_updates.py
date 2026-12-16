"""Change one task in today's DSR from a chat command. Changes are saved and queued for sync.

Rules:
- The first change of the day creates today's submission and confirms it, so sync is queued.
- Later changes update the same task's entry. New tasks are added to the day's submission.
- A task whose time entry has already reached OpenProject can still be updated. OpenProject time
  entries are never edited or deleted by the bot, so more hours go out as a further time entry for the
  difference; a new status or remaining hours are sent again. Hours lower than what OpenProject already
  holds are refused, because the bot cannot lower logged time.
- The day's total hours may not exceed 24.
- Nothing is written to OpenProject or Jibble here. The scheduled sync does that.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, ExternalSyncRecord
from daily_task_bot.domain.sync_mapping import (
    COMMENT_TARGET,
    MAX_HOURS,
    MAX_PROOF_LENGTH,
    PROGRESS_TARGET,
    STATUS_TARGET,
    comment_fingerprint,
    openproject_comment_idempotency_key,
    openproject_time_idempotency_key,
    payload_hash,
    progress_fingerprint,
    status_change_payload,
)
from daily_task_bot.services.dsr import (
    MAX_REMAINING_HOURS,
    DsrConflictError,
    DsrValidationError,
    EntryInput,
    confirm_submission,
    create_draft,
)
from daily_task_bot.services.jibble_hour_sync import JIBBLE_TARGET
from daily_task_bot.services.openproject_time_sync import (
    TARGET,
    build_entry_payload,
    enqueue_for_submission,
)

BUSY_MESSAGE = ("Nothing was saved: that task is being sent to OpenProject right now. "
                "Try again in a minute.")
REOPEN_FROM = ("sent", "failed_permanent", "needs_review")


def lower_hours_message(already_sent: Decimal) -> str:
    hours = f"{already_sent.normalize():f}"
    return (f"Nothing was saved: OpenProject already has {hours} h logged on this task today, and the bot "
            f"cannot lower logged time. Enter {hours} h or more, or ask a manager to change the time entry "
            "in OpenProject.")


@dataclass(frozen=True)
class TaskChange:
    work_package_id: int
    hours: Decimal | None = None
    work_done: str | None = None
    status_id: int | None = None
    remaining_work: str | None = None
    remaining_hours: Decimal | None = None
    percent_complete: int | None = None
    proof_link: str | None = None


def _todays_submission(session: Session, employee: Employee, day: date) -> DsrSubmission | None:
    return session.scalar(select(DsrSubmission).where(
        DsrSubmission.employee_id == employee.id,
        DsrSubmission.dsr_date == day,
        DsrSubmission.is_current.is_(True),
    ))


def _records_for(session: Session, entry_id: int) -> list[ExternalSyncRecord]:
    return list(session.scalars(select(ExternalSyncRecord).where(ExternalSyncRecord.dsr_entry_id == entry_id)))


def _reopen(record: ExternalSyncRecord) -> None:
    """Send this record again: the entry changed after it was sent (or after it stopped). The external
    reference stays, so the sync still knows what it did before."""
    record.status = "pending"
    record.attempt_count = 0
    record.sent_at = None
    record.next_attempt_at = None
    record.locked_until = None
    record.locked_by = None
    record.last_error_class = None
    record.last_error = None


def _refresh_hashes(session: Session, submission: DsrSubmission, entry: DsrEntry) -> None:
    """Keep pending records' fingerprints in step with the entry, so the sync sends the new values."""
    for record in _records_for(session, entry.id):
        if record.status not in ("pending", "retry_wait"):
            continue
        if record.target == TARGET:
            record.payload_hash = payload_hash(build_entry_payload(
                entry, submission, hours=record.hours, revision=record.revision))
        elif record.target == STATUS_TARGET and entry.new_status_id is not None:
            record.payload_hash = payload_hash(status_change_payload(
                work_package_id=entry.work_package_id, status_id=entry.new_status_id))
        elif record.target == PROGRESS_TARGET:
            record.payload_hash = payload_hash(progress_fingerprint(entry))
        elif record.target == COMMENT_TARGET:
            record.payload_hash = payload_hash(comment_fingerprint(entry, record.revision))
        elif record.target == JIBBLE_TARGET:
            from daily_task_bot.domain.sync_mapping import jibble_fingerprint
            record.payload_hash = payload_hash(jibble_fingerprint(entry, submission))


def _sync_extra_hours(session: Session, employee: Employee, entry: DsrEntry,
                      time_records: list[ExternalSyncRecord], extra_hours: Decimal) -> bool:
    """Make the time records match the entry's hours. OpenProject already holds the sent ones and the bot
    never edits a time entry, so the difference goes out as one further time entry. Returns True when a
    further time entry is waiting to be sent."""
    waiting = [r for r in time_records if r.revision > 0 and r.status in ("pending", "retry_wait")]
    if extra_hours <= 0:
        for record in waiting:  # back to the hours OpenProject already has: nothing more to send
            session.delete(record)
        return False
    if waiting:
        waiting[0].hours = extra_hours
        for record in waiting[1:]:
            session.delete(record)
        return True
    revision = max(r.revision for r in time_records) + 1
    session.add(ExternalSyncRecord(
        dsr_entry_id=entry.id, employee_id=employee.id, target=TARGET, revision=revision, hours=extra_hours,
        idempotency_key=openproject_time_idempotency_key(entry.id, revision),
        payload_hash=payload_hash({"entry": entry.id, "revision": revision, "hours": str(extra_hours)}),
        status="pending"))
    return True


def _post_changed_link(session: Session, employee: Employee, entry: DsrEntry,
                       records: list[ExternalSyncRecord]) -> None:
    """The proof link changed after an earlier one was handled. A comment already on the task is never edited, so
    the new link goes out as a further comment. A comment still waiting just picks up the new link."""
    comments = [r for r in records if r.target == COMMENT_TARGET]
    if any(r.status in ("pending", "retry_wait") for r in comments):
        return
    latest = max(comments, key=lambda r: r.revision, default=None)
    if latest is not None and latest.status in REOPEN_FROM and latest.status != "sent":
        _reopen(latest)
        return
    revision = 0 if latest is None else latest.revision + 1
    session.add(ExternalSyncRecord(
        dsr_entry_id=entry.id, employee_id=employee.id, target=COMMENT_TARGET, revision=revision,
        idempotency_key=openproject_comment_idempotency_key(entry.id, revision),
        payload_hash=payload_hash(comment_fingerprint(entry, revision)), status="pending"))


def apply_task_change(
    session: Session,
    *,
    employee: Employee,
    today: date,
    change: TaskChange,
    allowed_status_ids: frozenset[int],
    go_live: date | None,
    now: datetime,
) -> str:
    """Apply one change. Returns the message to show the employee. The caller commits."""
    if change.hours is not None and not Decimal("0") < change.hours <= MAX_HOURS:
        return f"Nothing was saved: hours must be above 0 and at most {MAX_HOURS}."
    if change.status_id is not None and change.status_id not in allowed_status_ids:
        return "That status is not on the approved list. Use a status number from the approved choices."
    if change.remaining_hours is not None and not Decimal("0") <= change.remaining_hours <= MAX_REMAINING_HOURS:
        return f"Nothing was saved: remaining hours must be between 0 and {MAX_REMAINING_HOURS}."
    if change.percent_complete is not None and not 0 <= change.percent_complete <= 100:
        return "Nothing was saved: completed percent must be between 0 and 100."
    if change.proof_link is not None and len(change.proof_link.strip()) > MAX_PROOF_LENGTH:
        return f"Nothing was saved: the proof link is too long (at most {MAX_PROOF_LENGTH} characters)."

    submission = _todays_submission(session, employee, today)
    if submission is None:
        if change.hours is None or change.work_done is None:
            return "Record hours and work first with UPDATE [task] [hours] [work done]."
        try:
            submission = create_draft(
                session, employee_id=employee.id, dsr_date=today,
                entries=[EntryInput(change.work_package_id, change.hours, change.work_done,
                                    change.remaining_work, change.status_id, change.remaining_hours,
                                    change.percent_complete, change.proof_link)],
                allowed_status_ids=allowed_status_ids,
            )
            confirm_submission(session, submission.id, now=now, go_live=go_live)
        except (DsrValidationError, DsrConflictError) as exc:
            return f"Nothing was saved: {exc}"
        return f"Saved task #{change.work_package_id} for {today.isoformat()}. It will sync within a few minutes."

    entry = next((e for e in submission.entries if e.work_package_id == change.work_package_id), None)
    records = _records_for(session, entry.id) if entry is not None else []
    if any(r.status == "in_progress" for r in records):
        return BUSY_MESSAGE
    time_records = [r for r in records if r.target == TARGET]
    sent_time = [r for r in time_records if r.status == "sent"]
    # What OpenProject already holds for this entry. A record from before revisions has no hours of its own:
    # the entry was locked after it was sent, so the entry's hours are what it posted.
    sent_hours = sum((r.hours if r.hours is not None else entry.hours_spent for r in sent_time), Decimal("0"))
    if sent_time and change.hours is not None and change.hours < sent_hours:
        return lower_hours_message(sent_hours)
    extra_hours = Decimal("0")
    topped_up = False

    if change.hours is not None:
        others = sum((e.hours_spent for e in submission.entries
                      if e.work_package_id != change.work_package_id), Decimal("0"))
        if others + change.hours > MAX_HOURS:
            return f"Nothing was saved: the day's total would be more than {MAX_HOURS} hours."

    if entry is None:
        if change.hours is None or change.work_done is None:
            return "Record hours and work for this task first with UPDATE [task] [hours] [work done]."
        entry = DsrEntry(submission_id=submission.id, work_package_id=change.work_package_id,
                         hours_spent=change.hours, work_done=change.work_done,
                         remaining_work=change.remaining_work, new_status_id=change.status_id,
                         remaining_hours=change.remaining_hours, percent_complete=change.percent_complete,
                         proof_link=(change.proof_link or "").strip() or None)
        session.add(entry)
        session.flush()
        submission.entries.append(entry)
    else:
        status_changed = change.status_id is not None and change.status_id != entry.new_status_id
        remaining_changed = (change.remaining_hours is not None
                             and change.remaining_hours != entry.remaining_hours) or (
            change.percent_complete is not None and change.percent_complete != entry.percent_complete)
        link = (change.proof_link or "").strip()
        link_changed = bool(link) and link != (entry.proof_link or "").strip()
        if sent_time:
            for record in sent_time:
                if record.hours is None:
                    record.hours = entry.hours_spent  # pin it before the entry's hours change
            if change.hours is not None:
                extra_hours = change.hours - sent_hours
        if change.hours is not None:
            entry.hours_spent = change.hours
        if change.work_done is not None:
            entry.work_done = change.work_done
        if change.status_id is not None:
            entry.new_status_id = change.status_id
        if change.remaining_work is not None:
            entry.remaining_work = change.remaining_work
        if change.remaining_hours is not None:
            entry.remaining_hours = change.remaining_hours
        if change.percent_complete is not None:
            entry.percent_complete = change.percent_complete
        if link_changed:
            entry.proof_link = link
        session.flush()
        if link_changed:
            _post_changed_link(session, employee, entry, records)
        if sent_time:
            if change.hours is not None:
                topped_up = _sync_extra_hours(session, employee, entry, time_records, extra_hours)
            send_again = {STATUS_TARGET: status_changed,
                          PROGRESS_TARGET: topped_up or status_changed or remaining_changed}
            for record in records:
                if record.status in REOPEN_FROM and send_again.get(record.target):
                    _reopen(record)

    if submission.status == "draft":
        confirm_submission(session, submission.id, now=now, go_live=go_live)
    else:
        enqueue_for_submission(session, submission, go_live=go_live)
    _refresh_hashes(session, submission, entry)
    session.flush()
    if extra_hours > 0:
        more = f"{extra_hours.normalize():f}"
        return (f"Saved task #{change.work_package_id}. {more} h more will be added in OpenProject within a "
                f"few minutes ({entry.hours_spent.normalize():f} h today).")
    return f"Saved task #{change.work_package_id}. It will sync within a few minutes."


def apply_form_rows(
    session: Session,
    *,
    employee: Employee,
    today: date,
    changes: Sequence[TaskChange],
    allowed_status_ids: frozenset[int],
    go_live: date | None,
    now: datetime,
) -> tuple[list[int], list[str]]:
    """Save the rows from the DSR form with the same rules as UPDATE. Returns (task IDs saved, problems).

    Rows already saved today are updated in place, so the form adds to the day's DSR instead of
    replacing it. The form opens pre-filled, so a row that matches what is saved is skipped: it is not
    re-saved and not reported, even when it has already been sent. A changed row that was already sent
    is reported, not changed.
    """
    submission = _todays_submission(session, employee, today)
    current = {e.work_package_id: e for e in submission.entries} if submission else {}
    saved: list[int] = []
    problems: list[str] = []
    for change in changes:
        entry = current.get(change.work_package_id)
        if entry is not None and _unchanged(entry, change):
            continue
        message = apply_task_change(session, employee=employee, today=today, change=change,
                                    allowed_status_ids=allowed_status_ids, go_live=go_live, now=now)
        if message.startswith("Saved task #"):
            saved.append(change.work_package_id)
        else:
            problems.append(f"#{change.work_package_id} {_short_reason(message)}")
    return saved, problems


def changed_rows(session: Session, employee: Employee, today: date,
                 changes: Sequence[TaskChange]) -> list[TaskChange]:
    """The form rows that differ from what is saved for today (new tasks included)."""
    submission = _todays_submission(session, employee, today)
    current = {e.work_package_id: e for e in submission.entries} if submission else {}
    return [c for c in changes
            if c.work_package_id not in current or not _unchanged(current[c.work_package_id], c)]


def _unchanged(entry: DsrEntry, change: TaskChange) -> bool:
    """True when the form row asks for nothing new. Blank remaining work and 'No change' mean keep."""
    return ((change.hours is None or change.hours == entry.hours_spent)
            and (change.work_done is None or change.work_done == entry.work_done)
            and (change.remaining_work is None or change.remaining_work == entry.remaining_work)
            and (change.remaining_hours is None or change.remaining_hours == entry.remaining_hours)
            and (change.percent_complete is None or change.percent_complete == entry.percent_complete)
            and (not (change.proof_link or "").strip()
                 or change.proof_link.strip() == (entry.proof_link or "").strip())
            and (change.status_id is None or change.status_id == entry.new_status_id))


def _short_reason(message: str) -> str:
    return message.removeprefix("Nothing was saved: ").rstrip(".")
