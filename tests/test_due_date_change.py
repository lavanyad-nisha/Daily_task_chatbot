"""Changing a task's start and end dates from Chat: the "Due" row on the forms, reading the picks, and the OpenProject write."""

import json
from datetime import UTC, date, datetime

import httpx
import pytest
import respx

from cardutil import flat_widgets
from daily_task_bot.clients.openproject import (
    OpenProjectClient,
    OpenProjectHttpError,
    WorkPackageDetail,
    WritesDisabledError,
)
from daily_task_bot.config import Settings
from daily_task_bot.domain.chat_cards import (
    CardTask,
    StatusChoice,
    build_dsr_card,
    build_task_form_card,
    due_field,
    start_field,
    due_from_inputs,
    parse_dsr_form,
)
from daily_task_bot.services.chat_events import apply_date_changes

BASE = "https://op.example.com"
EMP_OP = 77


def _ms(day: date, hour: int = 0) -> str:
    return str(int(datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp() * 1000))


def _pick(wp: int, ms: str, field=due_field) -> dict:
    return {field(wp): {"dateInput": {"msSinceEpoch": ms}}}


def _pickers(card) -> list[dict]:
    found = []

    def walk(node):
        if isinstance(node, dict):
            if "dateTimePicker" in node:
                found.append(node["dateTimePicker"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(card)
    return found


# ---- the forms ------------------------------------------------------------------------

def _sections(card):
    return card["cardsV2"][0]["card"]["sections"]


def test_every_task_on_the_dsr_form_has_a_folded_due_row_with_start_on_the_left_and_end_on_the_right():
    tasks = [CardTask(1, "A", "New", date(2026, 12, 15), "DUE_SOON", start_date=date(2026, 12, 10)),
             CardTask(2, "B", "New", None, "NO_DUE")]
    card = build_dsr_card(employee_name="Sam", dsr_date=date(2026, 12, 9), tasks=tasks,
                          status_choices=[StatusChoice(7, "In progress")])
    due_rows = [s for s in _sections(card) if str(s.get("header", "")).startswith("Due")]
    assert len(due_rows) == 2
    for row in due_rows:
        assert row["collapsible"] is True and row["uncollapsibleWidgetsCount"] == 0  # folded until opened
    left, right = (c["widgets"][0]["dateTimePicker"]
                   for c in due_rows[0]["widgets"][0]["columns"]["columnItems"])
    assert (left["name"], left["label"], left["valueMsEpoch"]) == ("start_1", "Start date", _ms(date(2026, 12, 10)))
    assert (right["name"], right["label"], right["valueMsEpoch"]) == ("due_1", "End date", _ms(date(2026, 12, 15)))
    assert due_rows[0]["header"] == "Due · 15 Dec" and due_rows[1]["header"] == "Due · no due date"
    blank = [c["widgets"][0]["dateTimePicker"] for c in due_rows[1]["widgets"][0]["columns"]["columnItems"]]
    assert all("valueMsEpoch" not in p for p in blank)  # nothing set yet: blank, ready to be filled


def test_each_due_row_has_a_set_button_for_its_own_task():
    tasks = [CardTask(1, "A", "New", date(2026, 12, 15), "DUE_SOON"), CardTask(2, "B", "New", None, "NO_DUE")]
    card = build_dsr_card(employee_name="Sam", dsr_date=date(2026, 12, 9), tasks=tasks,
                          status_choices=[StatusChoice(7, "In progress")])
    rows = [s for s in _sections(card) if str(s.get("header", "")).startswith("Due")]
    for row, wp in zip(rows, ("1", "2"), strict=True):
        button = row["widgets"][-1]["buttonList"]["buttons"][0]
        assert button["text"] == "Set"
        assert button["onClick"]["action"]["function"] == "set_dates"
        assert button["onClick"]["action"]["parameters"][0] == {"key": "task", "value": wp}


def test_the_set_button_works_through_the_add_on_too():
    from daily_task_bot.api.addon import KNOWN_ACTIONS
    assert "set_dates" in KNOWN_ACTIONS


def test_the_due_row_follows_its_own_task():
    tasks = [CardTask(1, "A", "New", date(2026, 12, 15), "DUE_SOON"), CardTask(2, "B", "New", None, "NO_DUE")]
    card = build_dsr_card(employee_name="Sam", dsr_date=date(2026, 12, 9), tasks=tasks,
                          status_choices=[StatusChoice(7, "In progress")])
    flat = []  # the boxes and date pickers in the order they appear, columns read left to right
    for section in _sections(card):
        for w in section["widgets"]:
            for inner in ([i for c in w["columns"]["columnItems"] for i in c["widgets"]] if "columns" in w else [w]):
                name = (inner.get("textInput") or inner.get("dateTimePicker") or {}).get("name")
                if name:
                    flat.append(name)
    assert flat.index("hours_1") < flat.index("start_1") < flat.index("hours_2") < flat.index("start_2")


def test_the_update_form_for_one_task_has_the_due_row_and_the_save_button_last():
    task = CardTask(5, "Fix login", "New", date(2026, 12, 20), "DUE_SOON", start_date=date(2026, 12, 18))
    card = build_task_form_card(employee_name="Sam", dsr_date=date(2026, 12, 9), task=task,
                                status_choices=[StatusChoice(7, "In progress")])
    assert sorted(p["name"] for p in _pickers(card)) == ["due_5", "start_5"]
    last = _sections(card)[-1]["widgets"][0]
    assert last["buttonList"]["buttons"][0]["text"] == "Save" and last["horizontalAlignment"] == "END"


def test_the_form_tells_someone_with_saved_entries_that_they_are_filled_in():
    card = build_dsr_card(employee_name="Sam", dsr_date=date(2026, 12, 9),
                          tasks=[CardTask(1, "A", "New", None, "NO_DUE")], status_choices=[],
                          prefill={1: {"hours": "2", "work": "x"}})
    assert "already reported today are filled in" in json.dumps(card)


# ---- reading the pick -----------------------------------------------------------------

@pytest.mark.parametrize("hour", [0, 5, 18])  # midnight UTC, and local midnight for either side of UTC
def test_the_picked_day_is_read_correctly_around_midnight(hour):
    day = date(2026, 12, 15)
    assert due_from_inputs(_pick(1, _ms(day, hour)), 1) in (day, date(2026, 12, 16))
    assert due_from_inputs(_pick(1, _ms(day)), 1) == day


def test_midnight_in_india_is_the_day_picked():
    # 2026-12-15 00:00 at UTC+5:30 is 2026-12-14 18:30 UTC.
    ms = str(int(datetime(2026, 12, 14, 18, 30, tzinfo=UTC).timestamp() * 1000))
    assert due_from_inputs(_pick(1, ms), 1) == date(2026, 12, 15)


def test_an_empty_picker_gives_no_date():
    assert due_from_inputs({}, 1) is None
    assert due_from_inputs({due_field(1): {"dateInput": {}}}, 1) is None


def test_a_due_date_alone_is_read_even_when_no_hours_are_filled_in():
    inputs = {"hours_9": {"stringInputs": {"value": [""]}}, **_pick(9, _ms(date(2026, 12, 18)))}
    parsed = parse_dsr_form(inputs, frozenset({7}))
    assert parsed.entries == [] and parsed.errors == []
    assert parsed.picked_dates == {9: (None, date(2026, 12, 18))}


def test_a_start_and_an_end_date_are_both_read():
    inputs = {"hours_9": {"stringInputs": {"value": [""]}},
              **_pick(9, _ms(date(2026, 12, 14)), start_field), **_pick(9, _ms(date(2026, 12, 18)))}
    assert parse_dsr_form(inputs, frozenset({7})).picked_dates == {9: (date(2026, 12, 14), date(2026, 12, 18))}


def test_an_absurd_date_is_an_error():
    inputs = {"hours_9": {"stringInputs": {"value": [""]}}, **_pick(9, _ms(date(2200, 1, 1)))}
    assert parse_dsr_form(inputs, frozenset({7})).errors == ["end date for #9 must be between 2000 and 2100"]


# ---- the OpenProject write ------------------------------------------------------------

@respx.mock
async def test_dates_body_carries_only_lock_version_and_the_dates_given():
    patch = respx.patch(f"{BASE}/api/v3/work_packages/2481").mock(return_value=httpx.Response(200, json={}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        await op.update_work_package_dates(2481, lock_version=4, due_date=date(2026, 12, 18))
        await op.update_work_package_dates(2481, lock_version=5, start_date=date(2026, 12, 14),
                                           due_date=date(2026, 12, 18))
    assert json.loads(patch.calls[0].request.content) == {"lockVersion": 4, "dueDate": "2026-12-18"}
    assert json.loads(patch.calls[1].request.content) == {
        "lockVersion": 5, "startDate": "2026-12-14", "dueDate": "2026-12-18"}


@respx.mock
async def test_dates_are_refused_while_writes_are_disabled():
    patch = respx.patch(f"{BASE}/api/v3/work_packages/2481").mock(return_value=httpx.Response(200, json={}))
    async with OpenProjectClient(BASE, "k") as op:
        with pytest.raises(WritesDisabledError):
            await op.update_work_package_dates(2481, lock_version=4, due_date=date(2026, 12, 18))
    assert patch.call_count == 0


# ---- the reply for each task ----------------------------------------------------------

class _Employee:
    openproject_user_id = EMP_OP


class _FakeOP:
    def __init__(self, details, fail=None):
        self.details = details
        self.fail = fail or {}
        self.sent: list[tuple[int, int, date | None, date | None]] = []

    async def get_statuses(self):
        return {}

    async def get_work_package(self, wp_id, statuses=None):
        return self.details.get(wp_id)

    async def update_work_package_dates(self, wp_id, *, lock_version, start_date=None, due_date=None):
        if wp_id in self.fail:
            raise self.fail[wp_id]
        self.sent.append((wp_id, lock_version, start_date, due_date))


def _detail(wp, *, due=date(2026, 12, 10), start=None, assignee=EMP_OP, closed=False):
    return WorkPackageDetail(id=wp, assignee_id=assignee, status_is_closed=closed, lock_version=3,
                             start_date=start, due_date=due)


def _live(**kw):
    return Settings(_env_file=None, allow_external_writes=True, dry_run=False, **kw)


NEW = date(2026, 12, 18)


async def test_a_changed_end_date_is_sent_and_confirmed():
    op = _FakeOP({1: _detail(1)})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (None, NEW)})
    assert op.sent == [(1, 3, None, NEW)]
    assert lines == ["Updated in OpenProject: #1 due date changed from 10 Dec to 18 Dec."]


async def test_both_dates_changed_are_sent_together():
    op = _FakeOP({1: _detail(1, start=date(2026, 12, 4))})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (date(2026, 12, 14), NEW)})
    assert op.sent == [(1, 3, date(2026, 12, 14), NEW)]
    assert lines == ["Updated in OpenProject: #1 start date changed from 4 Dec to 14 Dec and "
                     "due date changed from 10 Dec to 18 Dec."]


async def test_only_the_date_that_differs_is_sent():
    op = _FakeOP({1: _detail(1, start=date(2026, 12, 4))})
    await apply_date_changes(op, _live(), _Employee(), {1: (date(2026, 12, 4), NEW)})
    assert op.sent == [(1, 3, None, NEW)]


async def test_dates_set_on_a_task_with_none_say_they_are_set():
    op = _FakeOP({1: _detail(1, due=None)})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (date(2026, 12, 14), NEW)})
    assert lines == ["Updated in OpenProject: #1 start date set to 14 Dec and due date set to 18 Dec."]


async def test_unchanged_dates_send_nothing_and_say_nothing():
    op = _FakeOP({1: _detail(1, due=date(2026, 12, 10), start=date(2026, 12, 4))})
    assert await apply_date_changes(op, _live(), _Employee(),
                                    {1: (date(2026, 12, 4), date(2026, 12, 10))}) == []
    assert op.sent == []


async def test_an_end_date_before_the_start_date_is_refused():
    op = _FakeOP({1: _detail(1, start=date(2026, 12, 12))})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (None, date(2026, 12, 11))})
    assert op.sent == [] and "before it starts on 12 Dec" in lines[0]


async def test_a_new_start_after_the_current_end_is_refused_too():
    op = _FakeOP({1: _detail(1, due=date(2026, 12, 10), start=date(2026, 12, 4))})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (date(2026, 12, 20), None)})
    assert op.sent == [] and "would end on 10 Dec, before it starts on 20 Dec" in lines[0]


async def test_someone_elses_task_and_a_closed_task_are_not_changed():
    op = _FakeOP({1: _detail(1, assignee=999), 2: _detail(2, closed=True), 3: None})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (None, NEW), 2: (None, NEW), 3: (None, NEW)})
    assert op.sent == []
    assert "not assigned to you" in lines[0] and "is closed" in lines[1] and "not visible" in lines[2]


async def test_nothing_is_sent_when_live_writes_are_off():
    op = _FakeOP({1: _detail(1)})
    lines = await apply_date_changes(op, Settings(_env_file=None), _Employee(), {1: (None, NEW)})
    assert op.sent == [] and "switched off" in lines[0]


async def test_one_task_failing_does_not_stop_the_others():
    op = _FakeOP({1: _detail(1), 2: _detail(2)},
                 fail={1: OpenProjectHttpError(422, "PropertyConstraintViolation", "Finish date is not allowed")})
    lines = await apply_date_changes(op, _live(), _Employee(), {1: (None, NEW), 2: (None, date(2026, 12, 19))})
    assert op.sent == [(2, 3, None, date(2026, 12, 19))]
    assert "did not accept" in lines[0] and "Finish date is not allowed" in lines[0]
    assert lines[1].startswith("Updated in OpenProject: #2")
