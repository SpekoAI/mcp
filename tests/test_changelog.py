"""`docs.get("changelog")` reads the public changelog live."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest

from spekoai_mcp import changelog
from spekoai_mcp.docs import format_index
from spekoai_mcp.docs_tools import DOC_PAGE_CHARS, get_doc
from spekoai_mcp.profiles import CHATGPT_PROFILE, DEFAULT_PROFILE_ENV_VAR
from spekoai_mcp.search import search


def _item(day: int, **over: Any) -> dict[str, Any]:
    return {
        "title": f"Release {day}",
        "url": f"https://speko.com/changelog#r{day}",
        "content_text": f"Text {day}.",
        "date_published": f"2026-11-{day:02d}T00:00:00Z",
        **over,
    }


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The feed the server reads: set `reply`; `reads` counts requests."""
    state: dict[str, Any] = {"reads": 0, "now": 1_000.0}

    def handle(request: httpx.Request) -> httpx.Response:
        state["reads"] += 1
        assert str(request.url) == changelog.CHANGELOG_FEED_URL
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = httpx.AsyncClient

    def fake_client(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["timeout"] <= 5
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(changelog.httpx, "AsyncClient", fake_client)
    # Only this module's clock: the event loop runs on the real one.
    monkeypatch.setattr(changelog, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    monkeypatch.setattr(changelog, "_text", None)
    monkeypatch.setattr(changelog, "_read_again_at", 0.0)
    return state


async def test_newest_entries_come_first_and_the_size_is_bounded(feed: dict[str, Any]) -> None:
    items = [_item(day, content_text="x" * 9_000) for day in range(1, 29)]
    feed["reply"] = httpx.Response(200, json={"items": items})
    page = await get_doc("changelog", max_chars=40_000)
    text = str(page["text"])
    assert text.index("## 2026-11-28 Release 28") < text.index("## 2026-11-27 Release 27")
    assert "https://speko.com/changelog#r28" in text
    assert text.count("\n## ") == changelog._MAX_ENTRIES
    assert "Release 1\n" not in text
    assert page["total_chars"] < 2 * DOC_PAGE_CHARS


async def test_the_feed_is_cached_for_a_few_minutes(feed: dict[str, Any]) -> None:
    feed["reply"] = httpx.Response(200, json={"items": [_item(1)]})
    await get_doc("changelog")
    await get_doc("changelog")
    assert feed["reads"] == 1

    feed["now"] += changelog._CACHE_S
    feed["reply"] = httpx.Response(200, json={"items": [_item(2)]})
    assert "Release 2" in str((await get_doc("changelog"))["text"])

    # A later failure keeps the last text.
    feed["now"] += changelog._CACHE_S
    feed["reply"] = httpx.Response(503)
    assert "Release 2" in str((await get_doc("changelog"))["text"])


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ConnectTimeout("slow"),
        httpx.Response(500),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"items": []}),
    ],
)
async def test_a_feed_that_fails_gives_the_page_link(feed: dict[str, Any], reply: Any) -> None:
    feed["reply"] = reply
    page = await get_doc("changelog")
    assert changelog.CHANGELOG_PAGE_URL in str(page["text"])
    await get_doc("changelog")
    assert feed["reads"] == 1


def test_the_changelog_is_listed_and_found_without_reading_the_feed(feed: dict[str, Any]) -> None:
    assert "spekoai://docs/changelog" in format_index()
    for query in ("what is new", "what's new"):
        assert search(query, 5)[0].slug == "changelog"
    assert "changelog" in [hit.slug for hit in search("changelog", 5)]
    assert feed["reads"] == 0


class _Body(httpx.AsyncByteStream):
    """A feed that never ends: `sent` counts the bytes that were read."""

    def __init__(self, chunk: bytes, delay: float = 0) -> None:
        self.chunk, self.delay, self.sent = chunk, delay, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await anyio.sleep(self.delay)
            self.sent += len(self.chunk)
            yield self.chunk


async def test_a_feed_over_the_size_limit_is_not_read_to_the_end(feed: dict[str, Any]) -> None:
    body = _Body(b" " * 100_000)
    feed["reply"] = httpx.Response(200, stream=body)
    assert changelog.CHANGELOG_PAGE_URL in await changelog.read_changelog()
    assert body.sent <= changelog._MAX_FEED_BYTES + 100_000


async def test_a_feed_that_trickles_is_given_up_on(
    feed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(changelog, "_TIMEOUT_S", 0.1)
    # Each byte comes well inside the read timeout, so only a total limit ends it.
    feed["reply"] = httpx.Response(200, stream=_Body(b" ", delay=0.01))
    with anyio.fail_after(5):
        assert changelog.CHANGELOG_PAGE_URL in await changelog.read_changelog()


async def test_a_long_title_is_cut_and_stays_on_one_line(feed: dict[str, Any]) -> None:
    feed["reply"] = httpx.Response(200, json={"items": [_item(1, title="new\n" * 5_000)]})
    heading = next(
        line for line in (await changelog.read_changelog()).splitlines() if line.startswith("## ")
    )
    assert heading.startswith("## 2026-11-01 new new")
    assert len(heading) < 250


async def test_a_surface_without_prices_reads_no_amount_or_launch_rate(
    feed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [
        _item(
            2,
            content_text=(
                "A new voice model. It costs $15 per 1M characters. It speaks 12 languages.\n"
                "At a launch rate through December. From then the list price is \u20b96 an hour.\n"
                "Billed at list price plus your plan's markup: 10% on pay as you go."
            ),
        ),
        _item(1, title="New model at $1 per hour", content_text="It is fast."),
    ]
    feed["reply"] = httpx.Response(200, json={"items": items})
    monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    assert "$15" in await changelog.read_changelog()

    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, CHATGPT_PROFILE)
    text = await changelog.read_changelog()
    for gone in ("$", "\u20b9", "launch rate", "markup"):
        assert gone not in text
    assert "A new voice model. It speaks 12 languages." in text
    assert "## 2026-11-01 Update" in text and "It is fast." in text
