"""Routed posting of DSR entries to project spaces (Phase D). Offline; fake Chat client."""

import asyncio
from datetime import date
from decimal import Decimal

import pytest

from daily_task_bot.domain.routing import Route
from daily_task_bot.services.dsr_preview import PreviewLine
from daily_task_bot.services.routed_posting import plan_routed_posts, send_plans

DAY = date(2026, 11, 25)
ROUTES = [
    Route(openproject_project_id=10, role_name="QA", chat_space_id="spaces/GPLQA", space_label="C-GPL-QA"),
    Route(openproject_project_id=7, role_name="Project Manager", chat_space_id="spaces/TEST",
          space_label="Test-Bot"),
]
ROLES = {10: ["QA"], 7: ["Project Manager"], 11: ["Team Member"]}


def line(wp, project, hours="1", work="Work"):
    return PreviewLine(work_package_id=wp, project_id=project, hours=Decimal(hours), work_done=work)


class FakeChat:
    def __init__(self, fail_for=()):
        self.posts: list[tuple[str, str]] = []
        self.fail_for = set(fail_for)

    async def post_message(self, space, text):
        if space in self.fail_for:
            raise RuntimeError("boom")
        self.posts.append((space, text))
        return {"name": f"{space}/messages/1"}


def _plan(lines):
    return plan_routed_posts(employee_name="Lavanya D", dsr_date=DAY, lines=lines,
                             roles_by_project=ROLES, routes=ROUTES)


def test_one_message_per_space_listing_only_that_spaces_entries():
    plan = _plan([line(101, 10, "2", "Login UAT"), line(205, 7, "1.5", "Asset import")])
    assert [p.space_id for p in plan.posts] == ["spaces/GPLQA", "spaces/TEST"]
    gpl = plan.posts[0]
    assert gpl.text.startswith("*DSR 25-11-2026* · Lavanya D") and "Login UAT" in gpl.text
    assert "Asset import" not in gpl.text and "#101" not in gpl.text and " h" not in gpl.text
    assert gpl.work_package_ids == (101,)


def test_unroutable_entries_are_not_posted_but_returned_for_review():
    plan = _plan([line(101, 10), line(310, 11, "1", "Report check")])
    assert [p.space_id for p in plan.posts] == ["spaces/GPLQA"]
    assert [(l.work_package_id, reason) for l, reason in plan.flagged] == [
        (310, "no active route for this project and role")]


def test_dry_run_sends_nothing_even_when_writes_are_allowed():
    chat = FakeChat()
    outcomes = asyncio.run(send_plans(chat, _plan([line(101, 10)]).posts, allow_writes=True, dry_run=True))
    assert chat.posts == []
    assert outcomes[0]["action"] == "would_post"


def test_writes_off_sends_nothing_even_when_not_dry_run():
    chat = FakeChat()
    outcomes = asyncio.run(send_plans(chat, _plan([line(101, 10)]).posts, allow_writes=False, dry_run=False))
    assert chat.posts == []
    assert outcomes[0]["action"] == "would_post"


def test_both_gates_open_posts_each_space_once():
    chat = FakeChat()
    plans = _plan([line(101, 10), line(205, 7)]).posts
    outcomes = asyncio.run(send_plans(chat, plans, allow_writes=True, dry_run=False))
    assert [s for s, _ in chat.posts] == ["spaces/GPLQA", "spaces/TEST"]
    assert all(o["action"] == "posted" for o in outcomes)


def test_one_failing_space_does_not_stop_the_others():
    chat = FakeChat(fail_for={"spaces/GPLQA"})
    plans = _plan([line(101, 10), line(205, 7)]).posts
    outcomes = asyncio.run(send_plans(chat, plans, allow_writes=True, dry_run=False))
    assert [o["action"] for o in outcomes] == ["failed", "posted"]
    assert outcomes[0]["error"] == "RuntimeError"
    assert [s for s, _ in chat.posts] == ["spaces/TEST"]


# ---- the post is a plain status update ----------------------------------------------------------

def test_the_post_is_dsr_title_then_each_project_in_bold_with_one_bullet_per_sentence():
    lines = [
        PreviewLine(1, 5, Decimal("2.00"), "Studied vendor onboarding. Explored the process.\nIdentified the roles.",
                    task_title="Vendor onboarding", project="Procurement intelligence", status="In progress"),
        PreviewLine(2, 5, Decimal("1.50"), "Wrote docs.", task_title="Docs", project="Procurement intelligence",
                    status="Tested"),
        PreviewLine(3, 6, Decimal("3"), "Fixed login.", task_title="Login bug", project="GPL", status="Developed"),
        PreviewLine(4, 6, Decimal(0), "status changed in OpenProject from New to In progress", external=True,
                    task_title="Export", project="GPL", status="In progress"),
    ]
    plan = plan_routed_posts(employee_name="Asha", dsr_date=date(2026, 12, 16), lines=lines, roles_by_project={},
                             routes=[], project_spaces={5: "spaces/A", 6: "spaces/A"}, labels={"spaces/A": "A"})
    assert plan.posts[0].text == (
        "*DSR 16-12-2026* · Asha\n"
        "\n*Procurement intelligence*\n"
        "- Studied vendor onboarding.\n- Explored the process.\n- Identified the roles.\n- Wrote docs.\n"
        "\n*GPL*\n"
        "- Fixed login.\n- Export")  # a status change made in OpenProject has no text: its title is shown
    shown = plan.posts[0].text
    assert "#" not in shown and " h" not in shown and "Status" not in shown and "Vendor onboarding" not in shown


def test_a_decimal_or_abbreviation_does_not_split_a_bullet():
    plan = _plan([line(101, 10, "1", "Cut load time from 2.5 s to 1.2 s, e.g. on login. Checked the logs.")])
    assert plan.posts[0].text.count("\n- ") == 2


@pytest.mark.parametrize("typed, bullets", [
    ("1. Fixed login\n2. Tested export", ["Fixed login", "Tested export"]),
    ("1) Fixed login. 2) Tested export.", ["Fixed login.", "Tested export."]),
    ("- Fixed login\n• Tested export\n* Wrote docs", ["Fixed login", "Tested export", "Wrote docs"]),
    ("Met Dr. Rao. Closed No. 5 on the list.", ["Met Dr. Rao.", "Closed No. 5 on the list."]),
    ("12 bugs fixed. 2.5 h saved.", ["12 bugs fixed.", "2.5 h saved."])])
def test_lists_and_short_forms_keep_one_bullet_per_point(typed, bullets):
    text = _plan([line(101, 10, "1", typed)]).posts[0].text
    assert [row[2:] for row in text.splitlines() if row.startswith("- ")] == bullets


def test_typed_text_cannot_mention_the_space():
    text = _plan([line(101, 10, "1", "Told <users/all> the 5 < 6 check works")]).posts[0].text
    assert "- Told ‹users/all› the 5 ‹ 6 check works" in text and "<" not in text


def test_the_post_goes_out_as_one_plain_message_per_space():
    chat = FakeChat()
    plans = _plan([line(101, 10), line(205, 7)]).posts
    outcomes = asyncio.run(send_plans(chat, plans, allow_writes=True, dry_run=False))
    assert [o["action"] for o in outcomes] == ["posted", "posted"]
    assert chat.posts == [("spaces/GPLQA", plans[0].text), ("spaces/TEST", plans[1].text)]
