"""Progress fields (Work, Remaining work, % Complete, Description): the calculation, then the sync
against the real test database with a fake OpenProject client. No network calls."""

import argparse
import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from daily_task_bot.clients.openproject import Status, WorkPackageDetail
from daily_task_bot.config import get_settings
from daily_task_bot.db.engine import assert_test_database, make_engine, make_session_factory
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, ExternalSyncRecord
from daily_task_bot.domain.progress import (
    description_for_completion,
    hours_to_duration,
    iso_duration_to_hours,
    progress_values,
)
from daily_task_bot.services.openproject_time_sync import (
    enqueue_for_submission,
    run_time_entry_sync,
)

D = Decimal


# ---- pure calculation ---------------------------------------------------------------

def test_durations_convert_both_ways():
    assert iso_duration_to_hours("PT3H") == D(3)
    assert iso_duration_to_hours("PT1H30M") == D("1.5")
    assert iso_duration_to_hours("P1DT2H") == D(26)
    assert iso_duration_to_hours(None) is None and iso_duration_to_hours("soon") is None
    assert hours_to_duration(D("2.5")) == "PT2H30M" and hours_to_duration(D(0)) == "PT0H0M"


def test_remaining_hours_give_work_and_percent():
    v = progress_values(spent_hours=D(3), remaining_hours=D(1), completed=False)
    assert (v.work_hours, v.remaining_hours, v.percent) == (D(4), D(1), 75)
    v = progress_values(spent_hours=D(1), remaining_hours=D(2), completed=False)
    assert (v.work_hours, v.percent) == (D(3), 33)


def test_a_completed_task_has_nothing_remaining_and_is_100_percent():
    v = progress_values(spent_hours=D(3), remaining_hours=D(5), completed=True)  # completed wins
    assert (v.work_hours, v.remaining_hours, v.percent) == (D(3), D(0), 100)
    assert progress_values(spent_hours=D(3), remaining_hours=None, completed=True).percent == 100


def test_nothing_is_written_without_remaining_hours_on_an_open_task():
    assert progress_values(spent_hours=D(3), remaining_hours=None, completed=False) is None


def test_zero_remaining_hours_means_done():
    assert progress_values(spent_hours=D(3), remaining_hours=D(0), completed=False).percent == 100


def test_a_typed_percent_is_the_percent_written():
    v = progress_values(spent_hours=D(3), remaining_hours=D(3), completed=False, percent=60)
    assert (v.work_hours, v.remaining_hours, v.percent) == (D("7.5"), D(3), 60)  # OpenProject needs all three to agree


def test_a_typed_percent_alone_writes_only_the_percent():
    v = progress_values(spent_hours=D(3), remaining_hours=None, completed=False, percent=60)
    assert (v.work_hours, v.remaining_hours, v.percent) == (None, None, 60)
    assert progress_values(spent_hours=D(3), remaining_hours=None, completed=False, percent=0).percent == 0


def test_a_completed_status_is_100_whatever_percent_was_typed():
    assert progress_values(spent_hours=D(3), remaining_hours=None, completed=True, percent=40).percent == 100


def test_description_only_for_a_completed_task_with_an_empty_description():
    assert description_for_completion("", "Built the env", True) == "Built the env"
    assert description_for_completion(None, " Built the env ", True) == "Built the env"
    assert description_for_completion("Existing text", "Built the env", True) is None
    assert description_for_completion("", "Built the env", False) is None


# ---- the sync ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
_test_url = get_settings().test_database_url
TEST_URL = _test_url.get_secret_value() if _test_url else None
needs_db = pytest.mark.skipif(not TEST_URL, reason="DTB_TEST_DATABASE_URL not set")

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
OP_USER = 42
WP = 3101
DEVELOPED, IN_PROGRESS, CLOSED, TESTED = 8, 7, 12, 10
CHOICES = frozenset({DEVELOPED, IN_PROGRESS, CLOSED, TESTED})
TABLES = ["external_sync_records", "dsr_entries", "dsr_submissions", "daily_plan_items", "daily_plans", "employees"]


class FakeOpenProject:
    def __init__(self, *, spent=D(3), description="", can_update=True):
        self.statuses = {DEVELOPED: Status(id=DEVELOPED, name="Developed", is_closed=False),
                         IN_PROGRESS: Status(id=IN_PROGRESS, name="In progress", is_closed=False),
                         CLOSED: Status(id=CLOSED, name="Closed", is_closed=True)}
        self.wp = WorkPackageDetail(id=WP, assignee_id=OP_USER, status_is_closed=False, status_id=1,
                                    lock_version=4, can_update=can_update, spent_hours=spent,
                                    description_raw=description)
        self.progress: list[dict] = []
        self.status_updates: list = []

    async def get_statuses(self):
        return self.statuses

    async def get_work_package(self, work_package_id, statuses=None):
        return self.wp

    async def find_time_entry_candidates(self, *, work_package_id, user_id, spent_on):
        return []

    async def create_time_entry(self, payload):
        return 901

    async def get_allowed_status_ids(self, work_package_id, *, lock_version):
        return set(CHOICES)

    async def update_work_package_status(self, work_package_id, *, lock_version, status_id):
        self.status_updates.append(status_id)
        self.wp = replace(self.wp, status_id=status_id)

    async def update_work_package_progress(self, work_package_id, *, lock_version, estimated_time,
                                           remaining_time, percentage_done, description=None, status_id=None):
        self.progress.append({"lock": lock_version, "work": estimated_time, "remaining": remaining_time,
                              "percent": percentage_done, "description": description})
        if status_id is not None:  # the status rode along in the same request
            self.status_updates.append(status_id)
            self.wp = replace(self.wp, status_id=status_id)


@pytest.fixture
def factory():
    assert_test_database(TEST_URL)
    eng = make_engine(TEST_URL)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = argparse.Namespace(x=[f"url={TEST_URL}"])
    command.upgrade(cfg, "head")
    yield make_session_factory(eng)
    with eng.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    eng.dispose()


def seed(factory, *, status=None, remaining=None, percent=None):
    with factory() as s:
        emp = Employee(name="Test", email=f"p-{uuid.uuid4().hex[:8]}@example.com",
                       openproject_user_id=OP_USER, is_active=True)
        s.add(emp)
        s.flush()
        sub = DsrSubmission(employee_id=emp.id, dsr_date=date(2026, 12, 7), version=1, status="confirmed",
                            is_current=True, confirmed_at=NOW)
        s.add(sub)
        s.flush()
        entry = DsrEntry(submission_id=sub.id, work_package_id=WP, hours_spent=D(3),
                         work_done="Set up the build environment", new_status_id=status,
                         remaining_hours=remaining, percent_complete=percent)
        s.add(entry)
        s.commit()
        n = enqueue_for_submission(s, s.get(DsrSubmission, sub.id), go_live=date(2026, 1, 1))
        s.commit()
        return entry.id, n


def run(factory, op):
    return asyncio.run(run_time_entry_sync(factory, op, now=NOW, worker_id="t", writes_allowed=True,
                                           time_activity_id=4, status_choices=CHOICES))


def record(factory, entry_id, target="openproject_progress"):
    with factory() as s:
        return s.scalar(select(ExternalSyncRecord).where(
            ExternalSyncRecord.dsr_entry_id == entry_id, ExternalSyncRecord.target == target))


@needs_db
def test_no_progress_record_without_remaining_hours_or_a_status(factory):
    entry_id, _ = seed(factory)
    assert record(factory, entry_id) is None


@needs_db
def test_remaining_hours_fill_work_remaining_and_percent_after_the_time_entry(factory):
    entry_id, _ = seed(factory, remaining=D(1))
    op = FakeOpenProject(spent=D(3))
    run(factory, op)
    assert op.progress == [{"lock": 4, "work": "PT4H0M", "remaining": "PT1H0M", "percent": 75,
                            "description": None}]  # an open task gets no description
    assert record(factory, entry_id).status == "sent"


@needs_db
def test_a_completed_status_sets_100_percent_and_writes_the_description_when_empty(factory):
    entry_id, _ = seed(factory, status=TESTED)
    op = FakeOpenProject(spent=D(3), description="")
    run(factory, op)
    assert op.progress == [{"lock": 4, "work": "PT3H0M", "remaining": "PT0H0M", "percent": 100,
                            "description": "Set up the build environment"}]


@needs_db
def test_a_closed_status_counts_as_completed(factory):
    """Closed is a status OpenProject marks as closed, whatever its ID. The fake keeps the task open so
    the time entry can be sent first (see the note in docs/BUSINESS_RULES.md about closed tasks)."""
    seed(factory, status=CLOSED)
    op = FakeOpenProject(spent=D(3))
    run(factory, op)
    assert op.progress[0]["percent"] == 100 and op.progress[0]["description"] == "Set up the build environment"


@needs_db
def test_an_existing_description_is_never_overwritten(factory):
    seed(factory, status=TESTED)
    op = FakeOpenProject(description="Written by the manager")
    run(factory, op)
    assert op.progress[0]["description"] is None and op.progress[0]["percent"] == 100


@needs_db
def test_an_in_progress_status_without_remaining_hours_writes_nothing(factory):
    entry_id, _ = seed(factory, status=IN_PROGRESS)
    op = FakeOpenProject()
    run(factory, op)
    assert op.progress == []
    assert record(factory, entry_id).status == "sent"  # nothing to write is a finished no-op


@needs_db
def test_no_permission_goes_to_review_and_nothing_is_sent(factory):
    entry_id, _ = seed(factory, remaining=D(1))
    op = FakeOpenProject(can_update=False)
    run(factory, op)
    assert op.progress == [] and record(factory, entry_id).status == "needs_review"


def _closed_wp():
    return WorkPackageDetail(id=WP, assignee_id=OP_USER, status_is_closed=True, status_id=CLOSED,
                             lock_version=5, can_update=True, spent_hours=D(3), description_raw="")


@needs_db
def test_hours_are_recorded_when_this_entry_closed_the_task(factory):
    """She reported 2 hours and chose Closed: the status closes the task at once, the hours still go in."""
    entry_id, _ = seed(factory, status=CLOSED)
    op = FakeOpenProject()
    op.wp = _closed_wp()
    run(factory, op)
    assert record(factory, entry_id, "openproject_time").status == "sent"
    assert record(factory, entry_id).status == "sent"  # and so is the progress write (100%, description)
    assert op.progress and op.progress[0]["percent"] == 100


@needs_db
def test_hours_are_still_refused_when_the_task_was_closed_by_someone_else(factory):
    entry_id, _ = seed(factory, status=IN_PROGRESS)  # she chose In progress; the task is Closed anyway
    op = FakeOpenProject()
    op.wp = _closed_wp()
    run(factory, op)
    assert record(factory, entry_id, "openproject_time").status == "failed_permanent"


@needs_db
def test_hours_are_refused_on_a_closed_task_when_no_status_was_chosen(factory):
    entry_id, _ = seed(factory)
    op = FakeOpenProject()
    op.wp = _closed_wp()
    run(factory, op)
    assert record(factory, entry_id, "openproject_time").status == "failed_permanent"


@needs_db
def test_a_status_openproject_refused_does_not_complete_the_task(factory):
    entry_id, _ = seed(factory, status=CLOSED)
    op = FakeOpenProject()

    async def only_in_progress(work_package_id, *, lock_version):
        return {IN_PROGRESS}

    op.get_allowed_status_ids = only_in_progress
    run(factory, op)
    assert record(factory, entry_id, "openproject_status").status == "failed_permanent"
    assert op.progress == []


@needs_db
def test_developed_is_not_100_percent(factory):
    seed(factory, status=DEVELOPED)
    op = FakeOpenProject()
    run(factory, op)
    assert op.status_updates == [DEVELOPED] and op.progress == []


@needs_db
def test_an_estimate_already_set_is_kept(factory):
    seed(factory, remaining=D(2))
    op = FakeOpenProject(spent=D(3))
    op.wp = replace(op.wp, estimated_hours=D(8))
    run(factory, op)
    assert (op.progress[0]["work"], op.progress[0]["remaining"], op.progress[0]["percent"]) == ("PT8H0M", "PT2H0M", 75)


@needs_db
def test_remaining_hours_above_the_estimate_go_to_review(factory):
    entry_id, _ = seed(factory, remaining=D(9))
    op = FakeOpenProject()
    op.wp = replace(op.wp, estimated_hours=D(8))
    run(factory, op)
    assert op.progress == [] and record(factory, entry_id).status == "needs_review"


@needs_db
def test_a_typed_percent_alone_sets_only_percent_complete_in_openproject(factory):
    entry_id, n = seed(factory, percent=60)
    assert n >= 2  # the time entry and a progress record
    op = FakeOpenProject(spent=D(3))
    run(factory, op)
    assert op.progress == [{"lock": 4, "work": None, "remaining": None, "percent": 60, "description": None}]
    assert record(factory, entry_id).status == "sent"


@pytest.mark.parametrize("spent, remaining, percent, estimate", [
    (3, 1, 40, None),    # Work would be 1.67 h, less than the 3 h already spent
    (2, 0, 60, None),    # nothing left, yet not complete
    (2, 3, 100, None),   # complete, yet 3 h left
    (2, 5, 60, 10)])     # the estimate on the task is kept, and says 50 %
def test_hours_that_cannot_agree_with_the_typed_percent_are_left_out(spent, remaining, percent, estimate):
    v = progress_values(spent_hours=D(spent), remaining_hours=D(remaining), completed=False, percent=percent,
                        estimate=None if estimate is None else D(estimate))
    assert (v.work_hours, v.remaining_hours, v.percent) == (None, None, percent)


@needs_db
def test_a_typed_percent_beats_the_one_worked_out_from_the_hours(factory):
    seed(factory, remaining=D(3), percent=60)
    op = FakeOpenProject(spent=D(3))
    run(factory, op)
    assert op.progress == [{"lock": 4, "work": "PT7H30M", "remaining": "PT3H0M", "percent": 60,
                            "description": None}]


# ---- sent at once, not on the next pass of the background loop ---------------------------------

@needs_db
def test_push_entry_now_sends_the_time_entry_with_the_description_and_the_progress(factory):
    from daily_task_bot.services.openproject_time_sync import push_entry_now
    entry_id, _ = seed(factory, percent=55)

    class Op(FakeOpenProject):
        def __init__(self):
            super().__init__(spent=D(3))
            self.time_entries: list[dict] = []

        async def create_time_entry(self, payload):
            self.time_entries.append(payload)
            return 901

    op = Op()

    async def go():
        with factory() as s:
            entry = s.get(DsrEntry, entry_id)
            statuses = await op.get_statuses()
            results = await push_entry_now(s, entry=entry, client=op, statuses=statuses,
                                           status_choices=CHOICES, time_activity_id=4, now=NOW)
            s.commit()
            return results

    results = asyncio.run(go())
    assert [(r.target, r.action) for r in results] == [("openproject_time", "posted"),
                                                       ("openproject_progress", "updated")]
    [payload] = op.time_entries
    assert "Set up the build environment" in payload["comment"]["raw"]  # the description is the comment
    assert op.progress[0]["percent"] == 55
    # a second push finds everything sent and posts nothing again
    assert asyncio.run(go()) == [] and len(op.time_entries) == 1


# ---- status and progress in one request ---------------------------------------------------------

def _push(factory, op, entry_id):
    from daily_task_bot.services.openproject_time_sync import push_entry_now

    async def go():
        with factory() as s:
            entry = s.get(DsrEntry, entry_id)
            results = await push_entry_now(s, entry=entry, client=op, statuses=await op.get_statuses(),
                                           status_choices=CHOICES, time_activity_id=4, now=NOW)
            s.commit()
            return results
    return asyncio.run(go())


@needs_db
def test_status_and_progress_go_out_in_one_patch(factory):
    entry_id, _ = seed(factory, status=TESTED, remaining=D(1))
    op = FakeOpenProject(spent=D(3), description="")
    results = _push(factory, op, entry_id)
    assert [(r.target, r.action) for r in results] == [
        ("openproject_time", "posted"), ("openproject_status", "updated"), ("openproject_progress", "updated")]
    assert len(op.progress) == 1 and op.status_updates == [TESTED]  # the status rode in the progress request
    assert op.progress[0]["percent"] == 100  # Tested is a completed status
    assert record(factory, entry_id).status == "sent" and record(factory, entry_id, "openproject_status").status == "sent"


@needs_db
def test_a_status_the_workflow_does_not_allow_does_not_hold_back_the_progress(factory):
    entry_id, _ = seed(factory, status=IN_PROGRESS, remaining=D(1), percent=30)

    class Op(FakeOpenProject):
        async def get_allowed_status_ids(self, work_package_id, *, lock_version):
            return {CLOSED}  # In progress is not allowed for this task

    op = Op(spent=D(3))
    _push(factory, op, entry_id)
    assert record(factory, entry_id, "openproject_status").status == "failed_permanent"
    assert [p["percent"] for p in op.progress] == [30] and op.status_updates == []  # progress alone, no status


@needs_db
def test_if_openproject_rejects_the_combined_request_each_part_is_tried_on_its_own(factory):
    from daily_task_bot.clients.openproject import OpenProjectHttpError
    entry_id, _ = seed(factory, status=IN_PROGRESS, percent=30)

    class Op(FakeOpenProject):
        async def update_work_package_progress(self, *a, status_id=None, **kw):
            if status_id is not None:
                raise OpenProjectHttpError(422, None, "combined refused")
            await super().update_work_package_progress(*a, **kw)

        async def update_work_package_status(self, work_package_id, *, lock_version, status_id):
            self.status_updates.append(status_id)

    op = Op(spent=D(3))
    _push(factory, op, entry_id)
    assert op.status_updates == [IN_PROGRESS] and [p["percent"] for p in op.progress] == [30]
    assert record(factory, entry_id, "openproject_status").status == "sent"
    assert record(factory, entry_id).status == "sent"
