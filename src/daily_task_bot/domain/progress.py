"""Progress fields for an OpenProject work package, worked out from a DSR entry. Pure; no I/O.

After an employee reports hours, OpenProject's own fields should match:
- Work (estimatedTime)   = kept when it is already set; otherwise hours spent so far (all time entries)
                           + hours remaining
- Remaining work         = the hours the employee says are left
- % Complete             = (Work - remaining) / Work, as a whole number
- Description            = the employee's work-done text, only when the task is completed, and only when the description is still empty

A completed task (Closed, Tested, Resolved, Passed) has 0 hours remaining and is 100% complete.
Developed (still to be tested, and still listed) and Rejected (not done) are not treated as completed.
Nothing is written when the employee gave no remaining hours and the task is not completed.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$")


def iso_duration_to_hours(text: str | None) -> Decimal | None:
    """OpenProject's "PT3H" or "PT1H30M" as decimal hours. None when missing or not a duration."""
    match = _DURATION.match(text or "")
    if not text or match is None:
        return None
    days, hours, minutes, seconds = (Decimal(g) if g else Decimal(0) for g in match.groups())
    return days * 24 + hours + minutes / 60 + seconds / 3600


def hours_to_duration(hours: Decimal) -> str:
    """Decimal hours as an ISO 8601 duration, rounded to the minute. Zero is allowed ("PT0H0M")."""
    if hours < 0:
        raise ValueError("hours must not be negative")
    minutes = int((hours * 60).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return f"PT{minutes // 60}H{minutes % 60}M"


# Developed (still listed, waiting for testing) and Rejected (leaves the list) are not 100% complete.
NOT_DONE_STATUS_IDS = frozenset({8, 14})


class RemainingAboveWork(Exception):
    """The remaining hours are more than the Work estimate already set on the task."""


@dataclass(frozen=True)
class ProgressValues:
    """work_hours and remaining_hours are None when only % Complete is written (a Completed % was typed and no
    pending hours)."""
    work_hours: Decimal | None
    remaining_hours: Decimal | None
    percent: int


def progress_values(*, spent_hours: Decimal, remaining_hours: Decimal | None,
                    completed: bool, estimate: Decimal | None = None,
                    percent: int | None = None) -> ProgressValues | None:
    """What to write, or None when there is nothing to write. An estimate already set is kept.

    `percent` is the Completed % the employee typed. It is the % Complete that is written, except that a
    completed status always means 100. With a typed percent and no remaining hours only the percent is written.

    OpenProject refuses a % Complete that does not match Work and Remaining work. When a percent and remaining hours
    are both typed and the task has no estimate, Work is worked out so that both are true (3 h left at 60 % is 7.5 h).
    When that cannot be done (an estimate is set and is kept, 0 h left at 60 %, or Work would be less than the hours
    already spent) only the percent is written.

    Raises RemainingAboveWork when the remaining hours do not fit in that estimate."""
    if completed:
        remaining = Decimal(0)
        percent = None  # a completed status is 100 %, whatever was typed
    elif remaining_hours is None:
        if percent is None:
            return None
        return ProgressValues(work_hours=None, remaining_hours=None, percent=max(0, min(100, percent)))
    else:
        remaining = remaining_hours
    if percent is not None:
        percent = max(0, min(100, percent))
    work = estimate if estimate else spent_hours + remaining
    if remaining > work:
        raise RemainingAboveWork
    if percent is not None and percent != _percent_of(work, remaining):
        if not estimate and remaining > 0 and percent < 100:
            work = (remaining * 100 / (100 - percent)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if percent != _percent_of(work, remaining) or (not estimate and work < spent_hours):
            return ProgressValues(work_hours=None, remaining_hours=None, percent=percent)
    return ProgressValues(work_hours=work, remaining_hours=remaining, percent=_percent_of(work, remaining))


def _percent_of(work: Decimal, remaining: Decimal) -> int:
    """The % Complete OpenProject expects for these hours."""
    if remaining == 0:
        return 100
    if work <= 0:
        return 0
    return max(0, min(99, int(((work - remaining) / work * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))))


def description_for_completion(existing: str | None, work_done: str, completed: bool) -> str | None:
    """The text to write as the description, or None. Only for a completed task whose description is empty."""
    if not completed or (existing or "").strip():
        return None
    return work_done.strip() or None
