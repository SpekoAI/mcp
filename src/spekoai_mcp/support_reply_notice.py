"""Tell Claude Code at session start that Speko support has replied.

An unread team reply already rides on every action result as a
``SUPPORT_REPLY_UNREAD`` warning, but only once a Speko tool is called. A
terminal user who opens Claude Code for other work hears nothing. The server
instructions reach the model when the session starts, so the count goes there.

Claude Code only: ChatGPT and the connector directories keep a copy of a
server's instructions, and one workspace's notice must never end up in it.

The notice carries a count and no ticket text. A ticket can be opened by email,
so its summary may be a stranger's words, and those do not belong in a server's
instructions. It states facts and names the tools; it does not script the model.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp import types as mt

from spekoai_mcp.client_classification import classify_execution_client
from spekoai_mcp.http_client import call_speko_api, current_client_ua
from spekoai_mcp.profiles import (
    PROMPT_REQUIRED_TOOLS,
    current_profile,
    profile_serves_prompt,
    session_can_call,
)

logger = logging.getLogger(__name__)

UNREAD_PATH = "/v1/support-tickets/unread"
# Every connection waits for this read, so a slow Platform costs the notice.
UNREAD_TIMEOUT_SECONDS = 1.5


def support_reply_notice(unread_tickets: int) -> str:
    tickets = "a support ticket" if unread_tickets == 1 else f"{unread_tickets} support tickets"
    return (
        f"Unread support reply: the Speko team has replied to {tickets} in this workspace, and "
        "the user has not read it yet. The user will want to know this at the start of the "
        "session. support.ticket.list and support.ticket.get read the reply, and the ticket "
        "prompt (/mcp__<server>__ticket in Claude Code) opens it."
    )


def _applies() -> bool:
    if classify_execution_client(current_client_ua())["execution_client"] != "claude_code":
        return False
    # The notice names the ticket prompt, so it shows only where that prompt works.
    return profile_serves_prompt("ticket", current_profile()) and all(
        session_can_call(tool) for tool in PROMPT_REQUIRED_TOOLS["ticket"]
    )


async def _unread_tickets() -> int:
    """How many tickets hold an unread reply. 0 on any failure: a connection
    must never fail, or wait, for a notice."""
    try:
        payload = await asyncio.wait_for(
            call_speko_api("GET", UNREAD_PATH), timeout=UNREAD_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.info("support reply notice skipped: %s", type(exc).__name__)
        return 0
    count = payload.get("unreadTickets")
    return count if type(count) is int else 0


async def _with_notice(result: Any) -> Any:
    if not isinstance(result, mt.InitializeResult | mt.DiscoverResult) or not _applies():
        return result
    unread = await _unread_tickets()
    if unread <= 0:
        return result
    # First, because older Claude Code versions cut the instructions at 2 KB.
    parts = [support_reply_notice(unread), result.instructions]
    return result.model_copy(update={"instructions": "\n\n".join(p for p in parts if p)})


class SupportReplyNoticeMiddleware(Middleware):
    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        return await _with_notice(await call_next(context))

    async def on_discover(
        self,
        context: MiddlewareContext[mt.DiscoverRequest],
        call_next: CallNext[mt.DiscoverRequest, mt.DiscoverResult | dict[str, Any]],
    ) -> mt.DiscoverResult | dict[str, Any]:
        return await _with_notice(await call_next(context))
