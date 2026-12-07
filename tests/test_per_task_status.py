"""The status dropdown shows only the statuses OpenProject allows for each task. Offline."""

import asyncio
from datetime import date

from daily_task_bot.domain.chat_cards import (
    CardTask,
    StatusChoice,
    build_dsr_card,
    build_task_form_card,
)
from daily_task_bot.services.chat_events import with_allowed_statuses

DAY = date(2026, 12, 7)
APPROVED = [StatusChoice(i, n) for i, n in [(1, "New"), (4, "Confirmed"), (7, "In progress"), (12, "Closed"),
                                            (13, "On hold"), (14, "Rejected")]]
TASK_STATUSES = (1, 7, 12, 13, 14)  # a Task: New, In progress, Closed, On hold, Rejected


def _options(card, wp):
    widgets = [w for s in card["cardsV2"][0]["card"]["sections"] for w in s["widgets"]]
    box = next(w["selectionInput"] for w in widgets if w.get("selectionInput", {}).get("name") == f"status_{wp}")
    return [item["text"] for item in box["items"]]


def test_each_task_shows_only_its_own_allowed_statuses():
    card = build_dsr_card(employee_name="Asha", dsr_date=DAY, status_choices=APPROVED, tasks=[
        CardTask(1, "A task", "New", None, "NO_DUE", "GPL", status_ids=TASK_STATUSES),
        CardTask(2, "A user story", "New", None, "NO_DUE", "GPL", status_ids=(1, 4, 7, 12, 13, 14)),
    ])
    assert _options(card, 1) == ["No change", "New", "In progress", "Closed", "On hold", "Rejected"]
    assert "Confirmed" in _options(card, 2)  # a user story may go to Confirmed, a task may not
    assert "Confirmed" not in _options(card, 1)


def test_a_task_with_unknown_allowed_statuses_gets_the_general_list():
    card = build_dsr_card(employee_name="Asha", dsr_date=DAY, status_choices=APPROVED,
                          tasks=[CardTask(1, "A task", "New", None, "NO_DUE", "GPL")])
    assert len(_options(card, 1)) == 1 + len(APPROVED)


def test_the_single_task_form_uses_the_same_per_task_list():
    task = CardTask(1, "A task", "New", None, "NO_DUE", "GPL", status_ids=TASK_STATUSES)
    card = build_task_form_card(employee_name="Asha", dsr_date=DAY, task=task, status_choices=APPROVED)
    assert "Confirmed" not in _options(card, 1)


class FakeOp:
    async def get_allowed_status_ids(self, wp_id, *, lock_version):
        if wp_id == 3:
            raise RuntimeError("OpenProject is slow")
        return set(TASK_STATUSES) if wp_id == 1 else {1, 4, 7}


def test_allowed_statuses_are_read_per_task_and_a_failure_falls_back():
    tasks = [CardTask(1, "a", "New", lock_version=2), CardTask(2, "b", "New", lock_version=2),
             CardTask(3, "c", "New", lock_version=2), CardTask(4, "d", "New")]  # no lock version: not asked
    out = asyncio.run(with_allowed_statuses(FakeOp(), tasks))
    assert [t.status_ids for t in out] == [TASK_STATUSES, (1, 4, 7), None, None]


def test_the_update_form_names_the_project():
    task = CardTask(1, "A task", "New", None, "NO_DUE", "GPL", "Phase 2", status_ids=TASK_STATUSES)
    card = build_task_form_card(employee_name="Asha", dsr_date=DAY, task=task, status_choices=APPROVED)
    widgets = [w for s in card["cardsV2"][0]["card"]["sections"] for w in s["widgets"]]
    project = next(w["decoratedText"] for w in widgets if w.get("decoratedText", {}).get("topLabel") == "Project")
    assert project["text"] == "GPL › Phase 2"
