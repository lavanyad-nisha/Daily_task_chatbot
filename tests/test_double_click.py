"""Two events from one person at the same time, through the real endpoint with its own sessions (as on the server)."""

import asyncio
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_dsr_pages import (  # noqa: F401  (engine is a fixture)
    CHAT_USER,
    LIVE,
    OP_USER,
    TEST_URL,
    TZ,
    LiveOpenProject,
    _click,
    _settings,
    engine,
    pytestmark_db,
)

from daily_task_bot.api import chat as chat_api
from daily_task_bot.api.chat import get_settings
from daily_task_bot.api.internal import get_openproject_port, get_session_factory
from daily_task_bot.db.engine import make_engine, make_session_factory
from daily_task_bot.db.models import DsrEntry, DsrSubmission, Employee, ExternalSyncRecord
from daily_task_bot.domain.chat_cards import PAGE_SAVE
from daily_task_bot.main import app


class SlowOpenProject(LiveOpenProject):
    async def create_time_entry(self, payload):
        await asyncio.sleep(0.1)
        return await super().create_time_entry(payload)


@pytest.fixture
def person(engine):  # noqa: F811
    email = f"double-{datetime.now(TZ).timestamp()}@example.com"
    with Session(engine) as s:
        s.add(Employee(name="Double", email=email, openproject_user_id=OP_USER, chat_user_id=CHAT_USER, is_active=True))
        s.commit()
    yield email
    with Session(engine) as s:
        emp = s.scalar(select(Employee).where(Employee.email == email))
        for record in s.scalars(select(ExternalSyncRecord).where(ExternalSyncRecord.employee_id == emp.id)):
            s.delete(record)
        s.flush()
        for sub in s.scalars(select(DsrSubmission).where(DsrSubmission.employee_id == emp.id)):
            for entry in s.scalars(select(DsrEntry).where(DsrEntry.submission_id == sub.id)):
                s.delete(entry)
            s.flush()
            s.delete(sub)
        s.flush()
        s.delete(emp)
        s.commit()


def _post_all(monkeypatch, op, events):
    # A short lock timeout, so a regression fails this test instead of hanging the whole run.
    factory = make_session_factory(make_engine(TEST_URL, lock_timeout_ms=1500))
    settings = _settings(chat_endpoint_audience="https://x/chat", **LIVE)
    app.dependency_overrides.update({get_settings: lambda: settings, get_session_factory: lambda: factory,
                                     get_openproject_port: lambda: op})
    monkeypatch.setattr(chat_api, "verify_chat_token", lambda *a: None)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return await asyncio.gather(*(client.post("/chat", json=e, headers={"Authorization": "Bearer t"})
                                          for e in events))
    try:
        return [r.json() for r in asyncio.run(go())]
    finally:
        app.dependency_overrides.clear()


@pytestmark_db
def test_a_double_click_on_save_sends_the_hours_once_and_does_not_hang(engine, person, monkeypatch):  # noqa: F811
    op = SlowOpenProject()
    today = datetime.now(TZ).date()
    click = _click(101, PAGE_SAVE, hours="1", work="done", day=today)
    replies = _post_all(monkeypatch, op, [click, click])
    assert len(op.time_entries) == 1
    assert all("cardsV2" in r for r in replies), replies  # neither click got the "something went wrong" text
    with Session(engine) as s:
        rows = s.scalars(select(ExternalSyncRecord).join(Employee, Employee.id == ExternalSyncRecord.employee_id)
                         .where(Employee.email == person)).all()
        assert [r.status for r in rows if r.target == "openproject_time"] == ["sent"]


@pytestmark_db
def test_the_saved_report_survives_a_failure_while_sending(engine, person, monkeypatch):  # noqa: F811
    """The hours reached OpenProject and then something broke: the report must still be there, or typing it again
    would log the hours twice."""
    op = LiveOpenProject()

    async def broken(*a, **k):
        raise RuntimeError("boom")
    op.update_work_package_progress = broken
    event = _click(101, PAGE_SAVE, hours="1", work="done", remaining_hours="1", day=datetime.now(TZ).date())
    _post_all(monkeypatch, op, [event])
    assert len(op.time_entries) == 1
    with Session(engine) as s:
        entries = s.scalars(select(DsrEntry).join(DsrSubmission).join(
            Employee, Employee.id == DsrSubmission.employee_id).where(Employee.email == person)).all()
        assert [e.work_package_id for e in entries] == [101]


@pytestmark_db
def test_the_app_gives_up_on_a_lock_instead_of_waiting_for_ever(engine, person):  # noqa: F811
    lock = text("SELECT id FROM employees WHERE email = :e FOR UPDATE")
    with Session(engine) as holder, Session(make_engine(TEST_URL, lock_timeout_ms=200)) as waiter:
        holder.execute(lock, {"e": person})
        with pytest.raises(OperationalError):
            waiter.execute(lock, {"e": person})
