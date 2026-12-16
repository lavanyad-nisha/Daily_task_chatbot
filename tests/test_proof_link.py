"""The proof link: the client call, and the scheduled sync that backs up the instant send (fake OpenProject)."""

import json
from dataclasses import replace

import httpx
import pytest
import respx
from test_openproject_progress import (  # noqa: F401  (fixtures and fakes shared with the progress tests)
    NOW,
    OP_USER,
    WP,
    FakeOpenProject,
    factory,
    needs_db,
    record,
    run,
    seed,
)

from daily_task_bot.clients.openproject import OpenProjectClient, WritesDisabledError
from daily_task_bot.db.models import DsrEntry
from daily_task_bot.services.openproject_time_sync import enqueue_for_submission

BASE = "https://op.example"


@pytest.mark.asyncio
@respx.mock
async def test_the_comment_body_carries_only_the_comment():
    post = respx.post(f"{BASE}/api/v3/work_packages/2481/activities").mock(return_value=httpx.Response(201, json={}))
    async with OpenProjectClient(BASE, "k", writes_enabled=True) as op:
        await op.add_work_package_comment(2481, "Proof link: https://p.example/a")
    assert json.loads(post.calls[0].request.content) == {"comment": {"raw": "Proof link: https://p.example/a"}}


@pytest.mark.asyncio
@respx.mock
async def test_a_comment_is_refused_while_writes_are_disabled():
    post = respx.post(f"{BASE}/api/v3/work_packages/2481/activities").mock(return_value=httpx.Response(201, json={}))
    async with OpenProjectClient(BASE, "k") as op:
        with pytest.raises(WritesDisabledError):
            await op.add_work_package_comment(2481, "x")
    assert post.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_the_comments_on_a_task_are_read_with_a_get():
    respx.get(f"{BASE}/api/v3/work_packages/2481/activities").mock(return_value=httpx.Response(200, json={
        "_embedded": {"elements": [{"comment": {"raw": "first"}}, {"comment": {"raw": ""}}, {"comment": None},
                                   {"comment": {"raw": "second"}}]}}))
    async with OpenProjectClient(BASE, "k") as op:
        assert await op.list_work_package_comments(2481) == ["first", "second"]


class Op(FakeOpenProject):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.comments: list[str] = []

    async def list_work_package_comments(self, work_package_id):
        return list(self.comments)

    async def add_work_package_comment(self, work_package_id, text):
        self.comments.append(text)


def _add_link(factory, entry_id, link):
    with factory() as s:
        s.get(DsrEntry, entry_id).proof_link = link
        s.commit()
        enqueue_for_submission(s, s.get(DsrEntry, entry_id).submission, go_live=NOW.date().replace(year=2026, month=1, day=1))
        s.commit()


@needs_db
def test_the_scheduled_sync_posts_the_proof_link_once(factory):
    entry_id, _ = seed(factory)
    _add_link(factory, entry_id, "https://p.example/a")
    op = Op()
    run(factory, op)
    run(factory, op)
    [text] = op.comments
    assert text.startswith("Proof link: https://p.example/a\n[dtb:dsr-entry:") and record(
        factory, entry_id, "openproject_comment").status == "sent"


@needs_db
def test_no_comment_record_is_made_without_a_proof_link(factory):
    entry_id, _ = seed(factory)
    assert record(factory, entry_id, "openproject_comment") is None


@needs_db
def test_a_task_given_to_someone_else_is_not_commented_on(factory):
    entry_id, _ = seed(factory)
    _add_link(factory, entry_id, "https://p.example/a")
    op = Op()
    op.wp = replace(op.wp, assignee_id=OP_USER + 1)
    run(factory, op)
    assert op.comments == [] and record(factory, entry_id, "openproject_comment").status == "needs_review"


@needs_db
def test_a_closed_task_still_gets_its_proof_link(factory):
    entry_id, _ = seed(factory)
    _add_link(factory, entry_id, "https://p.example/a")
    op = Op()
    op.wp = replace(op.wp, status_is_closed=True)
    import asyncio

    from sqlalchemy import select

    from daily_task_bot.db.models import ExternalSyncRecord
    from daily_task_bot.services.openproject_time_sync import process_record
    with factory() as s:
        rec = s.scalar(select(ExternalSyncRecord).where(ExternalSyncRecord.target == "openproject_comment"))
        result = asyncio.run(process_record(s, rec, op, now=NOW, statuses=asyncio.run(op.get_statuses())))
        s.commit()
    assert result.action == "posted" and len(op.comments) == 1
