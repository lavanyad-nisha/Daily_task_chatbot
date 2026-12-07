"""Progress fields for an OpenProject work package, worked out from a DSR entry. Pure; no I/O.

After an employee reports hours, OpenProject's own fields should match:
- Work (estimatedTime)   = hours spent so far (all time entries) + hours remaining
- Remaining work         = the hours the employee says are left
- % Complete             = spent / Work, as a whole number
- Description            = the employee's work-done text, only when the task is completed, closed or
                           rejected, and only when the description is still empty

A completed, closed or rejected task has 0 hours remaining and is 100% complete.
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


@dataclass(frozen=True)
class ProgressValues:
    work_hours: Decimal
    remaining_hours: Decimal
    percent: int


def progress_values(*, spent_hours: Decimal, remaining_hours: Decimal | None,
                    completed: bool) -> ProgressValues | None:
    """What to write, or None when there is nothing to write."""
    if completed:
        remaining = Decimal(0)
    elif remaining_hours is None:
        return None
    else:
        remaining = remaining_hours
    work = spent_hours + remaining
    if remaining == 0:
        percent = 100
    elif work <= 0:
        percent = 0
    else:
        percent = int((spent_hours / work * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return ProgressValues(work_hours=work, remaining_hours=remaining, percent=max(0, min(100, percent)))


def description_for_completion(existing: str | None, work_done: str, completed: bool) -> str | None:
    """The text to write as the description, or None. Only for a completed task whose description is empty."""
    if not completed or (existing or "").strip():
        return None
    return work_done.strip() or None
