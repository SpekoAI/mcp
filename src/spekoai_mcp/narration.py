"""Pure helpers for long narration: script splitting and timing assembly.

Some voice models refuse a long script, or cannot finish it inside one request
(TEXT_TOO_LONG). `audio.synthesize` then voices the script in parts and joins
them on the server. These helpers hold what needs no network.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# About 3.5 minutes of speech per part.
PART_MAX_CHARS = 3000
# The first part goes alone: it settles the provider, model and sample rate for
# the rest and shows how fast that model is. Short, so that the rest have time.
FIRST_PART_MAX_CHARS = 600


@dataclass(eq=False)
class Part:
    """One piece of the script (`text[start:end]`) and what became of it."""

    start: int
    end: int
    text: str
    # The server's `delivery: "link"` answer, once voiced.
    link: dict[str, Any] | None = None
    # The audio itself, when the server voiced the part but could not store it.
    audio: bytes | None = None
    error: str | None = None
    # The request may have reached a provider, so sending it again can bill twice.
    may_be_billed: bool = False
    retried: bool = False
    resplits: int = 0

    @property
    def voiced(self) -> bool:
        return self.link is not None

    @property
    def seconds(self) -> float | None:
        value = (self.link or {}).get("durationSeconds")
        return float(value) if isinstance(value, int | float) else None


# Best place to cut first. CJK marks end a sentence without a space after them.
_CUTS = (
    re.compile(r"[.!?…؟।۔][\"'”’»)\]]*(?=\s)|[。！？][”’」』）]*|(?=\n\s*\n)"),
    re.compile(r"[,;:،][\"'”’»)\]]*(?=\s)|[、，；：]|(?=\n)"),
    re.compile(r"(?=\s)"),
)
# A stage direction is recognized by its brackets, so it is never cut in two.
_BRACKETED = re.compile(r"\[[^\[\]]*\]")


def _is_speakable(text: str, speak_bracketed: bool) -> bool:
    return any(ch.isalnum() for ch in (text if speak_bracketed else _BRACKETED.sub(" ", text)))


def split_script(
    text: str,
    max_chars: int = PART_MAX_CHARS,
    *,
    offset: int = 0,
    speak_bracketed: bool = False,
) -> list[Part]:
    """Split text into parts of at most max_chars, at sentence ends where possible.

    Each part is a verbatim slice; `offset` is where `text` starts in the full
    script. A slice with nothing to say (only spaces, symbols or stage
    directions) is left out, because the server refuses it.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    brackets = [match.span() for match in _BRACKETED.finditer(text)]
    starts = [start for start, _ in brackets]

    def allowed(cut: int) -> bool:
        index = bisect_right(starts, cut - 1) - 1
        return index < 0 or cut >= brackets[index][1]

    levels = [[m.end() for m in rx.finditer(text) if allowed(m.end())] for rx in _CUTS]
    parts: list[Part] = []
    at = 0
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        cut = len(text)
        if cut - at > max_chars:
            cut = at + max_chars
            for cuts in levels:
                index = bisect_right(cuts, at + max_chars) - 1
                if index >= 0 and cuts[index] > at:
                    cut = cuts[index]
                    break
        piece = text[at:cut].rstrip()
        if _is_speakable(piece, speak_bracketed):
            parts.append(Part(offset + at, offset + at + len(piece), piece))
        at = cut
    return parts


# Slowest speech, in characters per second. One Chinese, Japanese or Korean
# character is about a syllable, so that text takes far longer to say.
_SLOWEST_CHARS_PER_S = 10
_SLOWEST_SYLLABIC_CHARS_PER_S = 3
_SYLLABIC = re.compile("[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def longest_seconds(text: str) -> float:
    """An upper bound for how long the text takes to say."""
    syllabic = len(_SYLLABIC.findall(text))
    return syllabic / _SLOWEST_SYLLABIC_CHARS_PER_S + (len(text) - syllabic) / _SLOWEST_CHARS_PER_S


def chars_within(text: str, seconds: float) -> int:
    """How many characters of any stretch of this text are sure to fit in the time."""
    syllabic = _SYLLABIC.search(text) is not None
    return int(seconds * (_SLOWEST_SYLLABIC_CHARS_PER_S if syllabic else _SLOWEST_CHARS_PER_S))


def first_sentence(text: str, max_chars: int, *, speak_bracketed: bool = False) -> str:
    """The first sentence with something to say, cut at max_chars; "" for none."""
    parts = split_script(text, max_chars, speak_bracketed=speak_bracketed)
    if not parts:
        return ""
    sentence = _CUTS[0].search(parts[0].text)
    head = parts[0].text[: sentence.end()] if sentence else parts[0].text
    return head if _is_speakable(head, speak_bracketed) else parts[0].text


_TEXT_LENGTH_IN_MESSAGE = re.compile(r"Text is (\d+) characters")
_MAX_CHARS_IN_MESSAGE = re.compile(r"at most (\d+) characters")


def part_size_from_refusal(message: str, text: str) -> int | None:
    """The part size a TEXT_TOO_LONG message allows for this text, if it names one.

    The server counts the text after `pronunciations`, which can be longer than
    the text sent, so its limit is scaled to the text as written.
    """
    limit = _MAX_CHARS_IN_MESSAGE.search(message)
    if not limit:
        return None
    counted = _TEXT_LENGTH_IN_MESSAGE.search(message)
    counted_chars = max(int(counted.group(1)) if counted else 0, len(text), 1)
    return int(limit.group(1)) * len(text) // counted_chars or None


def offsets(parts: Iterable[Part]) -> list[float | None]:
    """Each part's start in seconds; None after a part whose length is not known."""
    out: list[float | None] = []
    at: float | None = 0.0
    for part in parts:
        out.append(None if at is None or not part.voiced else round(at, 2))
        at = None if at is None or part.seconds is None else at + part.seconds
    return out


def merged_usage(links: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One `usage` for all parts; None when a part has no cost, so no total is short."""
    usages = [link.get("usage") for link in links]
    if not usages or not all(
        isinstance(usage, dict) and isinstance(usage.get("costUsd"), int | float)
        for usage in usages
    ):
        return None
    merged: dict[str, Any] = {"costUsd": round(sum(usage["costUsd"] for usage in usages), 6)}
    units = {usage.get("billedUnit") for usage in usages}
    quantities = [usage.get("billedQuantity") for usage in usages]
    if len(units) == 1 and all(isinstance(quantity, int | float) for quantity in quantities):
        merged["billedQuantity"] = sum(quantities)
        merged["billedUnit"] = units.pop()
        if all(usage.get("rate") == usages[0].get("rate") for usage in usages):
            merged["rate"] = usages[0].get("rate")
    # The parts run side by side, so the lowest balance is the last one.
    balances = [
        usage["balanceAfterUsd"]
        for usage in usages
        if isinstance(usage.get("balanceAfterUsd"), int | float)
    ]
    if balances:
        merged["balanceAfterUsd"] = min(balances)
    return merged


def merged_warnings(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each different warning once, with the unspoken text of every part."""
    applied = any(link.get("pronunciationsApplied") is True for link in links)
    merged: dict[Any, dict[str, Any]] = {}
    for link in links:
        warnings = link.get("warnings")
        for warning in warnings if isinstance(warnings, list) else []:
            if not isinstance(warning, dict):
                continue
            # A listed word needs to be in one part only.
            if applied and warning.get("kind") == "pronunciations_unused":
                continue
            key = (warning.get("kind"), str(warning.get("message")), str(warning.get("param")))
            known = merged.setdefault(key, {**warning, "removed": []})
            removed = warning.get("removed")
            known["removed"] += removed if isinstance(removed, list) else []
    return list(merged.values())


def merged_link(parts: list[Part]) -> dict[str, Any]:
    """What the parts' answers say together, in the shape of one answer."""
    links = [part.link for part in parts if part.link]
    routes = {(link.get("provider"), link.get("model")) for link in links}
    vendors = {vendor for vendor, _ in routes}
    merged: dict[str, Any] = {
        "provider": links[0].get("provider") if len(vendors) == 1 else None,
        "model": links[0].get("model") if len(routes) == 1 else None,
        "usage": merged_usage(links),
        "warnings": merged_warnings(links),
    }
    applied = [link.get("pronunciationsApplied") for link in links]
    if all(isinstance(value, bool) for value in applied):
        merged["pronunciationsApplied"] = any(applied)
    if any(link.get("savedPronunciationsApplied") is True for link in links):
        merged["savedPronunciationsApplied"] = True
    return merged


def excerpt(text: str, chars: int = 50) -> str:
    """The first and last words of a part, to find it in the script."""
    flat = " ".join(text.split())
    if len(flat) <= 2 * chars + 5:
        return f'"{flat}"'
    return f'from "{flat[:chars].rstrip()}..." to "...{flat[-chars:].lstrip()}"'


def offset_words(words: list[Any], offset_seconds: float) -> list[dict[str, Any]]:
    """Transcript words ({text, start_ms, end_ms}) as seconds from the clip start."""
    out: list[dict[str, Any]] = []
    for word in words:
        if not isinstance(word, dict):
            continue
        text = word.get("text")
        start = word.get("start_ms")
        end = word.get("end_ms")
        if not isinstance(text, str) or not text.strip():
            continue
        if not isinstance(start, int | float) or not isinstance(end, int | float):
            continue
        out.append(
            {
                "text": text.strip(),
                "start": round(offset_seconds + start / 1000, 2),
                "end": round(offset_seconds + end / 1000, 2),
            }
        )
    return out


_WORD_ENDS_SENTENCE = re.compile(r"[.!?…。！？؟।۔][\"'”’)\]]*$")
# Chinese, Japanese and Thai are written without spaces between words.
_UNSPACED = "\u0e00-\u0e7f\u3000-\u30ff\u3400-\u9fff\uff00-\uffef"
_UNSPACED_GAP = re.compile(f"(?<=[{_UNSPACED}]) (?=[{_UNSPACED}])")


def sentences_from_words(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group timed words into sentences at the transcript's terminal punctuation.

    The timings come from listening to the produced audio, so they hold however
    the provider paced it. The sentence text is what was heard; a spoken number
    reads as words ("fifteen thousand"), which still lines up with the script.
    """
    sentences: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    for word in words:
        current.append(word)
        if _WORD_ENDS_SENTENCE.search(word["text"]):
            sentences.append(_sentence(current))
            current = []
    if current:
        sentences.append(_sentence(current))
    return sentences


def _sentence(words: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "text": _UNSPACED_GAP.sub("", " ".join(word["text"] for word in words)),
        "start": words[0]["start"],
        "end": words[-1]["end"],
    }


# A longer gap than this is a pause, so the word gets its own end time.
_PAUSE_S = 0.05


def compact_words(words: list[dict[str, Any]], max_chars: int) -> tuple[str, int]:
    """The words as "The 0 harbor 0.21 slept. 0.6-1.1", and how many of them fit."""
    pieces: list[str] = []
    size = 0
    for index, word in enumerate(words):
        following = words[index + 1]["start"] if index + 1 < len(words) else None
        piece = f"{word['text']} {_seconds(word['start'])}"
        if following is None or abs(following - word["end"]) > _PAUSE_S:
            piece += f"-{_seconds(word['end'])}"
        size += len(piece) + 1
        if size > max_chars:
            break
        pieces.append(piece)
    return " ".join(pieces), len(pieces)


def _seconds(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def format_timing(seconds: float) -> str:
    minutes, rest = divmod(max(0.0, seconds), 60)
    return f"{int(minutes)}:{rest:05.2f}"
