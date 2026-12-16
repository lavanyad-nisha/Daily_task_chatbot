"""OpenProject sync for DSR entries: time entries and task status changes.

Three targets share one set of safety rules:
- openproject_time:     POST a time entry (hours, description, date)
- openproject_status:   PATCH the work package status, only when the employee chose one
- openproject_comment:  POST a comment (the proof link) on the work package, only when one was typed
- openproject_progress: PATCH Work, Remaining work and % Complete (and the Description of a completed
                        task). Runs only after the entry's time entry is sent, because
                        the numbers are worked out from OpenProject's total spent time.

Rules applied to every record, in order:
1. Authorization: the submission is confirmed and current, the employee is active, and the
   employee has an OpenProject user ID. The record must belong to that employee.
2. Assignment: the work package exists, is open, and is assigned to the employee.
3. Duplicate protection:
   - time: search for existing entries and check the marker before any POST.
   - status: if the work package already has the target status, nothing is sent.
4. Writes are gated: nothing is sent unless the caller enables writes.
5. Errors are classified. Retryable errors back off, permanent and review errors stop.
   A timeout may hide a completed write, so the next attempt checks before writing again.

The caller controls commits. The runner commits after claiming a batch, and again after each
record, so a crash leaves a lease that expires instead of a stuck record.
"""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from daily_task_bot.clients.openproject import (
    OpenProjectError,
    OpenProjectHttpError,
    OpenProjectTransportError,
    Status,
    TimeEntrySnapshot,
    WorkPackageDetail,
    WritesDisabledError,
)
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, ExternalSyncRecord
from daily_task_bot.domain.progress import (
    NOT_DONE_STATUS_IDS,
    ProgressValues,
    RemainingAboveWork,
    description_for_completion,
    hours_to_duration,
    iso_duration_to_hours,
    progress_values,
)
from daily_task_bot.domain.sync_mapping import (
    COMMENT_TARGET,
    PROGRESS_TARGET,
    STATUS_TARGET,
    comment_fingerprint,
    decide_time_entry_action,
    jibble_fingerprint,
    jibble_hour_idempotency_key,
    openproject_comment_idempotency_key,
    openproject_progress_idempotency_key,
    openproject_status_idempotency_key,
    openproject_time_entry_payload,
    openproject_time_idempotency_key,
    payload_hash,
    progress_fingerprint,
    proof_comment_text,
    status_change_payload,
)
from daily_task_bot.domain.sync_policy import (
    backoff_seconds,
    classify_http_status,
    safe_error_text,
    should_give_up,
)
from daily_task_bot.domain.task_window import DEFAULT_COMPLETED_STATUS_IDS

TARGET = "openproject_time"
JIBBLE_TARGET = "jibble_time"
OPENPROJECT_TARGETS = (TARGET, STATUS_TARGET, PROGRESS_TARGET, COMMENT_TARGET)
PROGRESS_WAIT = timedelta(minutes=5)
LEASE = timedelta(minutes=5)
DEFAULT_BATCH = 20


class AuthorizationError(Exception):
    """The DSR or employee is not allowed to produce an OpenProject change."""


class OpenProjectPort(Protocol):
    async def get_statuses(self) -> dict[int, Status]: ...
    async def get_work_package(
        self, work_package_id: int, statuses: dict[int, Status] | None = None
    ) -> WorkPackageDetail | None: ...
    async def find_time_entry_candidates(
        self, *, work_package_id: int, user_id: int, spent_on
    ) -> list[TimeEntrySnapshot]: ...
    async def create_time_entry(self, payload: dict) -> int: ...
    async def update_work_package_status(
        self, work_package_id: int, *, lock_version: int, status_id: int
    ) -> None: ...
    async def update_work_package_progress(
        self, work_package_id: int, *, lock_version: int, estimated_time: str | None,
        remaining_time: str | None, percentage_done: int, description: str | None = None,
        status_id: int | None = None,
    ) -> None: ...
    async def get_allowed_status_ids(self, work_package_id: int, *, lock_version: int) -> set[int]: ...
    async def list_work_package_comments(self, work_package_id: int) -> list[str]: ...
    async def add_work_package_comment(self, work_package_id: int, text: str) -> None: ...


@dataclass
class RecordResult:
    record_id: int
    action: str  # posted | updated | reused | would_post | would_update | skipped_writes_disabled |
    #              retry_wait | failed_permanent | needs_review
    detail: str = ""
    target: str = TARGET


@dataclass
class RunSummary:
    results: list[RecordResult] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.results:
            out[r.action] = out.get(r.action, 0) + 1
        return out


# ---- enqueue ------------------------------------------------------------------

def build_entry_payload(entry: DsrEntry, submission: DsrSubmission, activity_id: int | None = None,
                        user_id: int | None = None, *, hours=None, revision: int = 0) -> dict:
    """hours is what this record posts: the whole entry for revision 0, the extra hours for a later one."""
    return openproject_time_entry_payload(
        dsr_entry_id=entry.id,
        work_package_id=entry.work_package_id,
        spent_on=submission.dsr_date,
        hours=entry.hours_spent if hours is None else hours,
        description=entry.work_done,
        activity_id=activity_id,
        user_id=user_id,
        revision=revision,
    )


def authorize_submission(session: Session, submission: DsrSubmission) -> Employee:
    """Raise AuthorizationError unless this submission may be synced to OpenProject."""
    if submission.status != "confirmed" or not submission.is_current:
        raise AuthorizationError("submission is not a confirmed, current DSR")
    employee = session.get(Employee, submission.employee_id)
    if employee is None or not employee.is_active:
        raise AuthorizationError("employee is missing or inactive")
    if employee.openproject_user_id is None:
        raise AuthorizationError("employee has no OpenProject user ID")
    return employee


def _has_record(session: Session, entry_id: int, target: str) -> bool:
    return session.scalar(
        select(ExternalSyncRecord.id).where(
            ExternalSyncRecord.dsr_entry_id == entry_id,
            ExternalSyncRecord.target == target,
        )
    ) is not None


def _wants_progress(entry: DsrEntry) -> bool:
    """A progress record is made when the employee gave remaining hours or chose a status. Whether the
    status is a completed one is decided when the record is processed (it needs OpenProject's statuses)."""
    return (entry.remaining_hours is not None or entry.percent_complete is not None
            or entry.new_status_id is not None)


def enqueue_for_submission(
    session: Session, submission: DsrSubmission, *, go_live: date | None = None
) -> int:
    """Create pending sync records for a confirmed DSR. Idempotent. Returns new count.

    Forward-only: when go_live is unset, or the DSR is dated before it, nothing is created.
    Historical submissions are never touched.

    Per entry: one OpenProject time record, one OpenProject status record if a status was
    chosen, one OpenProject progress record if remaining hours or a status was given, and one Jibble
    time record. Jibble records are created but never processed by the
    OpenProject runner. Employees without a Jibble mapping get a Jibble record in needs_review.
    """
    if go_live is None or submission.dsr_date < go_live:
        return 0
    employee = authorize_submission(session, submission)
    created = 0
    for entry in submission.entries:
        if not _has_record(session, entry.id, TARGET):
            payload = build_entry_payload(entry, submission)
            session.add(ExternalSyncRecord(
                dsr_entry_id=entry.id,
                employee_id=employee.id,
                target=TARGET,
                idempotency_key=openproject_time_idempotency_key(entry.id),
                payload_hash=payload_hash(payload),
                status="pending",
            ))
            created += 1
        if entry.new_status_id is not None and not _has_record(session, entry.id, STATUS_TARGET):
            payload = status_change_payload(
                work_package_id=entry.work_package_id, status_id=entry.new_status_id
            )
            session.add(ExternalSyncRecord(
                dsr_entry_id=entry.id,
                employee_id=employee.id,
                target=STATUS_TARGET,
                idempotency_key=openproject_status_idempotency_key(entry.id),
                payload_hash=payload_hash(payload),
                status="pending",
            ))
            created += 1
        if (entry.proof_link or "").strip() and not _has_record(session, entry.id, COMMENT_TARGET):
            session.add(ExternalSyncRecord(
                dsr_entry_id=entry.id,
                employee_id=employee.id,
                target=COMMENT_TARGET,
                idempotency_key=openproject_comment_idempotency_key(entry.id),
                payload_hash=payload_hash(comment_fingerprint(entry, 0)),
                status="pending",
            ))
            created += 1
        if _wants_progress(entry) and not _has_record(session, entry.id, PROGRESS_TARGET):
            session.add(ExternalSyncRecord(
                dsr_entry_id=entry.id,
                employee_id=employee.id,
                target=PROGRESS_TARGET,
                idempotency_key=openproject_progress_idempotency_key(entry.id),
                payload_hash=payload_hash(progress_fingerprint(entry)),
                status="pending",
            ))
            created += 1
        if not _has_record(session, entry.id, JIBBLE_TARGET):
            unmapped = employee.jibble_person_id is None
            session.add(ExternalSyncRecord(
                dsr_entry_id=entry.id,
                employee_id=employee.id,
                target=JIBBLE_TARGET,
                idempotency_key=jibble_hour_idempotency_key(entry.id),
                payload_hash=payload_hash(jibble_fingerprint(entry, submission)),
                status="needs_review" if unmapped else "pending",
                last_error_class="review" if unmapped else None,
                last_error="employee has no Jibble mapping" if unmapped else None,
            ))
            created += 1
    session.flush()
    return created


# ---- claim and finish ----------------------------------------------------------

def claim_due_records(
    session: Session, *, now: datetime, worker_id: str, limit: int = DEFAULT_BATCH,
    targets: tuple[str, ...] = OPENPROJECT_TARGETS,
) -> list[ExternalSyncRecord]:
    """Lock and lease due records for the given targets. Locked rows are skipped, not waited on."""
    due = (
        select(ExternalSyncRecord)
        .where(
            ExternalSyncRecord.target.in_(targets),
            ExternalSyncRecord.status.in_(["pending", "retry_wait", "in_progress"]),
            or_(ExternalSyncRecord.next_attempt_at.is_(None),
                ExternalSyncRecord.next_attempt_at <= now),
            or_(ExternalSyncRecord.locked_until.is_(None),
                ExternalSyncRecord.locked_until < now),
        )
        .order_by(ExternalSyncRecord.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    records = list(session.scalars(due))
    for record in records:
        record.status = "in_progress"
        record.locked_until = now + LEASE
        record.locked_by = worker_id
    session.flush()
    return records


def _release(record: ExternalSyncRecord) -> None:
    record.locked_until = None
    record.locked_by = None


def _mark_sent(record: ExternalSyncRecord, external_ref: str, now: datetime) -> None:
    record.status = "sent"
    record.sent_at = now
    record.external_ref = external_ref
    record.last_error_class = None
    record.last_error = None
    record.next_attempt_at = None
    _release(record)


def _mark_failure(record: ExternalSyncRecord, error_class: str, text: str, now: datetime) -> str:
    """Record a failed attempt and return the resulting status."""
    record.attempt_count = (record.attempt_count or 0) + 1
    record.last_error_class = error_class
    record.last_error = safe_error_text(text)
    _release(record)
    if error_class == "retryable":
        if should_give_up(record.attempt_count, record.max_attempts):
            record.status = "failed_permanent"
            record.last_error = safe_error_text(f"gave up after {record.attempt_count} attempts: {text}")
        else:
            record.status = "retry_wait"
            record.next_attempt_at = now + timedelta(seconds=backoff_seconds(record.attempt_count))
    elif error_class == "permanent":
        record.status = "failed_permanent"
        record.next_attempt_at = None
    else:  # review
        record.status = "needs_review"
        record.next_attempt_at = None
    return record.status


def _needs_review(record: ExternalSyncRecord, reason: str) -> str:
    record.status = "needs_review"
    record.last_error_class = "review"
    record.last_error = safe_error_text(reason)
    record.next_attempt_at = None
    _release(record)
    return "needs_review"


def _permanent(record: ExternalSyncRecord, reason: str) -> str:
    record.status = "failed_permanent"
    record.last_error_class = "permanent"
    record.last_error = safe_error_text(reason)
    record.next_attempt_at = None
    _release(record)
    return "failed_permanent"


def _handle_exception(record: ExternalSyncRecord, exc: Exception, now: datetime) -> RecordResult:
    """Shared error handling for both targets. Unknown exceptions are re-raised."""
    if isinstance(exc, WritesDisabledError):
        # Not a failure: nothing was sent. Return the record to pending without counting an attempt.
        record.status = "pending"
        _release(record)
        return RecordResult(record.id, "skipped_writes_disabled", target=record.target)
    if isinstance(exc, OpenProjectHttpError):
        status = _mark_failure(record, classify_http_status(exc.status), str(exc), now)
        return RecordResult(record.id, status, str(exc), target=record.target)
    if isinstance(exc, OpenProjectTransportError):
        # The write may or may not have happened. The next attempt checks before writing again.
        status = _mark_failure(record, "retryable", str(exc), now)
        return RecordResult(record.id, status, str(exc), target=record.target)
    if isinstance(exc, ValueError):
        # The DSR data fails the mapping rules. Retrying won't help.
        status = _permanent(record, f"invalid DSR data: {exc}")
        return RecordResult(record.id, status, str(exc), target=record.target)
    if isinstance(exc, OpenProjectError):
        status = _needs_review(record, str(exc))
        return RecordResult(record.id, status, str(exc), target=record.target)
    raise exc


# ---- process one record --------------------------------------------------------

async def _check_work_package(
    record: ExternalSyncRecord, employee: Employee, client: OpenProjectPort, statuses,
    closed_by_status_id: int | None = None,
) -> tuple[WorkPackageDetail | None, RecordResult | None]:
    """Shared checks: the work package exists, is open, and is assigned to the employee.

    A closed task is accepted only when this entry's own status choice closed it (closed_by_status_id is
    the task's current status). So hours reported together with Closed or Rejected are still recorded,
    while a task closed by anyone else is still refused.
    """
    wp = await client.get_work_package(record.entry.work_package_id, statuses)
    if wp is None:
        status = _permanent(record, "work package not found or not visible")
        return None, RecordResult(record.id, status, target=record.target)
    if wp.status_is_closed and not (closed_by_status_id is not None and wp.status_id == closed_by_status_id):
        status = _permanent(record, "work package is closed")
        return None, RecordResult(record.id, status, target=record.target)
    if wp.assignee_id != employee.openproject_user_id:
        status = _needs_review(record, "work package is not assigned to this employee")
        return None, RecordResult(record.id, status, target=record.target)
    return wp, None


def _match_hours_found(session: Session, record: ExternalSyncRecord, entry: DsrEntry, *,
                       hours: Decimal, logged: Decimal) -> None:
    """An earlier attempt did reach OpenProject although its reply was lost. If the employee raised the hours
    since then, OpenProject holds fewer than this record says: note what it really holds and queue the rest as
    a further time entry, so no hours go missing."""
    logged = logged.quantize(Decimal("0.01"))
    if abs(hours - logged) < Decimal("0.02"):  # OpenProject keeps whole minutes, the DSR two decimals
        return
    record.hours = logged
    if logged > hours:
        return  # the bot never lowers logged time
    latest = session.scalar(select(func.max(ExternalSyncRecord.revision)).where(
        ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == TARGET)) or 0
    revision = latest + 1
    session.add(ExternalSyncRecord(
        dsr_entry_id=entry.id, employee_id=record.employee_id, target=TARGET, revision=revision,
        hours=hours - logged, idempotency_key=openproject_time_idempotency_key(entry.id, revision),
        payload_hash=payload_hash({"entry": entry.id, "revision": revision, "hours": str(hours - logged)}),
        status="pending"))


async def _process_time(
    session: Session, record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, dry_run: bool, time_activity_id: int | None,
) -> RecordResult:
    entry = record.entry
    submission = entry.submission
    _, blocked = await _check_work_package(record, employee, client, statuses,
                                           closed_by_status_id=entry.new_status_id)
    if blocked is not None:
        return blocked
    if time_activity_id is None:
        # Never post a time entry without the configured activity. A person must decide.
        status = _needs_review(record, "no time-entry activity is configured")
        return RecordResult(record.id, status, "no time-entry activity is configured", target=TARGET)

    hours = record.hours if record.hours is not None else entry.hours_spent
    record.payload_hash = payload_hash(build_entry_payload(entry, submission, hours=hours,
                                                           revision=record.revision))
    # The employee's own OpenProject user, so the time is theirs and not the bot account's.
    payload = build_entry_payload(entry, submission, activity_id=time_activity_id,
                                  user_id=employee.openproject_user_id, hours=hours, revision=record.revision)

    candidates = await client.find_time_entry_candidates(
        work_package_id=entry.work_package_id,
        user_id=employee.openproject_user_id,
        spent_on=submission.dsr_date,
    )
    stored = int(record.external_ref) if record.external_ref else None
    decision = decide_time_entry_action(
        key=record.idempotency_key,
        candidates=[(c.id, c.comment) for c in candidates],
        stored_time_entry_id=stored,
    )
    if decision.action == "reuse":
        _mark_sent(record, str(decision.time_entry_id), now)
        record.hours = hours
        found = next((c for c in candidates if c.id == decision.time_entry_id), None)
        logged = iso_duration_to_hours(found.hours) if found is not None else None
        if logged is not None:
            _match_hours_found(session, record, entry, hours=hours, logged=Decimal(logged))
        return RecordResult(record.id, "reused", decision.reason, target=TARGET)
    if decision.action == "needs_review":
        status = _needs_review(record, decision.reason)
        return RecordResult(record.id, status, decision.reason, target=TARGET)
    if dry_run:
        return RecordResult(record.id, "would_post", "dry run: no request sent", target=TARGET)
    new_id = await client.create_time_entry(payload)
    _mark_sent(record, str(new_id), now)
    record.hours = hours
    return RecordResult(record.id, "posted", target=TARGET)


async def _status_plan(
    record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, status_choices: frozenset[int],
) -> tuple[RecordResult | None, WorkPackageDetail | None]:
    """Every check before a status change. (result, None) when the record is finished without a write (refused,
    needs review, or the task already has the status); (None, work package) when the status is ready to send."""
    entry = record.entry
    target_status = entry.new_status_id
    if target_status is None:
        status = _permanent(record, "no status was chosen for this entry")
        return RecordResult(record.id, status, target=STATUS_TARGET), None
    if target_status not in status_choices:
        # Only the approved DSR statuses are ever sent, even if OpenProject would allow more.
        status = _permanent(record, "status is not in the approved DSR choices")
        return RecordResult(record.id, status, target=STATUS_TARGET), None

    wp, blocked = await _check_work_package(record, employee, client, statuses,
                                            closed_by_status_id=target_status)
    if blocked is not None:
        return blocked, None
    if not wp.can_update:
        # The API user may not change this work package. Do not try; a person must review.
        status = _needs_review(record, "API user has no permission to update this work package")
        return RecordResult(record.id, status, target=STATUS_TARGET), None
    ref = f"{wp.id}:{target_status}"
    record.payload_hash = payload_hash(
        status_change_payload(work_package_id=wp.id, status_id=target_status)
    )

    if wp.status_id == target_status:
        # Already there: either a retry after an unclear response, or nothing to do. Send nothing.
        _mark_sent(record, ref, now)
        return RecordResult(record.id, "reused", "work package already has this status",
                            target=STATUS_TARGET), None
    if wp.lock_version is None:
        status = _needs_review(record, "work package lock version unknown; refusing to update")
        return RecordResult(record.id, status, target=STATUS_TARGET), None
    # OpenProject's own workflow decides which statuses are allowed for this task right now.
    allowed = await client.get_allowed_status_ids(wp.id, lock_version=wp.lock_version)
    if target_status not in allowed:
        status = _permanent(record, "status is not allowed by the OpenProject workflow for this task")
        return RecordResult(record.id, status, target=STATUS_TARGET), None
    return None, wp


async def _process_status(
    session: Session, record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, dry_run: bool, status_choices: frozenset[int],
) -> RecordResult:
    result, wp = await _status_plan(record, client, employee, now=now, statuses=statuses,
                                    status_choices=status_choices)
    if result is not None:
        return result
    target_status = record.entry.new_status_id
    if dry_run:
        return RecordResult(record.id, "would_update", "dry run: no request sent",
                            target=STATUS_TARGET)
    await client.update_work_package_status(
        wp.id, lock_version=wp.lock_version, status_id=target_status
    )
    _mark_sent(record, f"{wp.id}:{target_status}", now)
    return RecordResult(record.id, "updated", target=STATUS_TARGET)


@dataclass
class ProgressPlan:
    """What the progress write will send, once every check has passed."""
    wp: WorkPackageDetail
    values: ProgressValues
    description: str | None


async def _progress_plan(
    session: Session, record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, completed_status_ids: frozenset[int], status_applies: bool = False,
) -> tuple[RecordResult | None, ProgressPlan | None]:
    """Every check before a progress write. (result, None) when the record is finished or has to wait without a
    write; (None, plan) when it is ready to send. `status_applies` means the entry's status goes out in the same
    request, so a completed status counts as already applied."""
    entry = record.entry
    time_records = list(session.scalars(select(ExternalSyncRecord).where(
        ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == TARGET)))
    if not time_records or any(r.status in ("failed_permanent", "needs_review") for r in time_records):
        status = _needs_review(record, "the time entry was not sent, so the task's progress was not worked out")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    if any(r.status != "sent" for r in time_records):
        # Wait for the time entry. Not a failure: no attempt is counted.
        record.status = "pending"
        record.next_attempt_at = now + PROGRESS_WAIT
        _release(record)
        return RecordResult(record.id, "retry_wait", "waiting for the time entry", target=PROGRESS_TARGET), None

    status_record = session.scalar(select(ExternalSyncRecord).where(
        ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == STATUS_TARGET))
    if not status_applies and entry.new_status_id is not None and status_record is not None and (
            status_record.status in ("pending", "in_progress", "retry_wait")):
        # Wait to learn whether OpenProject accepts the status.
        record.status = "pending"
        record.next_attempt_at = now + PROGRESS_WAIT
        _release(record)
        return RecordResult(record.id, "retry_wait", "waiting for the status change", target=PROGRESS_TARGET), None

    # A closed task is fine here: the status may already have been set to Closed or Rejected.
    wp = await client.get_work_package(entry.work_package_id, statuses)
    if wp is None:
        status = _permanent(record, "work package not found or not visible")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    if wp.assignee_id != employee.openproject_user_id:
        status = _needs_review(record, "work package is not assigned to this employee")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None

    chosen = (statuses or {}).get(entry.new_status_id) if entry.new_status_id is not None else None
    # Only when the task really has (or, in the same request, is given) the chosen status: OpenProject may
    # have refused it.
    has_status = status_applies or wp.status_id == entry.new_status_id
    completed = (entry.new_status_id is not None and has_status
                 and entry.new_status_id not in NOT_DONE_STATUS_IDS) and (
        entry.new_status_id in completed_status_ids or bool(chosen and chosen.is_closed))
    if wp.spent_hours is None:
        status = _needs_review(record, "OpenProject did not report the spent time")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    try:
        values = progress_values(spent_hours=wp.spent_hours, remaining_hours=entry.remaining_hours,
                                 completed=completed, estimate=wp.estimated_hours,
                                 percent=entry.percent_complete)
    except RemainingAboveWork:
        status = _needs_review(record, "remaining hours are more than the Work estimate set on the task")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    if values is None:
        _mark_sent(record, f"{wp.id}:nothing-to-write", now)
        return RecordResult(record.id, "reused", "no remaining hours, no percent and not a completed status",
                            target=PROGRESS_TARGET), None
    description = description_for_completion(wp.description_raw, entry.work_done, completed)
    if not wp.can_update:
        status = _needs_review(record, "API user has no permission to update this work package")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    if wp.lock_version is None:
        status = _needs_review(record, "work package lock version unknown; refusing to update")
        return RecordResult(record.id, status, target=PROGRESS_TARGET), None
    record.payload_hash = payload_hash({
        "workPackageId": wp.id, "work": str(values.work_hours), "remaining": str(values.remaining_hours),
        "percent": values.percent, "description": description,
    })
    return None, ProgressPlan(wp, values, description)


async def _send_progress(client: OpenProjectPort, plan: ProgressPlan, status_id: int | None = None) -> None:
    """The one PATCH: % Complete, Work, Remaining work and the description, and the status when one goes with it."""
    values = plan.values
    await client.update_work_package_progress(
        plan.wp.id, lock_version=plan.wp.lock_version,
        estimated_time=None if values.work_hours is None else hours_to_duration(values.work_hours),
        remaining_time=None if values.remaining_hours is None else hours_to_duration(values.remaining_hours),
        percentage_done=values.percent, description=plan.description, status_id=status_id)


async def _process_progress(
    session: Session, record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, dry_run: bool, completed_status_ids: frozenset[int],
) -> RecordResult:
    result, plan = await _progress_plan(session, record, client, employee, now=now, statuses=statuses,
                                        completed_status_ids=completed_status_ids)
    if result is not None:
        return result
    if dry_run:
        return RecordResult(record.id, "would_update", "dry run: no request sent", target=PROGRESS_TARGET)
    await _send_progress(client, plan)
    _mark_sent(record, f"{plan.wp.id}:{plan.values.percent}", now)
    return RecordResult(record.id, "updated", target=PROGRESS_TARGET)


async def _process_comment(
    record: ExternalSyncRecord, client: OpenProjectPort, employee: Employee,
    *, now: datetime, statuses, dry_run: bool,
) -> RecordResult:
    """Post the proof link as a comment on the task. A closed task is fine (a failed test may be reported after
    it was closed); the task must still be assigned to this employee. A comment that already carries this
    record's marker is found first, so a lost reply never produces a second comment."""
    entry = record.entry
    link = (entry.proof_link or "").strip()
    if not link:
        _mark_sent(record, f"{entry.work_package_id}:nothing-to-post", now)
        return RecordResult(record.id, "reused", "no proof link", target=COMMENT_TARGET)
    wp = await client.get_work_package(entry.work_package_id, statuses)
    if wp is None:
        status = _permanent(record, "work package not found or not visible")
        return RecordResult(record.id, status, target=COMMENT_TARGET)
    if wp.assignee_id != employee.openproject_user_id:
        status = _needs_review(record, "work package is not assigned to this employee")
        return RecordResult(record.id, status, target=COMMENT_TARGET)
    marker = f"[{record.idempotency_key}]"
    text = proof_comment_text(link, record.idempotency_key)
    record.payload_hash = payload_hash(comment_fingerprint(entry, record.revision))
    if any(marker in existing for existing in await client.list_work_package_comments(wp.id)):
        _mark_sent(record, f"{wp.id}:comment", now)
        return RecordResult(record.id, "reused", "comment already on the task", target=COMMENT_TARGET)
    if dry_run:
        return RecordResult(record.id, "would_post", "dry run: no request sent", target=COMMENT_TARGET)
    await client.add_work_package_comment(wp.id, text)
    _mark_sent(record, f"{wp.id}:comment", now)
    return RecordResult(record.id, "posted", target=COMMENT_TARGET)


async def process_status_and_progress(
    session: Session, status_record: ExternalSyncRecord, progress_record: ExternalSyncRecord,
    client: OpenProjectPort, employee: Employee, *, now: datetime, statuses,
    status_choices: frozenset[int], completed_status_ids: frozenset[int],
) -> list[RecordResult]:
    """The status change and the progress write of one entry as a single PATCH of the work package.

    Both records get the same checks as when they are processed one by one. If either cannot go (refused, needs
    review, waiting, nothing to write) the other is sent on its own as before. If OpenProject rejects the combined
    request, each is retried on its own, so a problem with one cannot hold back the other. A temporary failure
    (OpenProject unreachable) marks both for a later retry.
    """
    async def separately() -> list[RecordResult]:
        try:
            first = await _process_status(session, status_record, client, employee, now=now, statuses=statuses,
                                          dry_run=False, status_choices=status_choices)
        except Exception as exc:
            first = _handle_exception(status_record, exc, now)
        try:
            second = await _process_progress(session, progress_record, client, employee, now=now,
                                             statuses=statuses, dry_run=False,
                                             completed_status_ids=completed_status_ids)
        except Exception as exc:
            second = _handle_exception(progress_record, exc, now)
        return [first, second]

    try:
        status_result, wp = await _status_plan(status_record, client, employee, now=now, statuses=statuses,
                                               status_choices=status_choices)
        if status_result is not None:  # nothing to send for the status: progress goes on its own
            second = await _process_progress(session, progress_record, client, employee, now=now,
                                             statuses=statuses, dry_run=False,
                                             completed_status_ids=completed_status_ids)
            return [status_result, second]
        progress_result, plan = await _progress_plan(session, progress_record, client, employee, now=now,
                                                     statuses=statuses, completed_status_ids=completed_status_ids,
                                                     status_applies=True)
        target = status_record.entry.new_status_id
        if progress_result is not None:  # the status goes out alone; progress is finished or waits
            await client.update_work_package_status(wp.id, lock_version=wp.lock_version, status_id=target)
            _mark_sent(status_record, f"{wp.id}:{target}", now)
            return [RecordResult(status_record.id, "updated", target=STATUS_TARGET), progress_result]
        await _send_progress(client, plan, status_id=target)
    except OpenProjectHttpError:
        return await separately()
    except Exception as exc:
        return [_handle_exception(status_record, exc, now), _handle_exception(progress_record, exc, now)]
    _mark_sent(status_record, f"{wp.id}:{target}", now)
    _mark_sent(progress_record, f"{plan.wp.id}:{plan.values.percent}", now)
    return [RecordResult(status_record.id, "updated", "sent together with the progress", target=STATUS_TARGET),
            RecordResult(progress_record.id, "updated", target=PROGRESS_TARGET)]


async def process_record(
    session: Session,
    record: ExternalSyncRecord,
    client: OpenProjectPort,
    *,
    now: datetime,
    statuses: dict[int, Status] | None = None,
    dry_run: bool = False,
    time_activity_id: int | None = None,
    status_choices: frozenset[int] = frozenset(),
    completed_status_ids: frozenset[int] = DEFAULT_COMPLETED_STATUS_IDS,
) -> RecordResult:
    """Run every safety check for one leased record and move it to its next status.

    dry_run runs all checks and lookups but never sends a write. The caller must roll back the
    session, because state changes made here are not meant to persist.
    """
    try:
        employee = authorize_submission(session, record.entry.submission)
    except AuthorizationError as exc:
        status = _permanent(record, f"not authorized: {exc}")
        return RecordResult(record.id, status, str(exc), target=record.target)
    if record.employee_id != employee.id:
        status = _permanent(record, "record does not belong to the DSR's employee")
        return RecordResult(record.id, status, target=record.target)

    try:
        if record.target == TARGET:
            return await _process_time(session, record, client, employee, now=now,
                                       statuses=statuses, dry_run=dry_run,
                                       time_activity_id=time_activity_id)
        if record.target == STATUS_TARGET:
            return await _process_status(session, record, client, employee, now=now,
                                         statuses=statuses, dry_run=dry_run,
                                         status_choices=status_choices)
        if record.target == PROGRESS_TARGET:
            return await _process_progress(session, record, client, employee, now=now, statuses=statuses,
                                           dry_run=dry_run, completed_status_ids=completed_status_ids)
        if record.target == COMMENT_TARGET:
            return await _process_comment(record, client, employee, now=now, statuses=statuses, dry_run=dry_run)
        status = _permanent(record, f"unknown target {record.target}")
        return RecordResult(record.id, status, target=record.target)
    except Exception as exc:  # classified by _handle_exception; unknown errors are re-raised
        return _handle_exception(record, exc, now)


# ---- runner --------------------------------------------------------------------

async def run_time_entry_sync(
    session_factory: sessionmaker,
    client: OpenProjectPort,
    *,
    now: datetime,
    worker_id: str,
    writes_allowed: bool,
    time_activity_id: int | None = None,
    status_choices: frozenset[int] = frozenset(),
    completed_status_ids: frozenset[int] = DEFAULT_COMPLETED_STATUS_IDS,
    batch_size: int = DEFAULT_BATCH,
) -> RunSummary:
    """Claim a batch of due OpenProject records, then process each in its own transaction."""
    summary = RunSummary()
    if not writes_allowed:
        # Gate closed: do not claim anything, so records stay exactly as they are.
        return summary

    statuses = await client.get_statuses()
    with session_factory() as session:
        claimed = claim_due_records(session, now=now, worker_id=worker_id, limit=batch_size)
        ids = [r.id for r in claimed]
        session.commit()

    for record_id in ids:
        with session_factory() as session:
            record = session.get(ExternalSyncRecord, record_id)
            result = await process_record(session, record, client, now=now, statuses=statuses,
                                          time_activity_id=time_activity_id,
                                          status_choices=status_choices,
                                          completed_status_ids=completed_status_ids)
            session.commit()
            summary.results.append(result)
    return summary


async def preview_time_entry_sync(
    session_factory: sessionmaker,
    client: OpenProjectPort,
    *,
    now: datetime,
    time_activity_id: int | None = None,
    status_choices: frozenset[int] = frozenset(),
    completed_status_ids: frozenset[int] = DEFAULT_COMPLETED_STATUS_IDS,
    batch_size: int = DEFAULT_BATCH,
) -> RunSummary:
    """Show what the sync would do for due records, without writing anything.

    Reads only: it runs the checks and lookups, then rolls back each record's changes. It takes
    no lease, so it never disturbs a live run.
    """
    summary = RunSummary()
    statuses = await client.get_statuses()
    with session_factory() as session:
        ids = [
            r.id for r in session.scalars(
                select(ExternalSyncRecord)
                .where(
                    ExternalSyncRecord.target.in_(OPENPROJECT_TARGETS),
                    ExternalSyncRecord.status.in_(["pending", "retry_wait"]),
                    or_(ExternalSyncRecord.next_attempt_at.is_(None),
                        ExternalSyncRecord.next_attempt_at <= now),
                )
                .order_by(ExternalSyncRecord.id)
                .limit(batch_size)
            )
        ]
    for record_id in ids:
        with session_factory() as session:
            record = session.get(ExternalSyncRecord, record_id)
            result = await process_record(
                session, record, client, now=now, statuses=statuses, dry_run=True,
                time_activity_id=time_activity_id, status_choices=status_choices,
                completed_status_ids=completed_status_ids,
            )
            session.rollback()
            summary.results.append(result)
    return summary


def sync_status_for_submission(session: Session, submission_id: int) -> list[dict]:
    """Per-entry sync state for each OpenProject target. Contains no description text."""
    rows = session.scalars(
        select(ExternalSyncRecord)
        .join(DsrEntry, DsrEntry.id == ExternalSyncRecord.dsr_entry_id)
        .where(DsrEntry.submission_id == submission_id,
               ExternalSyncRecord.target.in_(OPENPROJECT_TARGETS))
        .order_by(DsrEntry.id, ExternalSyncRecord.target)
    ).all()
    return [
        {
            "dsr_entry_id": r.dsr_entry_id,
            "target": r.target,
            "status": r.status,
            "attempts": r.attempt_count,
            "last_error_class": r.last_error_class,
            "next_attempt_at": r.next_attempt_at,
            "external_ref": r.external_ref,
        }
        for r in rows
    ]


def _ensure_status_record(session: Session, entry: DsrEntry, employee: Employee) -> None:
    if _has_record(session, entry.id, STATUS_TARGET):
        return
    payload = status_change_payload(work_package_id=entry.work_package_id, status_id=entry.new_status_id)
    session.add(ExternalSyncRecord(
        dsr_entry_id=entry.id,
        employee_id=employee.id,
        target=STATUS_TARGET,
        idempotency_key=openproject_status_idempotency_key(entry.id),
        payload_hash=payload_hash(payload),
        status="pending",
    ))
    session.flush()


async def push_status_now(
    session: Session, *, entry: DsrEntry, client: OpenProjectPort, statuses,
    status_choices: frozenset[int], now: datetime,
) -> RecordResult | None:
    """Send one entry's status change to OpenProject straight away, for today's DSR only.

    Creates the status record if it does not exist yet, then runs the same checks as the
    scheduled sync (approved status, assignment, open task, OpenProject workflow, lock version).
    The go-live date does not apply here: it only limits the scheduled backlog sync.
    Returns None when the entry has no status change.
    """
    if entry.new_status_id is None:
        return None
    employee = authorize_submission(session, entry.submission)
    _ensure_status_record(session, entry, employee)
    record = session.scalar(select(ExternalSyncRecord).where(
        ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == STATUS_TARGET))
    result = await process_record(
        session, record, client, now=now, statuses=statuses, dry_run=False,
        status_choices=status_choices,
    )
    if not result.detail:
        # Refusals store their reason on the record, not in the result. Carry it over for the reply.
        result = replace(result, detail=record.last_error or "")
    return result


async def push_entry_now(
    session: Session, *, entry: DsrEntry, client: OpenProjectPort, statuses,
    status_choices: frozenset[int], time_activity_id: int | None,
    completed_status_ids: frozenset[int] = DEFAULT_COMPLETED_STATUS_IDS, now: datetime,
) -> list[RecordResult]:
    """Send everything saved for one task to OpenProject straight away, in the order the scheduled sync would:
    the time entry (hours and the description as its comment), then the status, then % Complete.

    It runs the same checks as the scheduled sync on the same records, so nothing is sent twice: the time entry
    carries its marker and a record that is already sent is skipped. Records that exist only once the DSR is
    past the go-live date are the only ones sent. Each record is locked while it is sent, and one the scheduled
    sync has already taken is left to it.
    """
    results: list[RecordResult] = []

    async def run(target: str) -> None:
        records = session.scalars(select(ExternalSyncRecord).where(
            ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == target,
            ExternalSyncRecord.status.in_(("pending", "retry_wait"))).order_by(ExternalSyncRecord.revision)
            .with_for_update(skip_locked=True, of=ExternalSyncRecord)
            .execution_options(populate_existing=True)).all()
        for record in records:
            result = await process_record(
                session, record, client, now=now, statuses=statuses, dry_run=False,
                time_activity_id=time_activity_id, status_choices=status_choices,
                completed_status_ids=completed_status_ids)
            if not result.detail:
                result = replace(result, detail=record.last_error or "")
            results.append(result)

    def record_of(target: str) -> ExternalSyncRecord | None:
        return session.scalar(select(ExternalSyncRecord).where(
            ExternalSyncRecord.dsr_entry_id == entry.id, ExternalSyncRecord.target == target,
            ExternalSyncRecord.status.in_(("pending", "retry_wait")))
            .with_for_update(skip_locked=True, of=ExternalSyncRecord)
            .execution_options(populate_existing=True))

    await run(TARGET)
    await _push_rest(session, entry, results, run, record_of, client, statuses, status_choices,
                     completed_status_ids, now)
    await run(COMMENT_TARGET)  # the proof link goes last, so a problem with it cannot hold back the rest
    return results


async def _push_rest(session, entry, results, run, record_of, client, statuses, status_choices,
                     completed_status_ids, now) -> None:
    """Status and progress of push_entry_now: together as one PATCH when both are waiting."""
    if entry.new_status_id is not None:
        employee = authorize_submission(session, entry.submission)
        _ensure_status_record(session, entry, employee)  # the status goes out even before the go-live date
        status_record, progress_record = record_of(STATUS_TARGET), record_of(PROGRESS_TARGET)
        if status_record is not None and progress_record is not None and (
                status_record.employee_id == employee.id == progress_record.employee_id):
            # Status and progress together: one PATCH of the work package instead of two.
            for result in await process_status_and_progress(
                    session, status_record, progress_record, client, employee, now=now, statuses=statuses,
                    status_choices=status_choices, completed_status_ids=completed_status_ids):
                record = status_record if result.target == STATUS_TARGET else progress_record
                results.append(result if result.detail else replace(result, detail=record.last_error or ""))
            return
        if status_record is not None:
            status_result = await push_status_now(session, entry=entry, client=client, statuses=statuses,
                                                  status_choices=status_choices, now=now)
            if status_result is not None:
                results.append(status_result)
    await run(PROGRESS_TARGET)
