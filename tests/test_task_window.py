"""Task eligibility and reminder rules (Phase A). Offline; no database or network.

- Eligible for update: assigned to the employee and not completed, on any date.
- In the morning plan: eligible and overdue, due today, or with no due date (Asia/Kolkata).
"""

from datetime import date

from daily_task_bot.config import Settings
from daily_task_bot.domain.models import Employee, WorkPackage
from daily_task_bot.domain.task_window import (
    COMPLETED_STATUS_IDS,
    is_due_by,
    is_eligible,
    is_in_plan,
)
from daily_task_bot.services.chat_events import _validate_tasks, open_tasks_for

TODAY = date(2026, 11, 24)


def wp(id_, *, start=date(2026, 11, 20), due=date(2026, 11, 30), closed=False, assignee=5, status_id=7):
    return WorkPackage(id=id_, subject=f"Task {id_}", status_name="In progress", status_is_closed=closed,
                       status_id=status_id, assignee_id=assignee, start_date=start, due_date=due)


# ---- eligibility (updates, any date) ------------------------------------------------------

def test_open_task_is_eligible_whatever_its_dates():
    assert is_eligible(wp(1, start=date(2026, 7, 1), due=date(2026, 8, 1)))  # overdue
    assert is_eligible(wp(2, start=date(2026, 12, 1), due=date(2026, 12, 9)))  # future
    assert is_eligible(wp(3, start=None, due=None))  # no dates


def test_closed_task_is_not_eligible():
    assert not is_eligible(wp(1, closed=True))


def test_tested_passed_and_resolved_are_completed_and_not_eligible():
    assert COMPLETED_STATUS_IDS == frozenset({10, 16, 17})
    for status_id in (10, 16, 17):
        assert not is_eligible(wp(1, status_id=status_id))


def test_test_failed_and_on_hold_stay_eligible():
    assert is_eligible(wp(1, status_id=11))  # Test failed
    assert is_eligible(wp(2, status_id=13))  # On hold


def test_developed_task_is_still_listed_and_closed_ones_are_not():
    assert is_eligible(wp(1, status_id=8))  # Developed: still to be tested, so still on the list
    assert is_in_plan(wp(1, status_id=8, due=TODAY), TODAY)
    assert is_in_plan(wp(2, status_id=11, due=None), TODAY)  # Test failed, no due date
    assert not is_eligible(wp(3, status_id=12, closed=True))  # Closed
    assert not is_eligible(wp(4, status_id=14, closed=True))  # Rejected


# ---- reminders (due today or overdue) -----------------------------------------------------

def test_task_due_today_is_reminded():
    assert is_due_by(wp(1, start=date(2026, 11, 20), due=TODAY), TODAY)


def test_overdue_open_task_is_reminded():
    assert is_due_by(wp(1, due=date(2026, 11, 23)), TODAY)
    assert is_due_by(wp(2, due=date(2026, 11, 23), status_id=13), TODAY)  # On hold stays open


def test_task_due_later_is_not_reminded():
    assert not is_due_by(wp(1, due=date(2026, 11, 30)), TODAY)


def test_task_without_due_date_is_not_reminded():
    assert not is_due_by(wp(1, start=date(2026, 11, 20), due=None), TODAY)


def test_completed_task_is_not_reminded():
    assert not is_due_by(wp(1, due=TODAY, closed=True), TODAY)
    assert not is_due_by(wp(2, due=TODAY, status_id=10), TODAY)
    assert not is_due_by(wp(3, due=date(2026, 11, 23), status_id=16), TODAY)  # overdue but Resolved


def test_start_date_alone_does_not_trigger_a_reminder():
    assert not is_due_by(wp(1, start=TODAY, due=date(2026, 12, 1)), TODAY)


# ---- card and TASKS list ------------------------------------------------------------------

class FakeOpenProject:
    """Returns the given work packages; get_work_package returns the same objects as details."""

    def __init__(self, packages):
        self.packages = packages

    async def get_statuses(self):
        return {}

    async def get_open_work_packages(self, statuses, project_ids=None, assignee_id=None):
        return [p for p in self.packages if not p.status_is_closed]

    async def get_work_package(self, wp_id, statuses=None):
        for p in self.packages:
            if p.id == wp_id:
                return p
        return None


def employee():
    return Employee(name="Asha", email="asha@example.com", openproject_user_id=5, chat_user_id="users/1")


# TODAY is 24 Nov, so the 7-day window is 24-30 Nov.

async def test_list_has_overdue_and_due_within_7_days_only():
    packages = [
        wp(1, due=date(2026, 11, 30)),                       # last day of the window: listed
        wp(2, start=date(2026, 12, 1), due=date(2026, 12, 9)),  # due after the window: hidden
        wp(3, due=date(2026, 11, 26), closed=True),          # closed: hidden
        wp(4, start=None, due=None),                         # no due date: listed, last
        wp(5, due=date(2026, 11, 26), assignee=6),           # someone else: hidden
        wp(6, due=date(2026, 11, 26), status_id=10),         # completed: hidden
        wp(7, due=TODAY),                                    # due today: listed
        wp(8, start=date(2026, 7, 1), due=date(2026, 8, 1)),  # overdue: listed
        wp(9, start=date(2026, 11, 1), due=None),            # start date only, no due date: listed, last
        wp(10, due=date(2026, 12, 1)),                       # one day after the window: hidden
    ]
    tasks = await open_tasks_for(FakeOpenProject(packages), employee(), Settings(), TODAY)
    assert [(t.work_package_id, t.group) for t in tasks] == [
        (8, "OVERDUE"), (7, "DUE_SOON"), (1, "DUE_SOON"), (4, "NO_DUE"), (9, "NO_DUE")]


async def test_overdue_come_first_then_due_soon_each_by_due_date():
    packages = [wp(1, due=date(2026, 11, 29)), wp(2, due=date(2026, 11, 10)), wp(3, due=date(2026, 11, 25)),
                wp(4, due=date(2026, 11, 23)), wp(5, due=date(2026, 11, 25))]
    tasks = await open_tasks_for(FakeOpenProject(packages), employee(), Settings(), TODAY)
    assert [t.work_package_id for t in tasks] == [2, 4, 3, 5, 1]


async def test_window_length_comes_from_the_setting():
    packages = [wp(1, due=date(2026, 11, 26)), wp(2, due=date(2026, 11, 27))]
    settings = Settings(_env_file=None, task_window_days=3)  # 24, 25, 26 Nov
    tasks = await open_tasks_for(FakeOpenProject(packages), employee(), settings, TODAY)
    assert [t.work_package_id for t in tasks] == [1]


def test_tasks_reply_has_an_overdue_section_and_numbers_run_straight_through():
    from daily_task_bot.domain.chat_cards import CardTask
    from daily_task_bot.services.chat_events import tasks_text
    text = tasks_text([CardTask(8, "Old fix", "On hold", date(2026, 9, 21), "OVERDUE"),
                       CardTask(7, "Login UAT", "In progress", TODAY, "DUE_SOON"),
                       CardTask(1, "Export", "New", date(2026, 11, 30), "DUE_SOON")], TODAY, 7)
    assert text == ("Your tasks:\n\n"
                    "Overdue:\n1. #8 Old fix (On hold, due 21 Sep)\n\n"
                    "Due in the next 7 days (24 Nov - 30 Nov):\n"
                    "2. #7 Login UAT (In progress, due 24 Nov)\n3. #1 Export (New, due 30 Nov)")


def test_tasks_reply_without_overdue_has_no_overdue_heading():
    from daily_task_bot.domain.chat_cards import CardTask
    from daily_task_bot.services.chat_events import tasks_text
    text = tasks_text([CardTask(7, "Login UAT", "In progress", TODAY, "DUE_SOON")], TODAY, 7)
    assert "Overdue" not in text and "1. #7 Login UAT" in text


def test_empty_tasks_reply_explains_the_rule():
    from daily_task_bot.services.chat_events import tasks_text
    text = tasks_text([], TODAY, 7)
    assert "no open tasks assigned to you" in text
    assert "has no due date" in text


async def test_closing_a_task_removes_it_from_the_list():
    t1 = wp(1, start=date(2026, 11, 20), due=date(2026, 11, 27))
    t2 = wp(2, start=date(2026, 11, 25), due=date(2026, 11, 28))
    before = await open_tasks_for(FakeOpenProject([t1, t2]), employee(), Settings(), TODAY)
    assert [t.work_package_id for t in before] == [1, 2]

    t1_closed = t1.model_copy(update={"status_is_closed": True})
    after = await open_tasks_for(FakeOpenProject([t1_closed, t2]), employee(), Settings(), TODAY)
    assert [t.work_package_id for t in after] == [2]


# ---- submission check ---------------------------------------------------------------------

async def test_submission_accepts_a_future_dated_assigned_task():
    packages = [wp(1, start=date(2026, 12, 1), due=date(2026, 12, 9))]
    assert await _validate_tasks(FakeOpenProject(packages), employee(), [1], TODAY) == []


async def test_submission_accepts_an_overdue_assigned_task():
    packages = [wp(1, start=date(2026, 7, 1), due=date(2026, 8, 1))]
    assert await _validate_tasks(FakeOpenProject(packages), employee(), [1], TODAY) == []


async def test_submission_refuses_a_completed_task():
    packages = [wp(1, status_id=16)]
    problems = await _validate_tasks(FakeOpenProject(packages), employee(), [1], TODAY)
    assert problems == ["#1 is already completed"]


async def test_submission_refuses_a_closed_task():
    packages = [wp(1, closed=True)]
    problems = await _validate_tasks(FakeOpenProject(packages), employee(), [1], TODAY)
    assert problems == ["#1 is closed"]


async def test_submission_refuses_a_task_assigned_to_someone_else():
    packages = [wp(1, assignee=6)]
    problems = await _validate_tasks(FakeOpenProject(packages), employee(), [1], TODAY)
    assert problems == ["#1 is not assigned to you"]


# ---- no due date, and grouping by client ---------------------------------------------------

def test_task_without_due_date_is_in_the_plan():
    assert is_in_plan(wp(1, start=None, due=None), TODAY)
    assert is_in_plan(wp(2, due=TODAY), TODAY)
    assert is_in_plan(wp(3, due=date(2026, 11, 20)), TODAY)  # overdue
    assert not is_in_plan(wp(4, due=date(2026, 11, 30)), TODAY)  # due later
    assert not is_in_plan(wp(5, due=None, closed=True), TODAY)  # closed
    assert not is_in_plan(wp(6, due=None, status_id=10), TODAY)  # completed


def wp_in(id_, project_id, project_name, **kw):
    task = wp(id_, **kw)
    return task.model_copy(update={"project_id": project_id, "project_name": project_name})


async def test_overview_groups_by_project_the_clients_own_tasks_before_its_sub_projects():
    from daily_task_bot.clients.openproject import ProjectRecord
    from daily_task_bot.services.chat_events import task_overview
    from daily_task_bot.services.project_catalog import CATALOG
    projects = [ProjectRecord(1, "GPL", None), ProjectRecord(2, "Phase 2", 1), ProjectRecord(3, "L&T", None)]

    class Fake(FakeOpenProject):
        async def list_projects(self):
            return projects

    CATALOG._projects = None  # a fresh catalog for this test
    packages = [
        wp_in(10, 3, "L&T", due=TODAY),
        wp_in(11, 2, "Phase 2", due=date(2026, 11, 20)),
        wp_in(12, 1, "GPL", due=None),
        wp_in(13, 1, "GPL", due=TODAY),
    ]
    try:
        overview = await task_overview(Fake(packages), employee(), Settings(), TODAY)
    finally:
        CATALOG._projects = None
    assert [(t.client, t.work_package_id, t.group, t.sub_project) for t in overview.listed] == [
        ("GPL", 13, "DUE_SOON", None), ("GPL", 12, "NO_DUE", None), ("GPL", 11, "OVERDUE", "Phase 2"),
        ("L&T", 10, "DUE_SOON", None)]


def test_tasks_reply_groups_under_project_titles_with_a_no_due_date_section():
    from daily_task_bot.domain.chat_cards import CardTask
    from daily_task_bot.services.chat_events import tasks_text
    text = tasks_text([
        CardTask(12, "Spec", "New", None, "NO_DUE", "GPL"),
        CardTask(11, "Old fix", "On hold", date(2026, 11, 20), "OVERDUE", "GPL", "Phase 2"),
        CardTask(10, "Login", "In progress", TODAY, "DUE_SOON", "L&T"),
    ], TODAY, 7)  # in the order task_overview returns them
    assert text.split(chr(10)) == [
        "Your tasks:", "", "*GPL*", "",
        "No due date:", "1. #12 Spec (New, no due date)", "",
        "*GPL › Phase 2*", "",
        "Overdue:", "2. #11 Old fix (On hold, due 20 Nov)", "",
        "*L&T*", "",
        "Due in the next 7 days (24 Nov - 30 Nov):", "3. #10 Login (In progress, due 24 Nov)"]
