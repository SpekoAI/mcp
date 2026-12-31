"""Tiny full-text search over the bundled docs.

No external deps — a case-insensitive substring match with a simple
token-overlap score, plus a snippet around the first hit. Good enough
for the ~20 short markdown files we ship; an agent that wants more
precision can just read the index resource and follow slugs directly.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

from pydantic import BaseModel, Field

from spekoai_mcp.docs import DocEntry, all_slugs, get_entry, read_doc
from spekoai_mcp.payment import hides_pricing

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_MAX_COUNTED_HITS = 10

# For the title-and-summary match only: question words carry no topic, and a
# question says "cost" where a page title says "pricing".
_QUESTION_WORDS = frozenset(
    "a an and are can do does for how i in is it much of on the to what which who why with".split()
)
_PRICE_WORDS = "cost costing price priced pricing fee charge billing"
_SAME_TOPIC = {word: "price" for word in _PRICE_WORDS.split()}


def _fold(word: str) -> str:
    """One form for a word: "agents" and "agent", "cost" and "pricing"."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return _SAME_TOPIC.get(word, word)


def _topic_words(text: str) -> set[str]:
    return {_fold(t) for t in _tokenize(text) if t not in _QUESTION_WORDS}


# How often each query word appears in a doc, counted up to this many: a doc
# that covers the topic at length outranks one that names it once.
_TERM_CAP = 20


# A query is free text from any caller, the public endpoint included. Only
# its first words count, so one request cannot cause unbounded work.
MAX_QUERY_WORDS = 32
MAX_QUERY_CHARS = 500


@dataclass(frozen=True)
class _DocIndex:
    body: str
    lower: str
    tokens: frozenset[str]
    counts: Counter[str]


@lru_cache(maxsize=256)
def _index(slug: str, hide_prices: bool) -> _DocIndex:
    """One doc, lowercased and counted once per process and pricing mode.
    The bundle does not change while the process runs. `hide_prices` is part
    of the key because read_doc filters by it."""
    body = read_doc(slug)
    lower = body.lower()
    tokens = _tokenize(lower)
    return _DocIndex(body, lower, frozenset(tokens), Counter(_fold(t) for t in tokens))


def _coverage(counts: Counter[str], words: set[str]) -> float:
    if not words:
        return 0.0
    return sum(min(counts[word], _TERM_CAP) for word in words) / (_TERM_CAP * len(words))


def _words(s: str) -> str:
    """`s` as space-separated words, padded so a match is word-aligned."""
    return " " + " ".join(_tokenize(s)) + " "


def _tokenize(s: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(s)]


class DocHit(BaseModel):
    """One search result. Serialized verbatim to MCP clients."""

    slug: str = Field(description="Doc slug — read with spekoai://docs/{slug}.")
    title: str
    package_name: str
    kind: str
    score: float = Field(description="Higher = better match.")
    snippet: str = Field(description="~240 char excerpt around the first match, with ellipses.")
    offset: int = Field(
        description="Where the hit's paragraph starts in the doc: pass to docs.get as offset."
    )


@dataclass
class _Scored:
    slug: str
    score: float
    first_hit: int | None


def _snippet_around(body: str, idx: int, width: int = 240) -> str:
    start = max(0, idx - width // 2)
    end = min(len(body), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(body) else ""
    return prefix + body[start:end].strip() + suffix


# How far back a hit's offset may reach for the start of its paragraph.
_PARAGRAPH_REACH = 2_000


def _paragraph_start(body: str, idx: int) -> int:
    """The start of the paragraph that holds `idx`, so docs.get reads the hit
    in context; a long paragraph starts its page shortly before the hit."""
    floor = max(0, idx - _PARAGRAPH_REACH)
    blank = body.rfind("\n\n", floor, idx)
    return blank + 2 if blank >= 0 else max(0, idx - _PARAGRAPH_REACH // 4)


def search(query: str, limit: int = 5) -> list[DocHit]:
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return []

    words = _tokenize(query)[:MAX_QUERY_WORDS]
    query_tokens = set(words)
    query_topic = _topic_words(" ".join(words)) or query_tokens
    # Substring hits carry the most signal; use the raw query lowercased.
    q_lower = query.lower()

    scored: list[_Scored] = []
    # Carry (entry, body) forward so the result-building loop doesn't
    # re-read the top-N docs — `importlib.resources` isn't memoized, so
    # every `read_doc()` hits the filesystem. Bundle is small enough
    # that holding all bodies in memory during a single search is fine.
    cache: dict[str, tuple[DocEntry, str]] = {}
    hide_prices = hides_pricing()
    for slug in all_slugs():
        index = _index(slug, hide_prices)
        body, body_lower = index.body, index.lower
        entry = get_entry(slug)
        cache[slug] = (entry, body)

        first_sub_hit = body_lower.find(q_lower)
        substring_hits = 0
        if first_sub_hit >= 0:
            substring_hits = body_lower.count(q_lower)

        # Token overlap — Jaccard-ish, bounded.
        overlap = len(query_tokens & index.tokens) / max(len(query_tokens), 1)

        # Title bonus: if the raw query lands in the title or
        # package_name, weight it — cheapest strong signal we have.
        title_lower = (entry["title"] + " " + entry["package_name"]).lower()
        # Compared without punctuation too, so "text to speech benchmark"
        # matches the title "Text-to-Speech benchmark".
        title_bonus = (
            1.0 if q_lower in title_lower or _words(q_lower) in _words(title_lower) else 0.0
        )

        # The share of query words in the title, package and summary: a
        # question worded differently from a title ("text-to-speech
        # benchmark" for "Text-to-Speech benchmark") still finds the page
        # that is about it, not the largest doc that mentions every word.
        # The title counts twice: it names what the page is about.
        title_topic = _topic_words(title_lower)
        summary_topic = _topic_words(entry["summary"])
        about = sum(
            (2.0 if word in title_topic else 1.0 if word in summary_topic else 0.0)
            for word in query_topic
        ) / (2 * max(len(query_topic), 1))

        # Repeats count up to a cap, so a 2 MB export cannot win on bulk alone.
        score = (
            2.0 * min(substring_hits, _MAX_COUNTED_HITS)
            + 1.0 * overlap
            + 3.0 * title_bonus
            + 3.0 * about
            + 1.0 * _coverage(index.counts, query_topic)
        )
        if score > 0:
            scored.append(
                _Scored(
                    slug=slug,
                    score=score,
                    first_hit=first_sub_hit if first_sub_hit >= 0 else None,
                )
            )

    scored.sort(key=lambda s: s.score, reverse=True)
    top = scored[:limit]

    hits: list[DocHit] = []
    for s in top:
        entry, body = cache[s.slug]
        if s.first_hit is not None:
            snippet = _snippet_around(body, s.first_hit)
        else:
            # No substring hit but token overlap matched — show the
            # first non-blank paragraph so the result is still useful.
            snippet = _snippet_around(body, 0)
        hits.append(
            DocHit(
                slug=s.slug,
                title=entry["title"],
                package_name=entry["package_name"],
                kind=entry["kind"],
                score=round(s.score, 3),
                snippet=snippet,
                offset=_paragraph_start(body, s.first_hit) if s.first_hit is not None else 0,
            )
        )
    return hits
