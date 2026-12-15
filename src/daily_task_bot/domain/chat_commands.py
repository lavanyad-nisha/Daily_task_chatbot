"""Chat text commands. Pure: no I/O.

Only these commands are accepted. Anything else gets the help text, so the bot never guesses.

  HELP                         list the commands
  DSR                          open today's status form
  TASKS                        list your open tasks with numbers
  UPDATE [task] [hours] <work> record or change hours and work done for a task
  STATUS [task] [status id]    set the status for a task (from the approved list)
  PREVIEW                      show where today's saved entries would be routed
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from daily_task_bot.domain.durations import HOURS_HINT, leading_duration

HELP_TEXT = (
    "Commands:\n"
    "TASKS - list your open tasks with numbers\n"
    "UPDATE [task] [hours] [work done] - record or change a task's hours and work\n"
    "STATUS [task] [status id] - set a task's status\n"
    "DSR - open today's status form\n"
    "REASSIGN [task] - give a task to someone else\n"
    "DUE [task] - change a task's start and end date\n"
    "NEWTASK - add a task for work that was not assigned to you\n"
    "PREVIEW - show where today's saved entries would be routed\n"
    "HELP - show this list"
)


@dataclass(frozen=True)
class Command:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def parse_command(text: str) -> Command:
    parts = (text or "").strip().split()
    if not parts:
        return Command("HELP")
    word = parts[0].upper()

    if word in ("HELP", "DSR", "TASKS", "PREVIEW"):
        return Command(word)

    if word in ("UNLINK", "LINKED"):
        return Command(word)

    if word in ("LINK", "ROUTE") and (shown := _list_request(word, parts[1:])) is not None:
        return shown

    if word in ("LINK", "ROUTE", "UNROUTE"):
        rest = parts[1:]
        refresh = len(rest) > 1 and rest[-1].casefold() == "refresh"
        if refresh:
            rest = rest[:-1]
        query = " ".join(rest).strip()
        if not query:
            return Command("ERROR", error=f"Use: {word} [name or ID]")
        return Command(word, {"query": query, "refresh": refresh})

    if word == "UPDATE" and len(parts) == 2:  # UPDATE [task] alone opens the form for that task
        number = _task_number(parts[1])
        if number is None:
            return Command("ERROR", error="Use the task ID (for example 2232) or its number from TASKS.")
        return Command("UPDATE_FORM", {"task": number})

    if word in ("NEWTASK", "ADDTASK"):  # words after it pre-fill the title: NEWTASK BRD discussion for L&T
        return Command("NEWTASK", {"title": " ".join(parts[1:])})

    if word in ("REASSIGN", "DUE", "DATE", "DATES"):
        name = "REASSIGN" if word == "REASSIGN" else "DUE"
        number = _task_number(parts[1]) if len(parts) == 2 else None
        if number is None:
            return Command("ERROR", error=f"Use: {name} [task], with the task ID (for example 2232) "
                                          "or its number from TASKS.")
        return Command(name, {"task": number})

    if word == "UPDATE":
        if len(parts) < 4:
            return Command("ERROR", error="Use: UPDATE [task] [hours] [work done]")
        task = _task_number(parts[1])
        found = leading_duration(parts[2:])  # 1.5, 1h 20m, 80 min, 1:20 ...
        hours, used = found if found else (None, 1)
        work = " ".join(parts[2 + used:]).strip()
        if task is None:
            return Command("ERROR", error="The task number must be a whole number from TASKS.")
        if hours is None or not Decimal("0") < hours <= Decimal("24"):
            return Command("ERROR", error=f"Hours must be a time above 0 and at most 24 ({HOURS_HINT}).")
        if not work:
            return Command("ERROR", error="A work description is required.")
        return Command("UPDATE", {"task": task, "hours": hours, "work": work})

    if word == "STATUS":
        if len(parts) != 3:
            return Command("ERROR", error="Use: STATUS [task] [status id]")
        task = _task_number(parts[1])
        if task is None or not parts[2].isdigit():
            return Command("ERROR", error="Use numbers only: STATUS [task] [status id]")
        return Command("STATUS", {"task": task, "status_id": int(parts[2])})

    if word == "CLOCK":  # bot admins only, private chat; see services/time_simulator.py
        if len(parts) == 1:
            return Command("CLOCK", {"time": None})
        if len(parts) == 2 and _is_clock_time(parts[1]):
            return Command("CLOCK", {"time": parts[1]})
        return Command("ERROR", error="Use: CLOCK HH:MM, for example CLOCK 09:30 (24-hour, IST).")

    return Command("HELP", error="Sorry, I did not understand that.")


def _is_clock_time(value: str) -> bool:
    return re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) is not None


def _list_request(word: str, rest: list[str]) -> Command | None:
    """LINK / ROUTE with no name: show the numbered list. LINK 3: pick number 3 from it.

    LIST_PROJECTS carries {"for": "LINK" or "ROUTE", "page": n, "refresh": bool}; PICK_PROJECT carries
    {"for": ..., "number": n}. Anything else (a project name) returns None and is parsed as before.
    """
    refresh = bool(rest) and rest[-1].casefold() == "refresh"
    if refresh:
        rest = rest[:-1]
    if not rest:
        return Command("LIST_PROJECTS", {"for": word, "page": 1, "refresh": refresh})
    if len(rest) == 2 and rest[0].casefold() == "page" and rest[1].isdigit():
        return Command("LIST_PROJECTS", {"for": word, "page": max(int(rest[1]), 1), "refresh": refresh})
    if len(rest) == 1 and rest[0].isdigit():
        return Command("PICK_PROJECT", {"for": word, "number": int(rest[0]), "refresh": refresh})
    return None


def _task_number(value: str) -> int | None:
    digits = value[1:] if value.startswith("#") else value  # accept "#3102" as well as "3102"
    return int(digits) if digits.isdigit() and int(digits) >= 1 else None
