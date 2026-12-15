"""Reading an amount of time that an employee typed. Pure: no I/O.

A bare number means hours, as it always did (1.5, 2, 0.25). Minutes are accepted as well:

    1h 20m   1 h 20 mins   1hr20min   1 hour and 20 minutes   80 min   45m   1:20   1.5h

The result is hours with two decimals (1h 20m is 1.33), which is what the database stores. Anything else
returns None, so the caller reports it. The caller still checks the range (above 0, at most 24).
"""

import re
from decimal import ROUND_HALF_UP, Decimal

HOURS_HINT = "for example 1.5, 1h 20m or 80 min"

_MAX_LENGTH = 40
_NUM = r"(\d+(?:\.\d+)?|\.\d+)"
_PLAIN = re.compile(rf"^-?{_NUM}$")  # a minus is read, so the caller can say "above 0"
_CLOCK = re.compile(r"^(\d+):(\d{1,2})$")
_UNITS = re.compile(
    rf"^(?:{_NUM}\s*(?:hours|hour|hrs|hr|h))?\s*(?:{_NUM}\s*(?:minutes|minute|mins|min|m))?$"
)
_TWO = Decimal("0.01")


def _clean(raw: str) -> str:
    text = raw.strip().lower()
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)  # 1,5 is 1.5
    text = re.sub(r"\band\b|&|,", " ", text)  # "1 hour and 20 minutes", "1h, 20m"
    return re.sub(r"\s+", " ", text).strip()


def parse_hours(raw: str | None) -> Decimal | None:
    """The time in hours (two decimals), or None when the text is not a time."""
    if raw is None or len(raw) > _MAX_LENGTH:
        return None
    text = _clean(raw)
    if not text:
        return None
    value: Decimal | None = None
    if _PLAIN.match(text):
        value = Decimal(text)
    elif match := _CLOCK.match(text):
        minutes = int(match.group(2))
        if minutes < 60:
            value = Decimal(int(match.group(1))) + Decimal(minutes) / 60
    elif match := _UNITS.match(text):
        hours, minutes = match.group(1), match.group(2)
        value = (Decimal(hours) if hours else Decimal(0)) + (Decimal(minutes) / 60 if minutes else Decimal(0))
    if value is None:
        return None
    return value.quantize(_TWO, rounding=ROUND_HALF_UP)


def leading_duration(words: list[str], limit: int = 4) -> tuple[Decimal, int] | None:
    """The time at the start of a command's words, and how many words it used.

    For `UPDATE 3 1 h 20 min fixed login` the words after the task are `1 h 20 min fixed login`: the time is
    1.33 and it used 4 words. The longest run of words that reads as a time wins."""
    for count in range(min(limit, len(words)), 0, -1):
        hours = parse_hours(" ".join(words[:count]))
        if hours is not None:
            return hours, count
    return None
