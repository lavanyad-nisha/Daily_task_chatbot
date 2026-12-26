"""Google Chat DSR card and form parsing. Pure: no I/O.

Card structure follows the Chat API cardsV2 format. Each assigned task gets:
- hours (text input, parsed as a decimal, blank = not worked today)
- work description (multi-line text input)
- remaining hours (number, optional): written to OpenProject's Remaining work, Work and % Complete
- remaining work (multi-line note, optional)
- status (dropdown of approved statuses, "No change" by default)
- due date (date picker, filled with the current due date; a different date changes it in OpenProject)

Form input names encode the work package ID, so the submission can be mapped back exactly.
"""

import html
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from daily_task_bot.domain.durations import HOURS_HINT, parse_hours
from daily_task_bot.domain.sync_mapping import MAX_PROOF_LENGTH

SUBMIT_FUNCTION = "submit_dsr"
SET_DATES_FUNCTION = "set_dates"
REASSIGN_FUNCTION = "reassign_task"  # the Reassign button on the REASSIGN [task] card
NO_CHANGE = ""


def hours_field(wp_id: int) -> str:
    return f"hours_{wp_id}"


def work_field(wp_id: int) -> str:
    return f"work_{wp_id}"


def remaining_field(wp_id: int) -> str:
    return f"remaining_{wp_id}"


def remaining_hours_field(wp_id: int) -> str:
    return f"remhours_{wp_id}"


def status_field(wp_id: int) -> str:
    return f"status_{wp_id}"


def percent_field(wp_id: int) -> str:
    """Completed %: the box whose value is written to OpenProject's % Complete."""
    return f"pct_{wp_id}"


def remaining_percent_field(wp_id: int) -> str:
    """Remaining %: optional; with no Completed % it means 100 minus this."""
    return f"rempct_{wp_id}"


def proof_field(wp_id: int) -> str:
    """Proof link: a link (or any text) for a failed test or a blocker; posted as a comment on the task."""
    return f"proof_{wp_id}"


def due_field(wp_id: int) -> str:
    return f"due_{wp_id}"


def start_field(wp_id: int) -> str:
    return f"start_{wp_id}"


def assignee_field(wp_id: int) -> str:
    return f"assignee_{wp_id}"


def _date_picker(name: str, label: str, current: date | None) -> dict[str, Any]:
    picker: dict[str, Any] = {"name": name, "label": label, "type": "DATE_ONLY"}
    if current:
        picker["valueMsEpoch"] = str(int(datetime(current.year, current.month, current.day,
                                                  tzinfo=UTC).timestamp() * 1000))
    return {"dateTimePicker": picker}


def dates_section(task: "CardTask") -> dict[str, Any]:
    """The small "Due" row under a task. Folded away until opened; open, it shows the start date on the left
    and the end (due) date on the right, each set to what the task has now (blank when it has none).
    The Set button sends the picked dates to OpenProject at once, for this task only, without submitting the
    form. A date picked differently from what the task has is also changed when the form is submitted."""
    return {"header": f"Due · {due_label(task.due_date).removeprefix('due ')}", "collapsible": True,
            "uncollapsibleWidgetsCount": 0, "widgets": _dates_widgets(task)}


def _dates_widgets(task: "CardTask", in_place: bool = False) -> list[dict[str, Any]]:
    """The start and end pickers side by side and the Set button. `in_place` (the DUE [task] card) makes Set
    replace that card with the new dates instead of answering with a message."""
    wp = task.work_package_id
    columns = {"columns": {"columnItems": [
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
            _date_picker(start_field(wp), "Start date", task.start_date)]},
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
            _date_picker(due_field(wp), "End date", task.due_date)]},
    ]}}
    parameters = [{"key": "task", "value": str(wp)}, {"key": SHOWN_DATES_PARAM, "value": encode_shown_dates([task])}]
    if in_place:
        parameters.append({"key": "view", "value": "card"})
    set_button = {"buttonList": {"buttons": [{
        "text": "Set", "onClick": {"action": {"function": SET_DATES_FUNCTION, "parameters": parameters}}}]}}
    return [columns, set_button]


SHOWN_DATES_PARAM = "shown_dates"
SINGLE_TASK_PARAM = "single_task"  # on the Save of the UPDATE [task] form: the reply must not list other tasks


def encode_shown_dates(tasks: list["CardTask"]) -> str:
    """The start and end dates each task had when the form was built: "wp:start:end,..." ("" = none).

    Sent back with the button, so only dates the person actually changed on the form are sent. Without it, a
    form opened earlier would put back dates someone else changed in OpenProject since."""
    return ",".join(f"{t.work_package_id}:{t.start_date or ''}:{t.due_date or ''}" for t in tasks)


def decode_shown_dates(value: str | None) -> dict[int, tuple[date | None, date | None]]:
    shown: dict[int, tuple[date | None, date | None]] = {}
    for item in (value or "").split(","):
        parts = item.split(":")
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        try:
            shown[int(parts[0])] = tuple(date.fromisoformat(p) if p else None for p in parts[1:])  # type: ignore[assignment]
        except ValueError:
            continue
    return shown


def changed_picks(picked: dict[int, tuple[date | None, date | None]],
                  shown: dict[int, tuple[date | None, date | None]]
                  ) -> dict[int, tuple[date | None, date | None]]:
    """Only the dates changed on the form. A task the form did not record is left alone."""
    out: dict[int, tuple[date | None, date | None]] = {}
    for wp, (start, end) in picked.items():
        if wp not in shown:
            continue
        old_start, old_end = shown[wp]
        start = start if start != old_start else None
        end = end if end != old_end else None
        if start is not None or end is not None:
            out[wp] = (start, end)
    return out


def date_from_inputs(form_inputs: dict[str, Any], name: str) -> date | None:
    """The date picked in one picker, or None when it was left empty.

    Chat sends a date-only pick as milliseconds since the epoch. Half a day is added before the date is
    read, so a value at midnight in either UTC or local time lands on the day that was picked."""
    raw = (form_inputs.get(name) or {}).get("dateInput") or {}
    ms = raw.get("msSinceEpoch")
    if ms in (None, ""):
        return None
    try:
        return datetime.fromtimestamp((int(ms) + 12 * 3600 * 1000) / 1000, tz=UTC).date()
    except (ValueError, OverflowError, OSError):
        raise ValueError("not a date") from None


def due_from_inputs(form_inputs: dict[str, Any], wp_id: int) -> date | None:
    return date_from_inputs(form_inputs, due_field(wp_id))


@dataclass(frozen=True)
class CardTask:
    work_package_id: int
    subject: str
    status_name: str
    due_date: date | None = None
    group: str | None = None  # "OVERDUE", "DUE_SOON" or "NO_DUE" (task_window); None = one plain list
    client: str | None = None  # the top-level project (for example GPL); None = not grouped by client
    sub_project: str | None = None  # the task's own project when it sits under the client (heading: "client > project")
    lock_version: int | None = None  # used to ask OpenProject which statuses this task may move to
    status_ids: tuple[int, ...] | None = None  # statuses OpenProject allows for this task; None = unknown
    start_date: date | None = None


REMAINING_HOURS_LABEL = "Remaining hours (number, optional)"
REMAINING_NOTE_LABEL = "Remaining work (note)"
OVERDUE_HEADER = "Overdue"
NO_DUE_HEADER = "No due date"


def due_label(day: date | None) -> str:
    return f"due {day.day} {day.strftime('%b')}" if day else "no due date"


def due_soon_header(window_days: int) -> str:
    return f"Due in the next {window_days} days"


def task_sections(tasks: list[CardTask], soon_header: str = "Due soon"
                  ) -> list[tuple[str | None, list[CardTask]]]:
    """Group tasks for display, keeping their order: overdue, then due soon, then no due date.

    Tasks without a group come back as one section with no header.
    """
    overdue = [t for t in tasks if t.group == "OVERDUE"]
    soon = [t for t in tasks if t.group == "DUE_SOON"]
    no_due = [t for t in tasks if t.group == "NO_DUE"]
    other = [t for t in tasks if t.group not in ("OVERDUE", "DUE_SOON", "NO_DUE")]
    sections: list[tuple[str | None, list[CardTask]]] = []
    if overdue:
        sections.append((OVERDUE_HEADER, overdue))
    if soon:
        sections.append((soon_header, soon))
    if no_due:
        sections.append((NO_DUE_HEADER, no_due))
    if other:
        sections.append((None, other))
    return sections


def project_heading(client: str | None, sub_project: str | None) -> str | None:
    """The heading a group of tasks sits under: the project title, with its client in front when the project
    is a sub-project ("GPL › Phase 2"). None when the task has no project."""
    if not client:
        return None
    return f"{client} › {sub_project}" if sub_project else client


def project_sections(tasks: list[CardTask], soon_header: str = "Due soon"
                     ) -> list[tuple[str | None, list[tuple[str | None, list[CardTask]]]]]:
    """Tasks grouped under their project heading in order of first appearance, each split into its date
    sections. The heading names the project once, so the tasks themselves carry no project label."""
    projects: dict[str | None, list[CardTask]] = {}
    for task in tasks:
        projects.setdefault(project_heading(task.client, task.sub_project), []).append(task)
    return [(heading, task_sections(group, soon_header)) for heading, group in projects.items()]
@dataclass(frozen=True)
class StatusChoice:
    status_id: int
    name: str


# Chat allows 100 widgets per card and silently drops every section past that, the Submit button included.
# It refuses a message over 32,000 bytes.
MAX_CARD_WIDGETS = 100
MAX_CARD_BYTES = 30_000
_FIXED_WIDGETS = 3  # greeting, the "more tasks" note, the Submit button
_WIDGETS_PER_TASK = 15  # the task line, three rows of two boxes (with their column holders), the start and end date pickers, the Set button
_FORM_PRIORITY = {"OVERDUE": 0, "DUE_SOON": 1, "NO_DUE": 2}


def fit_form(tasks: list[CardTask], saved_ids: frozenset[int] = frozenset()
             ) -> tuple[list[CardTask], list[CardTask]]:
    """(tasks that fit on the DSR form, in their own order; the same tasks, most important first).

    Tasks already reported today come first, then overdue, due soon, and no due date.
    """
    ranked = sorted(tasks, key=lambda t: (t.work_package_id not in saved_ids,
                                          _FORM_PRIORITY.get(t.group or "", 3), t.due_date or date.max))
    chosen: list[CardTask] = []
    headings: set[tuple] = set()
    for task in ranked:
        with_this = headings | {(project_heading(task.client, task.sub_project), task.group)}
        if _FIXED_WIDGETS + _WIDGETS_PER_TASK * (len(chosen) + 1) + len(with_this) > MAX_CARD_WIDGETS:
            break
        chosen.append(task)
        headings = with_this
    ids = {t.work_package_id for t in chosen}
    return [t for t in tasks if t.work_package_id in ids], chosen


def choices_for(task: "CardTask", status_choices: list[StatusChoice]) -> list[StatusChoice]:
    """The status options for one task: only those OpenProject allows for it (a User story has more than a
    Task). When OpenProject's list is unknown, the general approved list is used."""
    if task.status_ids is None:
        return status_choices
    return [c for c in status_choices if c.status_id in task.status_ids]


def _text(value: str) -> dict[str, Any]:
    return {"textParagraph": {"text": value}}


# Mid-tone colours, readable on both the light and the dark Chat theme. Chat allows colour only inside
# text. The greeting has no colour, so Chat picks its own readable text colour.
COLOR_NOTE = "#718096"      # grey
COLOR_OVERDUE = "#C05621"   # muted orange
COLOR_SOON = "#3182CE"      # muted blue


def _styled(text: str, color: str | None = None, bold: bool = False) -> str:
    """Chat text formatting. The text is escaped first, so names and subjects cannot add markup."""
    out = html.escape(text, quote=False)
    if bold:
        out = f"<b>{out}</b>"
    if color:
        out = f'<font color="{color}">{out}</font>'
    return out


def _styled_text(text: str, color: str | None = None, bold: bool = False) -> dict[str, Any]:
    return _text(_styled(text, color, bold))


def closed_form(message: str) -> dict[str, Any]:
    """Replace a submitted form (the clicked message) with the confirmation text, so it cannot be sent twice.

    actionResponse UPDATE_MESSAGE tells Chat to update the message that holds the button instead of
    posting a new one (api/addon.py turns it into updateMessageAction for add-on events). The empty
    cardsV2 removes the form.
    """
    return {"actionResponse": {"type": "UPDATE_MESSAGE"}, "text": message, "cardsV2": []}


def build_dsr_card(
    *, employee_name: str, dsr_date: date, tasks: list[CardTask], status_choices: list[StatusChoice],
    window_days: int = 7, prefill: dict[int, dict[str, str | None]] | None = None,
    openproject_url: str | None = None, hidden: int = 0,
) -> dict[str, Any]:
    """A cardsV2 message asking for today's DSR. Returns the message body.

    Tasks are grouped by client (for example GPL, L&T). Under each client, overdue tasks, tasks due
    soon and tasks with no due date get their own headings. Tasks with no due date can be updated too.
    """
    intro: list[dict[str, Any]] = [_styled_text(
        f"Hi {employee_name}, please submit your work for {dsr_date.isoformat()}. "
        "Leave hours blank for tasks you did not work on."
    )]
    if not tasks:
        intro.append(_text("You have no open tasks assigned to you."))
    if prefill:
        intro.append(_text("Tasks you already reported today are filled in. Add the rest, then submit."))
    if hidden:
        intro.append(_text(f"{hidden} more open {'task is' if hidden == 1 else 'tasks are'} not on this form, because "
                           "Chat limits its size. Type TASKS to see them all, then UPDATE and the task number "
                           "to fill one in."))
    sections: list[dict[str, Any]] = [{"widgets": intro}]
    prefill = prefill or {}
    for heading, date_sections in project_sections(tasks, due_soon_header(window_days)):
        first = True
        for header, group in date_sections:
            for index, task in enumerate(group):
                wp = task.work_package_id
                saved = prefill.get(wp, {})
                detail = f"{task.status_name}, {due_label(task.due_date)}" if task.group else task.status_name
                text = _styled(task.subject, bold=True) + " " + _styled(f"({detail})", COLOR_NOTE)
                widgets: list[dict[str, Any]] = [{"decoratedText": {"topLabel": f"#{wp}", "text": text}}]
                widgets += task_boxes(task, saved, status_choices)
                if header and index == 0:  # a coloured heading inside the section, which Chat renders as formatted text
                    colour = {OVERDUE_HEADER: COLOR_OVERDUE, NO_DUE_HEADER: COLOR_NOTE}.get(header, COLOR_SOON)
                    widgets.insert(0, _styled_text(header, colour, bold=True))
                section: dict[str, Any] = {"widgets": widgets}
                if heading and first:  # the project title heads the first section of its tasks
                    section["header"] = heading
                first = False
                sections.append(section)
                sections.append(dates_section(task))  # the small "Due" row: start and end date
    if tasks:
        sections.append({"widgets": [{"buttonList": {"buttons": [{
            "text": "Submit DSR",
            "onClick": {"action": {"function": SUBMIT_FUNCTION,
                                   "parameters": [{"key": "dsr_date", "value": dsr_date.isoformat()},
                                                  {"key": SHOWN_DATES_PARAM, "value": encode_shown_dates(tasks)}]}},
        }]}}]})
    return {"cardsV2": [{"cardId": "dsr-form", "card": {
        "header": {"title": "Daily status report",
                   "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": sections,
    }}]}


@dataclass
class ParsedEntry:
    work_package_id: int
    hours: Decimal
    work_done: str
    remaining_work: str | None
    new_status_id: int | None
    remaining_hours: Decimal | None = None
    percent_complete: int | None = None
    proof_link: str | None = None


def parse_percent(raw: str) -> int | None:
    """A whole percent from 0 to 100 ("60", "60%", "60.0"), or None when it is not one."""
    text = raw.strip().rstrip("%").strip().replace(",", ".")
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or value != value.to_integral_value() or not 0 <= value <= 100:
        return None
    return int(value)


def percent_from_inputs(form_inputs: dict[str, Any], wp: int) -> tuple[int | None, str | None]:
    """The Completed % for a task, and an error text when the two percent boxes are not usable.

    Completed % is what is written to OpenProject. Remaining % is optional: alone it means Completed = 100 minus
    it; with both, they must add up to 100."""
    raw_done = _value(form_inputs, percent_field(wp))
    raw_left = _value(form_inputs, remaining_percent_field(wp))
    done = parse_percent(raw_done) if raw_done else None
    left = parse_percent(raw_left) if raw_left else None
    if raw_done and done is None:
        return None, f"completed percent for #{wp} must be a whole number from 0 to 100"
    if raw_left and left is None:
        return None, f"remaining percent for #{wp} must be a whole number from 0 to 100"
    if done is not None and left is not None and done + left != 100:
        return None, f"completed and remaining percent for #{wp} must add up to 100"
    if done is None and left is not None:
        done = 100 - left
    return done, None


@dataclass
class ParsedForm:
    entries: list[ParsedEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Every date picked, by task: (start, end). The caller keeps only those that differ from the task.
    picked_dates: dict[int, tuple[date | None, date | None]] = field(default_factory=dict)


def _value(form_inputs: dict[str, Any], name: str) -> str:
    raw = form_inputs.get(name) or {}
    values = (raw.get("stringInputs") or {}).get("value") or []
    return str(values[0]).strip() if values else ""


def _text_input(name: str, label: str, kind: str, value: str | None) -> dict[str, Any]:
    """A text box, pre-filled with the value already saved for today when there is one."""
    box: dict[str, Any] = {"name": name, "label": label, "type": kind}
    if value:
        box["value"] = value
    return box


def parse_dsr_form(form_inputs: dict[str, Any], allowed_status_ids: frozenset[int]) -> ParsedForm:
    """Turn submitted form inputs into entries. Rows with blank or 0 hours are skipped, not errors:
    0 means the task was not worked on today."""
    result = ParsedForm()
    wp_ids = sorted({
        int(name.split("_", 1)[1]) for name in form_inputs
        if name.startswith("hours_") and name.split("_", 1)[1].isdigit()
    })
    for wp in wp_ids:
        picks: list[date | None] = []
        for label, name in (("start", start_field(wp)), ("end", due_field(wp))):
            try:
                picked = date_from_inputs(form_inputs, name)
            except ValueError:
                result.errors.append(f"{label} date for #{wp} is not a valid date")
                picked = None
            if picked is not None and not date(2000, 1, 1) <= picked <= date(2100, 12, 31):
                result.errors.append(f"{label} date for #{wp} must be between 2000 and 2100")
                picked = None
            picks.append(picked)
        if any(picks):
            result.picked_dates[wp] = (picks[0], picks[1])
        raw_hours = _value(form_inputs, hours_field(wp))
        if not raw_hours:
            continue
        hours = parse_hours(raw_hours)
        if hours is None:
            result.errors.append(f"hours for #{wp} must be a number or a time ({HOURS_HINT})")
            continue
        if hours == 0:
            continue
        if not hours.is_finite() or not Decimal(0) < hours <= Decimal(24):
            result.errors.append(f"hours for #{wp} must be above 0 and at most 24")
            continue
        description = _value(form_inputs, work_field(wp))
        if not description:
            result.errors.append(f"work description for #{wp} is required")
            continue
        raw_status = _value(form_inputs, status_field(wp))
        status_id: int | None = None
        if raw_status and raw_status != NO_CHANGE:
            if not raw_status.isdigit() or int(raw_status) not in allowed_status_ids:
                result.errors.append(f"status for #{wp} is not an approved choice")
                continue
            status_id = int(raw_status)
        remaining = _value(form_inputs, remaining_field(wp)) or None
        remaining_hours: Decimal | None = None
        raw_remaining = _value(form_inputs, remaining_hours_field(wp))
        if raw_remaining:
            remaining_hours = parse_hours(raw_remaining)
            if remaining_hours is None or not remaining_hours.is_finite() or not Decimal(0) <= remaining_hours <= Decimal(9999):
                result.errors.append(f"remaining hours for #{wp} must be a number from 0 to 9999")
                continue
        percent, percent_error = percent_from_inputs(form_inputs, wp)
        if percent_error:
            result.errors.append(percent_error)
            continue
        proof = _value(form_inputs, proof_field(wp))
        if len(proof) > MAX_PROOF_LENGTH:
            result.errors.append(f"proof link for #{wp} is too long (at most {MAX_PROOF_LENGTH} characters)")
            continue
        result.entries.append(ParsedEntry(wp, hours, description, remaining, status_id, remaining_hours, percent,
                                          proof or None))
    return result


# ---- check-and-save form for a free-text update (services/free_text.py) ----------------------

CONFIRM_UPDATE_FUNCTION = "confirm_update"
CANCEL_UPDATE_FUNCTION = "cancel_update"


def build_update_card(*, task: CardTask, dsr_date: date, hours: Decimal | None, work_done: str | None,
                      status_id: int | None, requested_status: str | None,
                      status_choices: list[StatusChoice]) -> dict[str, Any]:
    """A pre-filled form for one task. Nothing is saved until the person presses Save."""
    wp = task.work_package_id
    widgets: list[dict[str, Any]] = [
        _text("Please check this update. Nothing is saved until you press Save."),
        {"decoratedText": {"topLabel": f"#{wp}", "text": f"{task.subject} ({task.status_name})"}},
        {"textInput": {"name": hours_field(wp), "label": "Hours worked today", "type": "SINGLE_LINE",
                       "value": "" if hours is None else format(hours.normalize(), "f")}},
        {"textInput": {"name": work_field(wp), "label": "Work done", "type": "MULTIPLE_LINE",
                       "value": work_done or ""}},
    ]
    if status_choices:
        items = [{"text": "No change", "value": NO_CHANGE, "selected": status_id is None}] + [
            {"text": c.name, "value": str(c.status_id), "selected": c.status_id == status_id}
            for c in status_choices
        ]
        widgets.append({"selectionInput": {"name": status_field(wp), "label": "New status",
                                           "type": "DROPDOWN", "items": items}})
    if requested_status:
        allowed = ", ".join(c.name for c in status_choices)
        widgets.append(_text(
            f"\"{requested_status}\" is not a status you can set. "
            + (f"Choose one of: {allowed}." if allowed else "Status changes are not enabled yet.")))
    params = [{"key": "dsr_date", "value": dsr_date.isoformat()}, {"key": "task", "value": str(wp)}]
    widgets.append({"buttonList": {"buttons": [
        {"text": "Save", "onClick": {"action": {"function": CONFIRM_UPDATE_FUNCTION, "parameters": params}}},
        {"text": "Cancel", "onClick": {"action": {"function": CANCEL_UPDATE_FUNCTION, "parameters": params}}},
    ]}})
    return {"cardsV2": [{"cardId": f"update-{wp}", "card": {
        "header": {"title": "Task update"},
        "sections": [{"widgets": widgets}],
    }}]}


# ---- the standard task layout, shared by every form that edits one task --------------------------------------
#   row 1:  Hours worked | Pending hours
#   row 2:  Description  | Status          (a dropdown is half width, so it never fills the card)
#   foot:   Due date, Reassign, + Add task (left)      Previous, Next, Save (right corner)

MAX_ITEM_TEXT = 36  # a dropdown item longer than this is cut, so the list stays narrow


def short_text(text: str, limit: int = MAX_ITEM_TEXT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _half(widget: dict[str, Any], *, centered: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [widget]}
    if centered:
        item["verticalAlignment"] = "CENTER"
    return item


def _pair(left: dict[str, Any], right: dict[str, Any], *, center_right: bool = False) -> dict[str, Any]:
    """Two widgets side by side with a small gap."""
    return {"columns": {"columnItems": [_half(left), _half(right, centered=center_right)]}}


def button_row(buttons: list[dict[str, Any]], *, right: bool = False) -> dict[str, Any]:
    """A row of buttons; `right` puts it in the right-hand corner."""
    row: dict[str, Any] = {"buttonList": {"buttons": buttons}}
    if right:
        row["horizontalAlignment"] = "END"
    return row


def task_boxes(task: "CardTask", saved: dict[str, str | None], status_choices: list["StatusChoice"]
               ) -> list[dict[str, Any]]:
    """The boxes of one task in the standard layout: hours worked and pending hours on the first row, the
    description and the status on the second. Boxes are filled with what is already saved for today."""
    wp = task.work_package_id
    saved_status = saved.get("status")
    items = [{"text": "No change", "value": NO_CHANGE, "selected": saved_status is None}] + [
        {"text": short_text(c.name), "value": str(c.status_id), "selected": str(c.status_id) == saved_status}
        for c in choices_for(task, status_choices)]
    return [
        _pair({"textInput": _text_input(hours_field(wp), "Hours worked", "SINGLE_LINE", saved.get("hours"))},
              {"textInput": _text_input(remaining_hours_field(wp), "Pending hours", "SINGLE_LINE",
                                        saved.get("remaining_hours"))}),
        _pair({"textInput": _text_input(percent_field(wp), "Completed %", "SINGLE_LINE", saved.get("percent"))},
              {"textInput": _text_input(remaining_percent_field(wp), "Remaining % (optional)", "SINGLE_LINE",
                                        None if saved.get("percent") is None
                                        else str(100 - int(saved["percent"])))}),
        _pair({"textInput": _text_input(work_field(wp), "Description", "MULTIPLE_LINE", saved.get("work"))},
              {"selectionInput": {"name": status_field(wp), "label": "Status", "type": "DROPDOWN",
                                  "items": items}}),
        {"textInput": _text_input(proof_field(wp), "Proof link (failed test / blocker)", "SINGLE_LINE",
                                  saved.get("proof"))},
    ]


@dataclass
class ParsedUpdate:
    hours: Decimal | None = None
    work_done: str | None = None
    status_id: int | None = None
    errors: list[str] = field(default_factory=list)


def parse_update_form(form_inputs: dict[str, Any], wp: int, allowed_status_ids: frozenset[int]) -> ParsedUpdate:
    """Read the check-and-save form. Blank fields mean 'no change'."""
    result = ParsedUpdate()
    raw_hours = _value(form_inputs, hours_field(wp))
    if raw_hours:
        hours = parse_hours(raw_hours)
        if hours is None or not Decimal(0) < hours <= Decimal(24):
            result.errors.append(f"hours must be a time above 0 and at most 24 ({HOURS_HINT})")
        else:
            result.hours = hours
    result.work_done = _value(form_inputs, work_field(wp)) or None
    raw_status = _value(form_inputs, status_field(wp))
    if raw_status and raw_status != NO_CHANGE:
        if not raw_status.isdigit() or int(raw_status) not in allowed_status_ids:
            result.errors.append("the status is not an approved choice")
        else:
            result.status_id = int(raw_status)
    return result


def build_task_form_card(
    *, employee_name: str, dsr_date: date, task: CardTask, status_choices: list[StatusChoice],
    saved: dict[str, str | None] | None = None, openproject_url: str | None = None,
) -> dict[str, Any]:
    """A form for one task, opened by UPDATE [task]. Save submits it into today's DSR, like the DSR form.

    Boxes are pre-filled with what is already saved for the task. A blank box keeps the saved value.
    """
    saved = saved or {}
    wp = task.work_package_id
    widgets: list[dict[str, Any]] = [
        _styled_text(f"Hi {employee_name}, update this task for {dsr_date.isoformat()}. "
                     "Leave a box blank to keep what is already saved."),  # no colour: readable on both themes
        *([{"decoratedText": {"topLabel": "Project", "text": _styled(project_heading(task.client, task.sub_project))}}]
          if project_heading(task.client, task.sub_project) else []),
        {"decoratedText": {"topLabel": f"#{wp}",
                           "text": _styled(task.subject, bold=True) + " " + _styled(f"({task.status_name})",
                                                                                        COLOR_NOTE)}},
        *([_text('<a href="' + html.escape(f"{openproject_url.rstrip('/')}/work_packages/{wp}", quote=True)
                 + '">Open in OpenProject</a>')] if openproject_url else []),
        *task_boxes(task, saved, status_choices),
    ]
    save = button_row([{
        "text": "Save", "type": "FILLED",
        "onClick": {"action": {"function": SUBMIT_FUNCTION,
                               "parameters": [{"key": "dsr_date", "value": dsr_date.isoformat()},
                                              {"key": SHOWN_DATES_PARAM, "value": encode_shown_dates([task])},
                                              {"key": SINGLE_TASK_PARAM, "value": "1"}]}},
    }], right=True)
    return {"cardsV2": [{"cardId": f"task-form-{wp}", "card": {
        "header": {"title": f"Update task #{wp}",
                   "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": [{"widgets": widgets}, dates_section(task), {"widgets": [save]}],
    }}]}


# ---- one task per card, with Back / Save / Next ---------------------------------------------------------

PAGE_FUNCTION = "dsr_page"  # every button on a task card; the "do" parameter says what it does
PAGE_SAVE, PAGE_NEXT, PAGE_BACK, PAGE_FINISH, PAGE_OPEN = "save", "next", "back", "finish", "open"
PAGE_REASSIGN = "reassign"  # the Reassign button on the Reassign card
PAGE_NEWTASK = "newtask"  # the + Add task button: opens the Add a task card in place of the DSR card
PAGE_DUE = "due"  # the Due date button: opens the dates card for this task
PAGE_PICK = "pick"  # the Reassign button on the task card: opens the card with the list of people
PAGE_DATES = "dates"  # the Set dates button on the dates card
PAGE_ACTIONS = frozenset({PAGE_SAVE, PAGE_NEXT, PAGE_BACK, PAGE_FINISH, PAGE_OPEN, PAGE_REASSIGN, PAGE_NEWTASK,
                          PAGE_DUE, PAGE_PICK, PAGE_DATES})
MAX_ASSIGNEES = 99  # Chat shows at most 100 items in a dropdown, and one is the "Choose a person" line
COLOR_OK = "#2F855A"  # muted green
MAX_SUMMARY_TASKS = 10  # tasks named on the finish card


def _page_button(text: str, dsr_date: date, wp_id: int, action: str, task: "CardTask | None" = None,
                 filled: bool = False, typed: str = "") -> dict[str, Any]:
    """A button on a task card. A button that saves carries the dates the card showed, so only dates the person
    changed on the card are sent."""
    parameters = [{"key": "dsr_date", "value": dsr_date.isoformat()}, {"key": "task", "value": str(wp_id)},
                  {"key": "do", "value": action}]
    if task is not None:
        parameters.append({"key": SHOWN_DATES_PARAM, "value": encode_shown_dates([task])})
    if typed:
        parameters.append({"key": TYPED_PARAM, "value": typed})
    button: dict[str, Any] = {"text": text, "onClick": {"action": {"function": PAGE_FUNCTION,
                                                                    "parameters": parameters}}}
    if filled:
        button["type"] = "FILLED"
    return button


LIST_PAGE_FUNCTION = "project_list_page"


def build_project_list_card(*, command: str, heading: str, lines: list[str], page: int, pages: int) -> dict[str, Any]:
    """LINK / ROUTE list, one page, with Previous and Next buttons when there is more than one page.

    The buttons carry the command (LINK or ROUTE) and the page to show; the click redraws this card.
    """
    def button(text: str, target: int) -> dict[str, Any]:
        return {"text": text, "onClick": {"action": {"function": LIST_PAGE_FUNCTION, "parameters": [
            {"key": "for", "value": command}, {"key": "page", "value": str(target)}]}}}

    buttons = ([button("Previous", page - 1)] if page > 1 else []) + (
        [button("Next", page + 1)] if page < pages else [])
    widgets = [_text("<br>".join(html.escape(line, quote=False) for line in lines))]
    if buttons:
        widgets.append({"buttonList": {"buttons": buttons}})
    return {"cardsV2": [{"cardId": f"{command.lower()}-list", "card": {
        "header": {"title": heading, "subtitle": f"Page {page} of {pages}"},
        "sections": [{"widgets": widgets}],
    }}]}


def assignee_from_inputs(form_inputs: dict[str, Any], wp_id: int) -> int | None:
    """The OpenProject user ID picked in the Reassign dropdown, or None when nobody was picked."""
    value = _value(form_inputs, assignee_field(wp_id))
    return int(value) if value.isdigit() else None


def _task_line(task: CardTask, openproject_url: str | None = None) -> dict[str, Any]:
    """Project, task number, title and status on one line, with a small Open button when OpenProject is known."""
    wp = task.work_package_id
    heading = project_heading(task.client, task.sub_project)
    detail = f"{task.status_name}, {due_label(task.due_date)}" if task.group else task.status_name
    line: dict[str, Any] = {"topLabel": f"#{wp}" + (f"  ·  {heading}" if heading else ""),
                            "text": _styled(task.subject, bold=True) + " " + _styled(f"({detail})", COLOR_NOTE),
                            "wrapText": True}
    if openproject_url:
        line["button"] = {"text": "Open", "onClick": {"openLink": {
            "url": f"{openproject_url.rstrip('/')}/work_packages/{wp}"}}}
    return {"decoratedText": line}


def build_task_reassign_card(*, employee_name: str, dsr_date: date, task: CardTask,
                             people: list[tuple[int, str]], openproject_url: str | None = None,
                             note: str | None = None) -> dict[str, Any]:
    """The Reassign card opened from a task: pick a person, press Reassign. Only that button gives the task
    away, so nothing is given away by pressing Save or Next. Back returns to the task."""
    wp = task.work_package_id
    items = [{"text": "Choose a person", "value": "", "selected": True}] + [
        {"text": short_text(name), "value": str(user_id), "selected": False}
        for user_id, name in people[:MAX_ASSIGNEES]]
    widgets = [*_note_widget(note, False), _task_line(task, openproject_url),
               _pair({"selectionInput": {"name": assignee_field(wp), "label": "Give this task to",
                                         "type": "DROPDOWN", "items": items}},
                     button_row([_page_button("Reassign", dsr_date, wp, PAGE_REASSIGN, filled=True)]),
                     center_right=True),
               button_row([_page_button("Back", dsr_date, wp, PAGE_OPEN)], right=True)]
    return {"cardsV2": [{"cardId": f"reassign-page-{wp}", "card": {
        "header": {"title": "Reassign task", "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": [{"widgets": widgets}],
    }}]}


def build_task_dates_card(*, employee_name: str, dsr_date: date, task: CardTask,
                          openproject_url: str | None = None, note: str | None = None, typed: str = ""
                          ) -> dict[str, Any]:
    """The Due date card opened from a task: start and end date side by side, Set dates and Back. `typed` is what
    was in the task's boxes and not saved yet (encode_typed); both buttons carry it back."""
    wp = task.work_package_id
    columns = _dates_widgets(task)[0]
    widgets = [*_note_widget(note, False), _task_line(task, openproject_url), columns,
               button_row([_page_button("Back", dsr_date, wp, PAGE_OPEN, typed=typed),
                           _page_button("Set dates", dsr_date, wp, PAGE_DATES, task, filled=True, typed=typed)],
                          right=True)]
    return {"cardsV2": [{"cardId": f"dates-page-{wp}", "card": {
        "header": {"title": "Due date", "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": [{"widgets": widgets}],
    }}]}


def _action_row(dsr_date: date, wp: int, *, due: bool, reassign: bool, add_task: bool,
                task: "CardTask | None" = None) -> list[dict[str, Any]]:
    """The short buttons at the foot of every card, in one row: Due date, Reassign, + Add task. Each appears only
    when it can work. The row sits below Back / Save / Next, in the same place on every page."""
    buttons = []
    if due:
        buttons.append(_page_button("Due date", dsr_date, wp, PAGE_DUE, task))
    if reassign:
        buttons.append(_page_button("Reassign", dsr_date, wp, PAGE_PICK, task))
    if add_task:
        buttons.append(_page_button("+ Add task", dsr_date, wp, PAGE_NEWTASK, task))
    return [{"widgets": [{"buttonList": {"buttons": buttons}}]}] if buttons else []


def typed_values(form_inputs: dict[str, Any], wp_id: int) -> dict[str, str | None]:
    """What was typed in one task's boxes, in the shape of a saved entry. Used to keep the boxes filled when
    a save is refused, so the person fixes the value instead of typing everything again."""
    status = _value(form_inputs, status_field(wp_id))
    return {"hours": _value(form_inputs, hours_field(wp_id)) or None,
            "work": _value(form_inputs, work_field(wp_id)) or None,
            "remaining_hours": _value(form_inputs, remaining_hours_field(wp_id)) or None,
            "remaining": _value(form_inputs, remaining_field(wp_id)) or None,
            "percent": _value(form_inputs, percent_field(wp_id)) or None,
            "proof": _value(form_inputs, proof_field(wp_id)) or None,
            "remaining_percent": _value(form_inputs, remaining_percent_field(wp_id)) or None,
            "status": status if status and status != NO_CHANGE else None}


TYPED_PARAM = "typed"
TYPED_KEYS = ("hours", "work", "remaining_hours", "remaining", "percent", "proof", "remaining_percent", "status")
MAX_TYPED_BYTES = 10_000  # two buttons carry it, and Chat allows 32,000 bytes for the whole card
UNSAVED_NOTE = "What you typed is kept but not saved yet. Press Save on the task once the due date is set."


def encode_typed(values: dict[str, str | None]) -> str:
    """The unsaved boxes of one task for a button parameter. "" when there is nothing, or too much to carry."""
    kept = {k: v for k, v in values.items() if k in TYPED_KEYS and v}
    text = json.dumps(kept, ensure_ascii=False) if kept else ""
    return text if len(text.encode("utf-8")) <= MAX_TYPED_BYTES else ""


def decode_typed(text: str | None) -> dict[str, str | None] | None:
    try:
        raw = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(raw, dict) or not raw:
        return None
    return {k: str(raw[k]) if raw.get(k) else None for k in TYPED_KEYS}


def build_task_page_card(
    *, employee_name: str, dsr_date: date, task: CardTask, position: int, total: int, saved_count: int,
    status_choices: list[StatusChoice], saved: dict[str, str | None] | None = None, is_saved: bool = False,
    openproject_url: str | None = None, note: str | None = None, note_ok: bool = True,
    assignees: list[tuple[int, str]] | None = None, can_add_task: bool = False,
) -> dict[str, Any]:
    """One task of today's DSR on its own card. Save stores this task at once; Back and Next move between
    tasks and store whatever was typed first. Returns the message body."""
    saved = saved or {}
    wp = task.work_package_id
    progress = f"Task {position} of {total}  ·  {saved_count} saved"
    widgets: list[dict[str, Any]] = [_styled_text(progress, COLOR_NOTE)]
    if note:
        lines = "<br>".join(_styled(line, COLOR_OK if note_ok else COLOR_OVERDUE) for line in note.split("\n"))
        widgets.append(_text(lines))
    elif is_saved:
        widgets.append(_styled_text("✓ Reported today. Change a box and press Save to update it.", COLOR_OK))
    widgets.append(_task_line(task, openproject_url))
    widgets += task_boxes(task, saved, status_choices)
    buttons = []  # Previous, Next (or Finish) and Save: Save, the main button, in the right-hand corner
    if position > 1:
        buttons.append(_page_button("Previous", dsr_date, wp, PAGE_BACK, task))
    buttons.append(_page_button("Next" if position < total else "Finish", dsr_date, wp,
                                PAGE_NEXT if position < total else PAGE_FINISH, task))
    buttons.append(_page_button("Save", dsr_date, wp, PAGE_SAVE, task, filled=True))
    return {"cardsV2": [{"cardId": f"dsr-task-{wp}", "card": {
        "header": {"title": "Daily status report", "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": [{"widgets": widgets},
                     *_action_row(dsr_date, wp, due=True, reassign=bool(assignees), add_task=can_add_task,
                                  task=task),
                     {"widgets": [button_row(buttons, right=True)]}],
    }}]}


def build_dsr_summary_card(
    *, employee_name: str, dsr_date: date, total: int, saved_count: int, missing: list[CardTask],
    last_task_id: int | None, note: str | None = None, can_add_task: bool = False,
) -> dict[str, Any]:
    """The last card: how many tasks are saved and which are not filled in yet, with a way back."""
    if total == 0:
        widgets = [_text("You have no open tasks assigned to you.")]
    else:
        widgets = [_styled_text(f"{saved_count} of {total} tasks saved for {dsr_date.isoformat()}.", bold=True)]
        if missing:
            shown = missing[:MAX_SUMMARY_TASKS]
            listed = "<br>".join(f"#{t.work_package_id} {html.escape(t.subject, quote=False)}" for t in shown)
            more = f"<br>and {len(missing) - len(shown)} more" if len(missing) > len(shown) else ""
            widgets.append(_text("Not filled in yet:<br>" + listed + more))
        else:
            widgets.append(_text("Every task on your list has been reported. Thank you."))
    if note:
        widgets.insert(0, _text("<br>".join(_styled(line, COLOR_OK) for line in note.split("\n"))))
    buttons = []
    if last_task_id is not None:
        buttons.append(_page_button("Previous", dsr_date, last_task_id, PAGE_OPEN))
    if missing:
        buttons.append(_page_button("Go to first unreported task", dsr_date, missing[0].work_package_id,
                                    PAGE_OPEN, filled=True))
    sections: list[dict[str, Any]] = [{"widgets": widgets}]
    sections += _action_row(dsr_date, last_task_id or 0, due=False, reassign=False, add_task=can_add_task)
    if buttons:
        sections.append({"widgets": [button_row(buttons, right=True)]})
    return {"cardsV2": [{"cardId": "dsr-summary", "card": {
        "header": {"title": "Daily status report", "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": sections,
    }}]}


# ---- the Add a task card (NEWTASK, and the + Add a task button on the DSR card) --------------------------------

NEWTASK_FUNCTION = "new_task"  # Create and Cancel on the Add a task card
NEWTASK_TYPES = ("Task", "Bug", "User story")  # the types an employee may pick
MAX_NEWTASK_PROJECTS = 99  # Chat shows at most 100 items in a dropdown, and one is the "Choose a project" line
NT_PROJECT, NT_TYPE, NT_TITLE, NT_DESC, NT_HOURS, NT_WORK, NT_DUE = (
    "nt_project", "nt_type", "nt_title", "nt_desc", "nt_hours", "nt_work", "nt_due")


def new_task_inputs(form_inputs: dict[str, Any]) -> dict[str, str]:
    """What was typed or picked on the Add a task card, as plain text (empty when left blank)."""
    values = {key: _value(form_inputs, name) for key, name in (
        ("project", NT_PROJECT), ("type", NT_TYPE), ("title", NT_TITLE), ("description", NT_DESC),
        ("hours", NT_HOURS), ("work", NT_WORK))}
    try:
        picked = date_from_inputs(form_inputs, NT_DUE)
    except ValueError:
        picked = None
    values["due"] = picked.isoformat() if picked else ""  # the due date is required; blank is refused on Create
    return values


def build_new_task_card(*, employee_name: str, projects: list[tuple[int, str]], dsr_date: date,
                        from_dsr: bool, typed: dict[str, str] | None = None, note: str | None = None,
                        note_ok: bool = False) -> dict[str, Any]:
    """Add a task: pick a project (only ones the person belongs to) and a type, give a title, and optionally log
    today's hours in the same step. Create saves it in OpenProject; Cancel closes the card (or goes back to the
    DSR when it was opened from there). `typed` keeps the boxes filled after a refusal."""
    typed = typed or {}
    projects = projects[:MAX_NEWTASK_PROJECTS]
    picked_project = typed.get("project", "")
    project_items = [{"text": "Choose a project", "value": "", "selected": not picked_project}] + [
        {"text": short_text(label), "value": str(pid), "selected": str(pid) == picked_project}
        for pid, label in projects]
    try:  # what was picked, or today
        due_default = date.fromisoformat(typed["due"]) if typed.get("due") else dsr_date
    except ValueError:
        due_default = dsr_date
    picked_type = typed.get("type") or NEWTASK_TYPES[0]
    type_items = [{"text": name, "value": name, "selected": name == picked_type} for name in NEWTASK_TYPES]
    parameters = [{"key": "dsr_date", "value": dsr_date.isoformat()}, {"key": "from_dsr", "value": "1" if from_dsr else "0"}]

    def button(text: str, action: str, filled: bool = False) -> dict[str, Any]:
        item: dict[str, Any] = {"text": text, "onClick": {"action": {
            "function": NEWTASK_FUNCTION, "parameters": [*parameters, {"key": "do", "value": action}]}}}
        if filled:
            item["type"] = "FILLED"
        return item

    widgets: list[dict[str, Any]] = [*_note_widget(note, note_ok),
        _styled_text("The task is assigned to you and starts today. A due date is required: it is today unless you "
                     "pick another. Fill Hours and Work done to log today's time on it in the same step.",
                     COLOR_NOTE),
        _pair({"selectionInput": {"name": NT_PROJECT, "label": "Project", "type": "DROPDOWN",
                                  "items": project_items}},
              {"selectionInput": {"name": NT_TYPE, "label": "Type", "type": "DROPDOWN", "items": type_items}}),
        {"textInput": _text_input(NT_TITLE, "Task title", "SINGLE_LINE", typed.get("title"))},
        _pair(_date_picker(NT_DUE, "Due date (required)", due_default),
              {"textInput": _text_input(NT_HOURS, "Hours today (optional)", "SINGLE_LINE", typed.get("hours"))}),
        _pair({"textInput": _text_input(NT_DESC, "Description (optional)", "MULTIPLE_LINE",
                                        typed.get("description"))},
              {"textInput": _text_input(NT_WORK, "Work done (with hours)", "MULTIPLE_LINE", typed.get("work"))}),
        button_row([button("Cancel", "cancel"), button("Create task", "create", filled=True)], right=True)]
    return {"cardsV2": [{"cardId": "new-task", "card": {
        "header": {"title": "Add a task", "subtitle": f"{employee_name}  ·  {dsr_date.isoformat()}"},
        "sections": [{"widgets": widgets}],
    }}]}


# ---- the REASSIGN [task] and DUE [task] cards: one thing each, no DSR form ------------------------------

def _task_heading_widgets(task: CardTask, openproject_url: str | None) -> list[dict[str, Any]]:
    wp = task.work_package_id
    heading = project_heading(task.client, task.sub_project)
    widgets: list[dict[str, Any]] = []
    if heading:
        widgets.append({"decoratedText": {"topLabel": "Project", "text": _styled(heading)}})
    widgets.append({"decoratedText": {"topLabel": f"#{wp}", "text": _styled(task.subject, bold=True) + " "
                                      + _styled(f"({task.status_name}, {due_label(task.due_date)})", COLOR_NOTE)}})
    if openproject_url:
        widgets.append(_text('<a href="' + html.escape(f"{openproject_url.rstrip('/')}/work_packages/{wp}",
                                                       quote=True) + '">Open in OpenProject</a>'))
    return widgets


def _note_widget(note: str | None, ok: bool) -> list[dict[str, Any]]:
    if not note:
        return []
    lines = "<br>".join(_styled(line, COLOR_OK if ok else COLOR_OVERDUE) for line in note.split("\n"))
    return [_text(lines)]


def build_reassign_card(*, employee_name: str, task: CardTask, people: list[tuple[int, str]],
                        openproject_url: str | None = None, note: str | None = None) -> dict[str, Any]:
    """REASSIGN [task]: the task, a dropdown of who may take it and the Reassign button. Nothing else."""
    wp = task.work_package_id
    items = [{"text": "Choose a person", "value": "", "selected": True}] + [
        {"text": name, "value": str(user_id), "selected": False} for user_id, name in people[:MAX_ASSIGNEES]]
    widgets = [*_note_widget(note, False), *_task_heading_widgets(task, openproject_url),
               {"selectionInput": {"name": assignee_field(wp), "label": "Give this task to", "type": "DROPDOWN",
                                   "items": items}},
               {"buttonList": {"buttons": [{"text": "Reassign", "type": "FILLED", "onClick": {"action": {
                   "function": REASSIGN_FUNCTION, "parameters": [{"key": "task", "value": str(wp)}]}}}]}}]
    return {"cardsV2": [{"cardId": f"reassign-{wp}", "card": {
        "header": {"title": f"Reassign task #{wp}", "subtitle": employee_name},
        "sections": [{"widgets": widgets}],
    }}]}


def build_due_card(*, employee_name: str, task: CardTask, openproject_url: str | None = None,
                   note: str | None = None, note_ok: bool = True) -> dict[str, Any]:
    """DUE [task]: the task with its start and end date pickers and the Set button. Nothing else. Set replaces
    this card with the new dates."""
    wp = task.work_package_id
    widgets = [*_note_widget(note, note_ok), *_task_heading_widgets(task, openproject_url),
               _styled_text("Pick a start date, an end date, or both, then press Set. The change goes to "
                            "OpenProject at once.", COLOR_NOTE),
               *_dates_widgets(task, in_place=True)]
    return {"cardsV2": [{"cardId": f"due-{wp}", "card": {
        "header": {"title": f"Change dates of task #{wp}", "subtitle": employee_name},
        "sections": [{"widgets": widgets}],
    }}]}
