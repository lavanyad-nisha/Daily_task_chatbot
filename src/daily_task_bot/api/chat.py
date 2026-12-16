"""Google Chat HTTP endpoint. Verified by Google's token, not the internal run secret.

Google calls POST /chat with a JSON event and a bearer token. Configure the Chat app's HTTP
endpoint to the public URL that routes here (for example .../daily-task-bot/chat), and set
DTB_CHAT_ENDPOINT_AUDIENCE to that same URL.

Both event formats are accepted:
- plain Chat app events, signed by chat@system.gserviceaccount.com
- Google Workspace add-on events (Chat app built as an add-on), signed by the project's add-on
  service account set in DTB_CHAT_ADDON_SERVICE_ACCOUNT
"""

import asyncio
import logging
import re
from typing import Any
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import sessionmaker

from daily_task_bot.api.addon import is_addon_event, to_addon_response, to_chat_event
from daily_task_bot.api.internal import get_openproject_port, get_session_factory
from daily_task_bot.clients.openproject import OpenProjectClient
from daily_task_bot.config import Settings, get_settings
from daily_task_bot.services.chat_events import ChatAuthError, handle_chat_event, verify_chat_token
from daily_task_bot.services.free_text import Interpreter, make_haiku_interpreter

router = APIRouter()
log = logging.getLogger("uvicorn.error")

FAILURE_TEXT = "Sorry, something went wrong on my side. Please try again in a few minutes."

# Chat reads <...> in message text as a link (<https://x|label>) or a mention (<users/123>).
# Anything else in angle brackets makes Chat reject the whole reply ("invalidContent").
_CHAT_MARKUP = re.compile(r"<(?:https?://|mailto:|users/)[^<>]*>")


def safe_chat_text(text: str) -> str:
    """Replace angle brackets that are not Chat links or mentions, so the reply is not rejected."""
    parts = []
    last = 0
    for match in _CHAT_MARKUP.finditer(text):
        parts.append(text[last:match.start()].replace("<", "‹").replace(">", "›"))
        parts.append(match.group(0))
        last = match.end()
    parts.append(text[last:].replace("<", "‹").replace(">", "›"))
    return "".join(parts)


def _safe_body(body: dict[str, Any]) -> dict[str, Any]:
    if isinstance(body.get("text"), str):
        return {**body, "text": safe_chat_text(body["text"])}
    return body


# One event at a time per person, until it is committed. Save sends to OpenProject while its transaction is open, so
# a double click would otherwise send twice, or wait in the database for the first click while holding up the event
# loop the first click needs to finish. The bot runs as one process, so a lock in memory is enough.
_PERSON_LOCKS: "WeakValueDictionary[str, asyncio.Lock]" = WeakValueDictionary()


def _person_lock(event: dict[str, Any]) -> asyncio.Lock:
    name = str((event.get("user") or {}).get("name") or "")
    return _PERSON_LOCKS.setdefault(name, asyncio.Lock()) if name else asyncio.Lock()


_interpreter: Interpreter | None = None


def get_free_text_interpreter(settings: Settings = Depends(get_settings)) -> Interpreter | None:
    """The Haiku reader for free-text updates, or None when the feature or the key is off."""
    global _interpreter
    if not settings.free_text_updates or settings.anthropic_api_key is None:
        return None
    if _interpreter is None:
        _interpreter = make_haiku_interpreter(settings.anthropic_api_key.get_secret_value())
    return _interpreter


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    return authorization.split(" ", 1)[1].strip()


@router.post("/chat")
async def chat_event(
    request: Request,
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    factory: sessionmaker = Depends(get_session_factory),
    op_client: OpenProjectClient = Depends(get_openproject_port),
    interpreter: Interpreter | None = Depends(get_free_text_interpreter),
) -> dict[str, Any]:
    if not settings.chat_endpoint_audience:
        raise HTTPException(status_code=503, detail="chat endpoint audience is not configured")
    try:
        verify_chat_token(_bearer(authorization), settings.chat_endpoint_audience,
                          settings.chat_addon_service_account)
    except ChatAuthError as exc:
        log.warning("chat token refused: %s", exc)
        raise HTTPException(status_code=401, detail="invalid Chat token") from exc

    raw = await request.json()
    addon = is_addon_event(raw)
    event = to_chat_event(raw) if addon else raw

    async with _person_lock(event):
        body = await _handle(event, factory, op_client, settings, interpreter)
    body = _safe_body(body)
    if addon:
        return to_addon_response(body, settings.chat_endpoint_audience, event.get("type"))
    return body


async def _handle(event: dict[str, Any], factory: sessionmaker, op_client: OpenProjectClient, settings: Settings,
                  interpreter: Interpreter | None) -> dict[str, Any]:
    with factory() as session:
        try:
            body = await handle_chat_event(event, session=session, op_client=op_client, settings=settings,
                                           interpreter=interpreter)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("chat event failed (type=%s)", event.get("type"))
            body = {"text": FAILURE_TEXT}
    return body
