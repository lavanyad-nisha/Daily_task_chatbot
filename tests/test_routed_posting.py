"""Routed posting of DSR entries to project spaces (Phase D). Offline; fake Chat client."""

import asyncio
from datetime import date
from decimal import Decimal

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


class _Response:
    status_code = 400


class RejectedCard(Exception):
    """What httpx raises when Chat answers 400: it carries the response."""
    response = _Response()


class FakeChat:
    def __init__(self, fail_for=(), reject_cards=False):
        self.posts: list[tuple[str, str]] = []
        self.cards: list[tuple[str, dict]] = []
        self.fail_for = set(fail_for)
        self.reject_cards = reject_cards

    async def post_message(self, space, text):
        if space in self.fail_for:
            raise RuntimeError("boom")
        self.posts.append((space, text))
        return {"name": f"{space}/messages/1"}

    async def post_card(self, space, body):
        self.cards.append((space, body))
        if self.reject_cards:
            raise RejectedCard()
        return await self.post_message(space, body["fallbackText"])


def _plan(lines):
    return plan_routed_posts(employee_name="Lavanya D", dsr_date=DAY, lines=lines,
                             roles_by_project=ROLES, routes=ROUTES)


def test_one_message_per_space_listing_only_that_spaces_entries():
    plan = _plan([line(101, 10, "2", "Login UAT"), line(205, 7, "1.5", "Asset import")])
    assert [p.space_id for p in plan.posts] == ["spaces/GPLQA", "spaces/TEST"]
    gpl = plan.posts[0]
    assert "from Lavanya D" in gpl.text and "#101: 2 h, Login UAT" in gpl.text
    assert "#205" not in gpl.text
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


# ---- the post is a structured card ----------------------------------------------------------

def _texts(card):
    return [w["textParagraph"]["text"] for s in card["sections"] for w in s["widgets"] if "textParagraph" in w]


def test_the_post_is_a_card_with_a_header_a_total_and_a_section_per_project():
    lines = [
        PreviewLine(1, 5, Decimal("2.00"), "Built it.", task_title="Setup build", project="GPL > Phase 2"),
        PreviewLine(2, 5, Decimal("1.50"), "Wrote docs.", task_title="Docs", project="GPL > Phase 2",
                    status_note="status changed in OpenProject from In progress to Tested"),
        PreviewLine(3, 6, Decimal("3"), "Fixed login.", task_title="Login bug", project="GPL"),
        PreviewLine(4, 6, Decimal(0), "status changed in OpenProject from New to In progress", external=True,
                    task_title="Export", project="GPL"),
    ]
    plan = plan_routed_posts(employee_name="Asha", dsr_date=DAY, lines=lines, roles_by_project={}, routes=[],
                             project_spaces={5: "spaces/A", 6: "spaces/A"}, labels={"spaces/A": "A"})
    card = plan.posts[0].card
    assert card["header"] == {"title": "Daily update", "subtitle": "Asha · Wed, 25 Nov 2026"}
    assert [s.get("header") for s in card["sections"]] == [None, "GPL > Phase 2", "GPL"]
    assert _texts(card)[0] == "<b>3 tasks</b> · <b>6.5 h</b> reported · 1 status update in OpenProject"
    assert _texts(card)[1] == "<b>#1 Setup build</b> · 2 h<br>Built it."
    assert _texts(card)[2] == ("<b>#2 Docs</b> · 1.5 h<br>Wrote docs.<br>"
                               '<font color="#5F6368"><i>Status changed in OpenProject from In progress to Tested</i></font>')
    assert _texts(card)[4] == ('<b>#4 Export</b><br><font color="#5F6368"><i>Status changed in OpenProject from '
                               "New to In progress</i></font>")
    assert [w for w in card["sections"][1]["widgets"] if "divider" in w] == [{"divider": {}}]  # between tasks
    assert plan.posts[0].text.startswith("Daily update for 2026-11-25 from Asha:")  # the plain version stays


def test_work_text_is_escaped_so_it_cannot_change_the_layout():
    plan = _plan([line(101, 10, "1", "Fixed <b>login</b> & the 5 < 6 check")])
    assert "Fixed &lt;b&gt;login&lt;/b&gt; &amp; the 5 &lt; 6 check" in _texts(plan.posts[0].card)[1]


def test_a_card_is_posted_with_the_plain_text_as_fallback():
    chat = FakeChat()
    plans = _plan([line(101, 10), line(205, 7)]).posts
    outcomes = asyncio.run(send_plans(chat, plans, allow_writes=True, dry_run=False))
    assert [o["action"] for o in outcomes] == ["posted", "posted"]
    space, body = chat.cards[0]
    assert space == "spaces/GPLQA" and body["cardsV2"][0]["card"] is plans[0].card
    assert body["fallbackText"] == plans[0].text and "text" not in body


def test_when_chat_rejects_the_card_the_plain_text_is_posted_instead():
    chat = FakeChat(reject_cards=True)
    outcomes = asyncio.run(send_plans(chat, _plan([line(101, 10)]).posts, allow_writes=True, dry_run=False))
    assert outcomes[0]["action"] == "posted" and len(chat.posts) == 1 and "#101: 1 h, Work" in chat.posts[0][1]


def test_a_failure_that_is_not_a_rejection_is_not_retried_as_text():
    chat = FakeChat(fail_for={"spaces/GPLQA"})  # post_card -> post_message raises RuntimeError
    outcomes = asyncio.run(send_plans(chat, _plan([line(101, 10)]).posts, allow_writes=True, dry_run=False))
    assert outcomes[0]["action"] == "failed" and len(chat.cards) == 1 and chat.posts == []


def test_a_post_too_big_for_a_card_goes_out_as_plain_text():
    lines = [line(1000 + i, 10, "0.5", "Work") for i in range(60)]
    plan = _plan(lines)
    assert plan.posts[0].card is None
    chat = FakeChat()
    asyncio.run(send_plans(chat, plan.posts, allow_writes=True, dry_run=False))
    assert chat.cards == [] and len(chat.posts) == 1
