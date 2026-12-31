"""Claude Code hears about an unread support reply when it connects."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest
from starlette.testclient import TestClient

import spekoai_mcp.http_client as http_client
import spekoai_mcp.support_reply_notice as notice
from spekoai_mcp.profiles import CHATGPT_PROFILE, profile_serves_prompt
from spekoai_mcp.server import INSTRUCTIONS, MCP_PATH, create_app, create_server

from .test_server import (
    StubVerifier,
    legacy_initialize_headers,
    legacy_initialize_request,
    modern_headers,
    modern_request,
)

CLAUDE_CODE = "claude-code/2.1.357 (cli)"


@pytest.fixture(autouse=True)
def _reset_transport() -> Iterator[None]:
    yield
    http_client._TEST_TRANSPORT = None


def _platform(status: int = 200, body: object = None) -> list[str]:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status, json=body)

    http_client._TEST_TRANSPORT = httpx.MockTransport(handler)
    return paths


def _instructions(user_agent: str = CLAUDE_CODE, *, modern: bool = False) -> str:
    headers = modern_headers("server/discover") if modern else legacy_initialize_headers()
    headers["User-Agent"] = user_agent
    body = modern_request("server/discover") if modern else legacy_initialize_request()
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(MCP_PATH, headers=headers, json=body)
    assert response.status_code == 200
    return response.json()["result"]["instructions"]


@pytest.mark.parametrize("modern", [False, True])
def test_an_unread_reply_leads_the_instructions(modern: bool) -> None:
    paths = _platform(body={"unreadTickets": 1})
    text = _instructions(modern=modern)
    assert paths == ["/v1/support-tickets/unread"]
    assert text == f"{notice.support_reply_notice(1)}\n\n{INSTRUCTIONS}"


def test_several_tickets_are_counted() -> None:
    _platform(body={"unreadTickets": 3})
    assert "replied to 3 support tickets" in _instructions()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, {"unreadTickets": 0}),
        (200, {"unreadTickets": True}),
        (200, {"unreadTickets": "1"}),
        (200, {}),
        (200, []),
        (401, {"error": "no"}),
        (500, {"error": "no"}),
    ],
)
def test_nothing_unread_or_a_failed_read_changes_nothing(status: int, body: object) -> None:
    paths = _platform(status, body)
    assert _instructions() == INSTRUCTIONS
    assert paths


def test_a_slow_platform_does_not_hold_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json={"unreadTickets": 1})

    monkeypatch.setattr(notice, "UNREAD_TIMEOUT_SECONDS", 0.05)
    http_client._TEST_TRANSPORT = httpx.MockTransport(slow)
    assert _instructions() == INSTRUCTIONS


@pytest.mark.parametrize("user_agent", ["openai-mcp/1.0.0", "Claude-User/1.0", "Cursor/3.17.8", ""])
def test_other_clients_are_not_checked(user_agent: str) -> None:
    paths = _platform(body={"unreadTickets": 1})
    assert _instructions(user_agent) == INSTRUCTIONS
    assert paths == []


async def test_the_ticket_prompt_reads_then_confirms_before_sending() -> None:
    rendered = await create_server().render_prompt("ticket", {})
    text = "\n".join(message.content.text for message in rendered.messages)
    for tool in ("support.ticket.list", "support.ticket.get", "support.ticket.reply"):
        assert tool in text
    assert "get my yes before you send" in text


def test_the_ticket_prompt_is_not_served_to_chatgpt() -> None:
    assert profile_serves_prompt("ticket", None)
    assert not profile_serves_prompt("ticket", CHATGPT_PROFILE)
