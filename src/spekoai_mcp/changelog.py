"""The public changelog, read live for `docs.get("changelog")`.

The bundled docs are as old as the last server build; "what is new" needs the
page as it is now. A feed that cannot be read gives the page's link, not an
error.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import anyio
import httpx

from spekoai_mcp.docs import without_plan_prices
from spekoai_mcp.payment import hides_pricing

CHANGELOG_FEED_URL = "https://speko.com/changelog.json"
CHANGELOG_PAGE_URL = "https://speko.com/changelog"

# For the whole read, however slowly the bytes arrive.
_TIMEOUT_S = 4.0
_CACHE_S = 300.0
# After a failed read, so that a feed that is down does not slow every call.
_RETRY_S = 30.0
_MAX_FEED_BYTES = 2_000_000
_MAX_ENTRIES = 20
_MAX_ENTRY_CHARS = 1_500
_MAX_TITLE_CHARS = 200

# On a surface that names no price, the bundled docs keep vendor list prices as
# benchmark data. The changelog's amounts are what Speko charges and its launch
# rates, so every sentence with one goes.
_AMOUNT_RE = re.compile(r"[$€£₹]\s?\d|\d\s?¢|(?i:\blaunch (?:rate|price)s?\b)")
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.;])\s+")

logger = logging.getLogger(__name__)

# The last text read, and when to read the feed again (monotonic seconds).
_text: str | None = None
_read_again_at = 0.0


async def read_changelog() -> str:
    """The newest changelog entries as Markdown, newest first."""
    global _text, _read_again_at
    if time.monotonic() >= _read_again_at:
        try:
            _text = _render(await _fetch_feed())
            _read_again_at = time.monotonic() + _CACHE_S
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            logger.warning("changelog feed not read: %s", type(exc).__name__)
            _read_again_at = time.monotonic() + _RETRY_S
    if _text is None:
        return (
            "# Speko changelog\n\n"
            f"The changelog could not be read right now. Open it at {CHANGELOG_PAGE_URL}\n"
        )
    return _without_prices(_text) if hides_pricing() else _text


async def _fetch_feed() -> Any:
    body = bytearray()
    with anyio.fail_after(_TIMEOUT_S):
        async with (
            httpx.AsyncClient(timeout=_TIMEOUT_S, follow_redirects=True) as client,
            client.stream("GET", CHANGELOG_FEED_URL) as response,
        ):
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_FEED_BYTES:
                    raise ValueError("feed too large")
    return json.loads(body)


def _without_prices(text: str) -> str:
    lines: list[str] = []
    for line in without_plan_prices(text).splitlines():
        if not _AMOUNT_RE.search(line):
            lines.append(line)
        elif line.startswith("## "):
            # The entry stays under its date.
            lines.append(f"{line[:13]} Update")
        else:
            kept = [part for part in _SENTENCE_BREAK_RE.split(line) if not _AMOUNT_RE.search(part)]
            if kept:
                lines.append(" ".join(kept))
    return "\n".join(lines) + "\n"


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def _render(feed: Any) -> str:
    items = feed.get("items") if isinstance(feed, dict) else None
    entries = [
        item
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("title"), str)
    ]
    if not entries:
        raise ValueError("feed has no entries")
    # Dates are ISO 8601 in UTC, so text order is time order.
    entries.sort(key=lambda item: str(item.get("date_published") or ""), reverse=True)
    shown = entries[:_MAX_ENTRIES]
    parts = [
        "# Speko changelog",
        f"The {len(shown)} newest entries, newest first. All entries: {CHANGELOG_PAGE_URL}",
        *(_entry(item) for item in shown),
    ]
    return "\n\n".join(parts) + "\n"


def _entry(item: dict[str, Any]) -> str:
    date = str(item.get("date_published") or "")[:10]
    text = _shorten(str(item.get("content_text") or "").strip(), _MAX_ENTRY_CHARS)
    title = _shorten(" ".join(item["title"].split()), _MAX_TITLE_CHARS)
    heading = " ".join(part for part in ("##", date, title) if part)
    lines = [heading, text, str(item.get("url") or "")[:_MAX_TITLE_CHARS]]
    return "\n\n".join(line for line in lines if line)
