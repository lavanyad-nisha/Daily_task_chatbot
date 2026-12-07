"""Status changes made directly in OpenProject, and how they reach the evening post. Offline."""

from datetime import date
from decimal import Decimal

from daily_task_bot.clients.openproject import StatusChange, status_changes_by_user
from daily_task_bot.services.dsr_preview import PreviewLine
from daily_task_bot.services.project_catalog import client_and_sub
from daily_task_bot.services.routed_posting import plan_routed_posts
from daily_task_bot.services.routing_job import merge_status_changes

DAY = date(2026, 12, 4)
USER = 42


def activity(user, created, raw):
    return {"_links": {"user": {"href": f"/api/v3/users/{user}"}}, "createdAt": created,
            "details": [{"raw": raw}]}


def test_a_status_change_by_the_employee_that_day_is_found():
    acts = [activity(USER, "2026-12-04T06:00:00.000Z", "Status changed from New to In progress")]
    assert status_changes_by_user(acts, USER, DAY, "Asia/Kolkata") == ("New", "In progress")


def test_other_users_other_days_and_other_fields_are_ignored():
    acts = [
        activity(7, "2026-12-04T06:00:00Z", "Status changed from New to Closed"),            # someone else
        activity(USER, "2026-12-03T06:00:00Z", "Status changed from New to Closed"),         # another day
        activity(USER, "2026-12-04T06:00:00Z", "Priority changed from Normal to High"),      # not a status
        activity(USER, "2026-12-04T06:00:00Z", "Status set to New"),                         # task creation
    ]
    assert status_changes_by_user(acts, USER, DAY, "Asia/Kolkata") is None


def test_the_day_is_the_local_day_not_utc():
    late = [activity(USER, "2026-12-04T19:00:00Z", "Status changed from New to Tested")]  # 00:30 on the 5th IST
    assert status_changes_by_user(late, USER, DAY, "Asia/Kolkata") is None
    early = [activity(USER, "2026-12-03T19:00:00Z", "Status changed from New to Tested")]  # 00:30 on the 4th IST
    assert status_changes_by_user(early, USER, DAY, "Asia/Kolkata") == ("New", "Tested")


def test_two_changes_in_a_day_give_one_pair_and_a_round_trip_gives_none():
    acts = [activity(USER, "2026-12-04T05:00:00Z", "Status changed from New to In progress"),
            activity(USER, "2026-12-04T09:00:00Z", "Status changed from In progress to Tested")]
    assert status_changes_by_user(acts, USER, DAY, "Asia/Kolkata") == ("New", "Tested")
    back = [activity(USER, "2026-12-04T05:00:00Z", "Status changed from New to On hold"),
            activity(USER, "2026-12-04T09:00:00Z", "Status changed from On hold to New")]
    assert status_changes_by_user(back, USER, DAY, "Asia/Kolkata") is None


def test_merge_adds_a_line_for_tasks_not_in_the_dsr_and_a_note_for_those_in_it():
    dsr = [PreviewLine(701, 10, Decimal("2"), "Login UAT passed.")]
    changes = [StatusChange(701, "Login", 10, "In progress", "Tested"),
               StatusChange(702, "Export", 10, "New", "In progress")]
    merged = merge_status_changes(dsr, changes)
    assert [(m.work_package_id, m.external) for m in merged] == [(701, False), (702, True)]
    plan = plan_routed_posts(employee_name="Asha", dsr_date=DAY, lines=merged, roles_by_project={}, routes=[],
                             project_spaces={10: "spaces/A"}, labels={"spaces/A": "A"})
    assert plan.posts[0].text.splitlines()[1:] == [
        "- #701: 2 h, Login UAT passed. (status changed in OpenProject from In progress to Tested)",
        "- #702 Export: status changed in OpenProject from New to In progress"]


def test_post_names_each_project_once_with_the_task_names_under_it():
    lines = [
        PreviewLine(1, 5, Decimal("2"), "Built it.", task_title="Setup build", project="GPL › Phase 2"),
        PreviewLine(2, 5, Decimal("1"), "Wrote docs.", task_title="Docs", project="GPL › Phase 2"),
        PreviewLine(3, 6, Decimal("3"), "Fixed login.", task_title="Login bug", project="GPL"),
    ]
    plan = plan_routed_posts(employee_name="Asha", dsr_date=DAY, lines=lines, roles_by_project={}, routes=[],
                             project_spaces={5: "spaces/A", 6: "spaces/A"}, labels={"spaces/A": "A"})
    assert plan.posts[0].text.splitlines() == [
        "Daily update for 2026-12-04 from Asha:",
        "*GPL › Phase 2*", "- #1 Setup build: 2 h, Built it.", "- #2 Docs: 1 h, Wrote docs.",
        "*GPL*", "- #3 Login bug: 3 h, Fixed login."]


def test_client_is_the_top_level_project():
    from daily_task_bot.clients.openproject import ProjectRecord
    projects = [ProjectRecord(1, "GPL", None), ProjectRecord(2, "Phase 2", 1), ProjectRecord(3, "Deep", 2)]
    assert client_and_sub(projects, 1, "GPL") == ("GPL", None)
    assert client_and_sub(projects, 3, "Deep") == ("GPL", "Deep")
    assert client_and_sub([], 9, "Unknown project") == ("Unknown project", None)
    assert client_and_sub(projects, None, None) == ("Other", None)
