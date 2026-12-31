"""Long narration, timings and voice previews on audio.synthesize."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError

import spekoai_mcp.action_tools as action_tools
import spekoai_mcp.http_client as http_client
from spekoai_mcp import narration, top_up_refusal_memory
from spekoai_mcp.http_client import SpekoApiError, SpekoRawResponse

SENTENCE = "The harbor was quiet that morning, and the first ferry moved slowly. "
JOINED_ID = "11111111-1111-1111-1111-111111111111"


def _script(chars: int) -> str:
    return (SENTENCE * (chars // len(SENTENCE) + 1))[:chars].rsplit(" ", 1)[0] + "."


def _texts(parts: list[narration.Part]) -> list[str]:
    return [part.text for part in parts]


# --- splitting --------------------------------------------------------------


def test_short_text_is_one_part() -> None:
    assert _texts(narration.split_script("Hello there.")) == ["Hello there."]


def test_a_script_splits_at_sentence_ends_into_verbatim_slices() -> None:
    text = _script(16_000)
    parts = narration.split_script(text)
    assert all(len(part.text) <= narration.PART_MAX_CHARS for part in parts)
    assert all(part.text.endswith(".") for part in parts)
    assert all(text[part.start : part.end] == part.text for part in parts)
    assert " ".join(_texts(parts)).split() == text.split()


def test_a_sentence_longer_than_the_limit_is_cut_at_clauses_then_spaces() -> None:
    sentence = ", ".join(["word " * 30] * 10).strip() + "."
    parts = narration.split_script(sentence, 200)
    assert all(len(part.text) <= 200 for part in parts)
    assert " ".join(_texts(parts)).split() == sentence.split()


def test_chinese_splits_at_its_own_full_stops() -> None:
    text = "那天早晨港口很安静。" * 30
    parts = narration.split_script(text, 100)
    assert all(part.text.endswith("。") for part in parts)
    assert "".join(_texts(parts)) == text


def test_a_stage_direction_is_never_cut_and_never_sent_alone() -> None:
    text = "Hello there. [Pause here. Look at the camera. Then smile.] Good bye. [Fade out.]"
    parts = narration.split_script(text, 56)
    assert _texts(parts) == [
        "Hello there.",
        "[Pause here. Look at the camera. Then smile.] Good bye.",
    ]


def test_the_part_size_follows_the_text_as_the_server_counts_it() -> None:
    message = "Text is 8000 characters, and ... parts of at most 2000 characters and send"
    assert narration.part_size_from_refusal(message, "x" * 8000) == 2000
    # `pronunciations` doubled the length of this text.
    assert narration.part_size_from_refusal(message, "x" * 4000) == 1000
    assert narration.part_size_from_refusal("nope", "x") is None


def test_sentences_group_timed_words_at_terminal_punctuation() -> None:
    words = narration.offset_words(
        [
            {"text": "Hello", "start_ms": 0, "end_ms": 400},
            {"text": "world.", "start_ms": 450, "end_ms": 900},
            {"text": "港口", "start_ms": 1200, "end_ms": 1500},
            {"text": "安静。", "start_ms": 1550, "end_ms": 2000},
        ],
        10.0,
    )
    assert narration.sentences_from_words(words) == [
        {"text": "Hello world.", "start": 10.0, "end": 10.9},
        {"text": "港口安静。", "start": 11.2, "end": 12.0},
    ]


def test_warnings_merge_without_a_false_unused_pronunciation() -> None:
    unused = {"kind": "pronunciations_unused", "message": "unused"}
    links = [
        {
            "pronunciationsApplied": True,
            "warnings": [{"kind": "b", "message": "m", "removed": ["x"]}],
        },
        {
            "pronunciationsApplied": False,
            "warnings": [unused, {"kind": "b", "message": "m", "removed": ["y"]}],
        },
    ]
    assert narration.merged_warnings(links) == [
        {"kind": "b", "message": "m", "removed": ["x", "y"]}
    ]
    assert narration.merged_warnings(links[1:])[0]["message"] == "unused"


# --- the server the tool talks to -------------------------------------------


def _too_long(body: dict[str, Any], limit: int) -> SpekoApiError:
    return SpekoApiError(
        422,
        f"Text is {len(body['text'])} characters, and no provider for this request can "
        f"synthesize it in one request. Split the text into parts of at most {limit} "
        "characters and send each part as its own request.",
        code="TEXT_TOO_LONG",
    )


class _Platform:
    """Refuses text over `limit`; `answer(n, body)` can fail or change the nth voiced part."""

    def __init__(
        self,
        limit: int | None = 3_000,
        answer: Callable[[int, dict[str, Any]], Any] | None = None,
        join: Callable[[list[str]], dict[str, Any]] | None = None,
        link: dict[str, Any] | None = None,
    ) -> None:
        self.limit, self.answer, self.join, self.link = limit, answer, join, link or {}
        self.sent: list[dict[str, Any]] = []
        self.voiced: dict[str, str] = {}
        self.joins: list[list[str]] = []

    async def raw(self, method: str, path: str, *, body: Any = None, timeout: float = 60.0) -> Any:
        assert (method, path, body["delivery"]) == ("POST", "/v1/synthesize", "link")
        if self.limit is not None and len(body["text"]) > self.limit:
            raise _too_long(body, self.limit)
        self.sent.append(body)
        number = len(self.sent)
        await asyncio.sleep(0)
        changed = self.answer(number, body) if self.answer else None
        if isinstance(changed, Exception):
            raise changed
        if isinstance(changed, SpekoRawResponse):
            return changed
        synthesis_id = f"00000000-0000-0000-0000-{number:012d}"
        self.voiced[synthesis_id] = body["text"]
        link = {
            "id": synthesis_id,
            "url": f"https://storage.example/{number}.wav",
            "expiresAt": "2026-12-15T12:15:00Z",
            "contentType": "audio/wav",
            "sizeBytes": 10**8,
            "sampleRate": 24000,
            "durationSeconds": 10.0,
            "provider": "cartesia",
            "model": "sonic-3",
            "usage": {
                "costUsd": 0.01,
                "billedQuantity": len(body["text"]),
                "billedUnit": "characters",
                "rate": {"usd": 0.03, "per": "1000 characters"},
                "balanceAfterUsd": round(5 - number / 100, 2),
            },
            **self.link,
            **(changed or {}),
        }
        return SpekoRawResponse(content=json.dumps(link).encode(), content_type="application/json")

    async def api(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        assert (method, path) == ("POST", "/v1/synthesize/join")
        ids = body["ids"]
        self.joins.append(ids)
        if self.join:
            return self.join(ids)
        return {
            "id": JOINED_ID,
            "url": "https://storage.example/joined.wav",
            "expiresAt": "2026-12-15T12:15:00Z",
            "contentType": "audio/wav",
            "sizeBytes": 10**8,
            "sampleRate": 24000,
            "durationSeconds": 10.0 * len(ids),
        }


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Platform], _Platform]:
    def apply(platform: _Platform) -> _Platform:
        monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
        monkeypatch.setattr(http_client, "call_speko_api_raw", platform.raw)
        monkeypatch.setattr(http_client, "call_speko_api", platform.api)
        monkeypatch.setattr(action_tools, "_NARRATION_RETRY_DELAY_S", 0)
        return platform

    return apply


def _body(chars: int, **fields: Any) -> dict[str, Any]:
    return {"text": _script(chars), "intent": {"language": "en"}, **fields}


def _data(out: Any) -> dict[str, Any]:
    return out.structured_content


def _text(out: Any) -> str:
    return "\n".join(block.text for block in out.content if block.type == "text")


# --- one call first ---------------------------------------------------------


async def test_long_text_that_a_model_takes_is_one_unchanged_call(install: Any) -> None:
    platform = install(_Platform(limit=None))
    body = _body(20_000, constraints={"allowedProviders": {"tts": ["cartesia"]}})
    out = await action_tools.synthesize_speech(body, "ref-1")
    added = {"delivery": "link", "useSavedPronunciations": True, "searchRef": "ref-1"}
    assert platform.sent == [{**body, **added}]
    assert platform.joins == []
    assert "parts" not in _data(out)


async def test_other_refusals_are_raised_without_a_split(install: Any) -> None:
    platform = install(
        _Platform(limit=None, answer=lambda n, b: SpekoApiError(422, "no", code="VOICE_NOT_FOUND"))
    )
    with pytest.raises(ToolError, match="no"):
        await action_tools.synthesize_speech(_body(9_000))
    assert len(platform.sent) == 1


async def test_a_refused_script_comes_back_as_one_joined_file(install: Any) -> None:
    platform = install(_Platform())
    body = _body(16_000, voice="v1")
    out = await action_tools.synthesize_speech(body, "ref-1")

    first, *rest = platform.sent
    assert first["searchRef"] == "ref-1"
    assert "constraints" not in first
    for part in rest:
        assert "searchRef" not in part
        assert part["voice"] == "v1"
        assert part["sampleRate"] == 24000
        assert part["constraints"] == {"allowedProviders": {"tts": ["cartesia:sonic-3"]}}
    assert " ".join(platform.voiced[i] for i in platform.joins[0]).split() == body["text"].split()

    data, count = _data(out), len(platform.sent)
    assert data["url"] == "https://storage.example/joined.wav"
    assert data["synthesis_id"] == JOINED_ID
    assert [part["offset_seconds"] for part in data["parts"]] == [10.0 * i for i in range(count)]
    # One receipt for all parts, as one call gives.
    assert data["cost_usd"] == pytest.approx(0.01 * count)
    assert data["billed_quantity"] == sum(len(sent["text"]) for sent in platform.sent)
    assert data["balance_after_usd"] == pytest.approx(5 - count / 100)
    assert f"Voiced in {count} parts and joined into one file." in _text(out)
    assert "synthesize shorter text" not in _text(out)


async def test_the_pin_replaces_the_callers_wider_route_and_model(install: Any) -> None:
    platform = install(_Platform())
    await action_tools.synthesize_speech(
        _body(
            7_000,
            model="sonic-3.5",
            constraints={"allowedProviders": {"tts": ["elevenlabs", "cartesia"], "stt": ["x"]}},
        )
    )
    assert platform.sent[0]["model"] == "sonic-3.5"
    for part in platform.sent[1:]:
        assert "model" not in part
        assert part["constraints"] == {
            "allowedProviders": {"tts": ["cartesia:sonic-3"], "stt": ["x"]}
        }


async def test_constraints_sent_as_a_json_string_still_hold(install: Any) -> None:
    platform = install(_Platform())
    await action_tools.synthesize_speech(
        _body(3_500, constraints='{"dataResidency": "eu", "allowedProviders": {"stt": ["x"]}}')
    )
    assert platform.sent[1]["constraints"] == {
        "dataResidency": "eu",
        "allowedProviders": {"stt": ["x"], "tts": ["cartesia:sonic-3"]},
    }


async def test_a_part_that_is_still_too_long_is_split_again(install: Any) -> None:
    platform = install(_Platform())

    def shrink(number: int, body: dict[str, Any]) -> Any:
        # The pinned model takes less than the first refusal said.
        return _too_long(body, 1_000) if len(body["text"]) > 1_000 else None

    platform.answer = shrink
    body = _body(7_000)
    out = await action_tools.synthesize_speech(body)
    joined = " ".join(platform.voiced[i] for i in platform.joins[0])
    assert joined.split() == body["text"].split()
    assert _data(out)["url"] == "https://storage.example/joined.wav"


async def test_warnings_and_pronunciations_come_through(install: Any) -> None:
    unused = {"kind": "pronunciations_unused", "message": "changed nothing"}
    removed = {"kind": "bracketed_text_removed", "message": "Not read.", "removed": ["aside"]}

    def answer(number: int, body: dict[str, Any]) -> dict[str, Any]:
        if number == 1:
            return {"pronunciationsApplied": False, "warnings": [unused]}
        return {"pronunciationsApplied": True, "warnings": [removed]}

    install(_Platform(answer=answer))
    words = [{"word": "ferry", "sayAs": "fairy"}]
    out = await action_tools.synthesize_speech(_body(5_000, pronunciations=words))
    assert _data(out)["pronunciations_applied"] is True
    assert _data(out)["warnings"] == ["Not read. Not spoken: [aside], [aside]."]
    assert "did not confirm" not in _text(out)

    install(_Platform())
    out = await action_tools.synthesize_speech(_body(5_000, pronunciations=words))
    assert "did not confirm that it used `pronunciations`" in _text(out)


async def test_a_raw_link_is_never_shown_when_the_short_link_is_missing(install: Any) -> None:
    raw = {"shortLinkUnavailable": True}
    platform = install(_Platform(link=raw))
    joined = await platform.api("POST", "/v1/synthesize/join", {"ids": ["a", "b"]})
    platform.join = lambda ids: {**joined, **raw}
    out = await action_tools.synthesize_speech(_body(5_000))
    assert _data(out)["short_link_unavailable"] is True
    assert "storage.example" not in _text(out) + json.dumps(_data(out))

    platform.join = lambda ids: (_ for _ in ()).throw(SpekoApiError(500, "down"))
    out = await action_tools.synthesize_speech(_body(5_000))
    assert "storage.example" not in _text(out) + json.dumps(_data(out))
    assert "audio.synthesis.get with synthesis_id" in _text(out)


@pytest.mark.parametrize(
    "refusal",
    [
        SpekoApiError(413, "One joined file holds at most 46 minutes.", code="JOIN_TOO_LARGE"),
        SpekoApiError(429, "Joined 60 times in the last hour.", code="JOIN_RATE_LIMITED"),
    ],
)
async def test_parts_go_out_in_order_when_the_join_fails(
    install: Any, refusal: SpekoApiError
) -> None:
    def refuse(ids: list[str]) -> dict[str, Any]:
        raise refusal

    install(_Platform(join=refuse))
    out = await action_tools.synthesize_speech(_body(7_000))
    data = _data(out)
    assert data["complete"] is True
    # No top-level link: it would pass the first part off as the narration.
    assert "url" not in data
    assert [p["offset_seconds"] for p in data["parts"]] == [0.0, 10.0, 20.0, 30.0]
    assert refusal.message.rstrip(".") in _text(out)
    assert "Part 1 (starts 0:00.00, 10.0 s): https://storage.example/1.wav" in _text(out)
    assert "nothing has to be synthesized again" in _text(out)


# --- failures ---------------------------------------------------------------


async def test_a_failed_first_part_raises_as_one_call_does(install: Any) -> None:
    install(_Platform(answer=lambda n, b: SpekoApiError(402, "x", code="INSUFFICIENT_CREDITS")))
    with pytest.raises(ToolError, match="INSUFFICIENT_CREDITS"):
        await action_tools.synthesize_speech(_body(7_000))


async def test_credit_that_runs_out_keeps_the_finished_parts(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(action_tools, "_NARRATION_CONCURRENCY", 1)
    remembered: list[Any] = []
    monkeypatch.setattr(
        top_up_refusal_memory, "remember", lambda body, error: remembered.append(error.__cause__)
    )
    refusal = SpekoApiError(402, "x", code="INSUFFICIENT_CREDITS")
    platform = install(_Platform(answer=lambda n, b: refusal if n == 3 else None))
    body = _body(12_000)
    out = await action_tools.synthesize_speech(body)

    data, text = _data(out), _text(out)
    # Nothing is sent after the refusal, and nothing is joined across the gap.
    assert len(platform.sent) == 3
    assert platform.joins == []
    assert remembered == [refusal]
    assert data["complete"] is False
    assert "url" not in data
    assert [part["part"] for part in data["parts"]] == [1, 2]
    assert data["cost_usd"] == pytest.approx(0.02)
    assert data["missing_parts"][0]["part"] == 3
    assert not any(part["may_be_billed"] for part in data["missing_parts"])
    covered = data["parts"] + data["missing_parts"]
    pieces = [body["text"][part["start_char"] : part["end_char"]] for part in covered]
    assert " ".join(pieces).split() == body["text"].split()
    assert "INSUFFICIENT_CREDITS" in text
    assert "Do not send the full text again" in text
    assert '"tts": ["cartesia:sonic-3"]' in text
    assert '"sampleRate": 24000' in text


@pytest.mark.parametrize(
    ("failure", "sends", "may_be_billed"),
    [
        # Failed after its first audio: the server bills that.
        (SpekoApiError(504, "stalled", code="PROVIDER_TIMEOUT"), 1, True),
        (SpekoApiError(502, "Bad Gateway"), 1, True),
        (SpekoApiError(0, "no answer", code="READ_TIMEOUT"), 1, True),
        (SpekoApiError(429, "busy", code="PROVIDER_RATE_LIMITED"), 1, True),
        (ValueError("broken"), 1, True),
        # Never reached a voice, so one more try cannot bill twice.
        (SpekoApiError(503, "all failed", code="ALL_PROVIDERS_FAILED"), 2, False),
        (SpekoApiError(400, "bad text", code="VALIDATION_ERROR"), 1, False),
    ],
)
async def test_only_a_part_that_was_surely_not_billed_is_sent_again(
    install: Any, failure: Exception, sends: int, may_be_billed: bool
) -> None:
    body = _body(5_900)
    refused: list[str] = []

    def answer(number: int, sent: dict[str, Any]) -> Any:
        # The first of the two parts that follow the short one.
        if number == 2 or sent["text"] in refused:
            refused.append(sent["text"])
            return failure
        return None

    platform = install(_Platform(answer=answer))
    out = await action_tools.synthesize_speech(body)

    assert len(platform.sent[0]["text"]) <= narration.FIRST_PART_MAX_CHARS
    assert [sent["text"] for sent in platform.sent].count(refused[0]) == sends
    [missing] = _data(out)["missing_parts"]
    assert (missing["part"], missing["may_be_billed"]) == (2, may_be_billed)
    assert ("Ask the user before sending it again" in _text(out)) is may_be_billed
    # The part after the gap is kept, and its place is not guessed.
    assert [part["part"] for part in _data(out)["parts"]] == [1, 3]
    assert "offset_seconds" not in _data(out)["parts"][1]


async def test_a_busy_provider_gets_fewer_parts_at_a_time(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_flight = peak = refusals = 0
    platform = install(_Platform())
    voice = platform.raw

    async def two_at_a_time(*args: Any, **kwargs: Any) -> Any:
        nonlocal in_flight, peak, refusals
        if in_flight == 2:
            refusals += 1
            raise SpekoApiError(429, "busy", code="ALL_PROVIDERS_FAILED")
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await asyncio.sleep(0.01)
            return await voice(*args, **kwargs)
        finally:
            in_flight -= 1

    monkeypatch.setattr(http_client, "call_speko_api_raw", two_at_a_time)
    body = _body(30_000)
    out = await action_tools.synthesize_speech(body)
    # One round of refusals, then two at a time; every part is voiced once.
    assert (peak, refusals) == (2, 4)
    assert _data(out)["url"] == "https://storage.example/joined.wav"
    assert " ".join(platform.voiced[i] for i in platform.joins[0]).split() == body["text"].split()


async def test_a_provider_that_stays_busy_ends_with_the_time(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        if seconds:
            pauses.append(seconds)
            now[0] += seconds

    busy = SpekoApiError(429, "busy", code="ALL_PROVIDERS_FAILED", retry_after_seconds=40)
    install(_Platform(answer=lambda n, b: busy if n > 1 else None))
    monkeypatch.setattr(action_tools, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    out = await action_tools.synthesize_speech(_body(3_500))

    # It waits as long as the server asks, and never past the end of the call.
    assert pauses == [40.0] * 6
    [missing] = _data(out)["missing_parts"]
    assert "busy" in missing["reason"]
    assert missing["may_be_billed"] is False
    assert len(_data(out)["parts"]) == 1


def test_the_retry_after_header_reaches_the_error() -> None:
    response = httpx.Response(429, json={"error": "busy"}, headers={"Retry-After": "7"})
    with pytest.raises(SpekoApiError) as caught:
        http_client._raise_api_error(response)
    assert caught.value.retry_after_seconds == 7


async def test_more_parts_than_one_file_takes_are_returned_apart(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(action_tools, "_JOIN_MAX_PARTS", 3)
    platform = install(_Platform())
    out = await action_tools.synthesize_speech(_body(12_000))
    assert platform.joins == []
    assert _data(out)["complete"] is True
    assert "One joined file takes at most 3 parts" in _text(out)


async def test_a_request_that_never_connected_is_not_billed() -> None:
    unsent = SpekoApiError(0, "Unable to reach Speko")
    unsent.__cause__ = httpx.ConnectError("refused")
    lost = SpekoApiError(0, "Unable to reach Speko")
    lost.__cause__ = httpx.ReadError("reset")
    assert action_tools._is_unbilled(unsent)
    assert not action_tools._is_unbilled(lost)


async def test_no_part_starts_that_cannot_finish_in_the_call(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(action_tools, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(action_tools, "_NARRATION_CONCURRENCY", 1)

    def slow(number: int, body: dict[str, Any]) -> None:
        now[0] += len(body["text"]) / 15

    platform = install(_Platform(answer=slow))
    out = await action_tools.synthesize_speech(_body(12_000))

    assert now[0] - 1_000 <= action_tools._LINKED_SYNTHESIS_TIMEOUT_S
    assert len(_data(out)["parts"]) == len(platform.sent) >= 2
    assert all("not enough time" in part["reason"] for part in _data(out)["missing_parts"])
    assert not any(part["may_be_billed"] for part in _data(out)["missing_parts"])


async def test_audio_the_server_could_not_store_is_still_handed_over(install: Any) -> None:
    pcm = SpekoRawResponse(content=b"\x00\x01" * 24_000, content_type="audio/pcm;rate=24000")
    platform = install(_Platform(answer=lambda n, b: pcm if n == 2 else None))
    out = await action_tools.synthesize_speech(_body(3_500))
    part = _data(out)["parts"][1]
    assert part["content_type"] == "audio/mpeg"
    assert part["duration_seconds"] == 1.0
    assert base64.b64decode(part["audio_base64"])
    assert platform.joins == []
    assert "its only copy is the audio in this result" in _text(out)

    platform = install(_Platform(answer=lambda n, b: pcm))
    out = await action_tools.synthesize_speech(_body(9_000))
    # No storage at all: stop after the first part instead of billing the rest.
    assert len(platform.sent) == 1
    assert _data(out)["complete"] is False


# --- timings ----------------------------------------------------------------


@pytest.fixture
def transcriber(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Answers each fetched clip with `state[url]`, or with two words."""
    state: dict[str, Any] = {"calls": []}

    async def fetch(url: str) -> tuple[bytes, str]:
        return url.encode(), "audio/wav"

    async def transcribe(audio: bytes, **options: Any) -> Any:
        state["calls"].append((audio.decode(errors="replace"), options["language"]))
        answer = state.get(audio.decode(errors="replace"))
        if isinstance(answer, Exception):
            raise answer
        words = [
            {"text": "Part", "start_ms": 0, "end_ms": 300},
            {"text": "done.", "start_ms": 350, "end_ms": 900},
        ]
        payload = {"words": words, "cost_usd": 0.002, "balance_after_usd": 4.0, **(answer or {})}
        return action_tools.result(payload, text="ok")

    monkeypatch.setattr(action_tools, "_fetch_audio", fetch)
    monkeypatch.setattr(action_tools, "_transcribe_bytes", transcribe)
    return state


async def test_timestamps_on_text_that_fits_is_one_clip_and_one_timing_pass(
    install: Any, transcriber: dict[str, Any]
) -> None:
    platform = install(_Platform())
    out = await action_tools.synthesize_speech(
        {"text": "Part done.", "intent": '{"language": "es-MX"}'}, timestamps=True
    )
    assert len(platform.sent) == 1
    assert platform.joins == []
    assert transcriber["calls"] == [("https://storage.example/1.wav", "es-MX")]
    data = _data(out)
    assert data["url"] == "https://storage.example/1.wav"
    assert data["sentences"] == [{"text": "Part done.", "start": 0.0, "end": 0.9}]
    assert (data["cost_usd"], data["timing_cost_usd"]) == (0.012, 0.002)
    assert data["balance_after_usd"] == 4.0


def test_compact_words_give_an_end_only_before_a_pause() -> None:
    words = [
        {"text": "The", "start": 0.0, "end": 0.2},
        {"text": "harbor", "start": 0.21, "end": 0.6},
        {"text": "slept.", "start": 1.0, "end": 1234.56},
    ]
    everything = "The 0 harbor 0.21-0.6 slept. 1-1234.56"
    assert narration.compact_words(words, 1_000) == (everything, 3)
    assert narration.compact_words(words, 25) == ("The 0 harbor 0.21-0.6", 2)
    assert narration.compact_words(words, 0) == ("", 0)


async def test_word_times_are_in_the_text_up_to_a_limit(
    install: Any, transcriber: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    install(_Platform())
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert "Part 0 done. 0.35-0.9 Part 10 done. 10.35-10.9" in _text(out)
    assert "leaves out" not in _text(out)

    monkeypatch.setattr(action_tools, "_WORD_TIMES_MAX_CHARS", 25)
    install(_Platform())
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert "Part 0 done. 0.35-0.9" in _text(out)
    assert "the last 2 of 4 words, from 0:10.00 on" in _text(out)
    assert "a new transcription is billed again" in _text(out)
    # Sentences stay whole, and hosts that read the payload lose nothing.
    assert "[0:10.00-0:10.90] Part done." in _text(out)
    assert len(_data(out)["words"]) == 4


async def test_long_timed_text_stays_under_the_text_ceiling(
    install: Any, transcriber: dict[str, Any]
) -> None:
    install(_Platform())
    transcriber["https://storage.example/1.wav"] = {
        "words": [
            {"text": "harbor", "start_ms": i * 300, "end_ms": i * 300 + 290} for i in range(12_000)
        ]
    }
    out = await action_tools.synthesize_speech(_body(100), timestamps=True)
    assert len(_text(out)) <= action_tools.TEXT_CHAR_CEILING + 1_000
    assert "This text leaves out the times" in _text(out)


async def test_timestamps_offset_each_part(install: Any, transcriber: dict[str, Any]) -> None:
    install(_Platform())
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert [s["start"] for s in _data(out)["sentences"]] == [0.0, 10.0]
    assert "[0:10.00-0:10.90] Part done." in _text(out)


async def test_timed_text_too_long_for_one_timing_pass_goes_in_parts(
    install: Any, transcriber: dict[str, Any]
) -> None:
    platform = install(_Platform(limit=None))
    await action_tools.synthesize_speech(_body(8_000), timestamps=True)
    assert max(len(sent["text"]) for sent in platform.sent) <= narration.PART_MAX_CHARS
    assert len(transcriber["calls"]) == len(platform.sent)


async def test_offsets_come_from_the_joined_file(install: Any, transcriber: dict[str, Any]) -> None:
    platform = install(_Platform())
    joined = await platform.api("POST", "/v1/synthesize/join", {"ids": ["a", "b"]})
    platform.join = lambda ids: {
        **joined,
        "parts": [
            {"id": id, "offsetSeconds": 9.87 * i, "durationSeconds": 9.87}
            for i, id in enumerate(ids)
        ],
    }
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert [part["offset_seconds"] for part in _data(out)["parts"]] == [0.0, 9.87]
    assert [sentence["start"] for sentence in _data(out)["sentences"]] == [0.0, 9.87]


async def test_timed_chinese_goes_in_smaller_parts(
    install: Any, transcriber: dict[str, Any]
) -> None:
    platform = install(_Platform(limit=None))
    text = "那天早晨港口很安静。" * 250
    body = {"text": text, "intent": {"language": "zh"}}
    await action_tools.synthesize_speech(body, timestamps=True)
    # 3 characters a second at 24 kHz: 25 MB is about 1,638 characters.
    assert len(platform.sent) > 1
    assert max(len(sent["text"]) for sent in platform.sent) <= 1_638

    # The same length in English fits one timing pass.
    platform = install(_Platform(limit=None))
    await action_tools.synthesize_speech(_body(2_500), timestamps=True)
    assert len(platform.sent) == 1


@pytest.mark.parametrize(("intent", "language"), [("es", "es"), ("es-MX", "es-MX"), (None, None)])
async def test_the_timing_pass_never_guesses_the_language(
    install: Any, transcriber: dict[str, Any], intent: Any, language: str | None
) -> None:
    install(_Platform())
    body = {"text": "Part done.", **({"intent": intent} if intent else {})}
    out = await action_tools.synthesize_speech(body, timestamps=True)
    assert [asked for _, asked in transcriber["calls"]] == ([language] if language else [])
    assert ("names no language" in _text(out)) is (language is None)


async def test_a_failed_timing_never_loses_or_repeats_the_audio(
    install: Any, transcriber: dict[str, Any]
) -> None:
    platform = install(_Platform())
    transcriber["https://storage.example/2.wav"] = ToolError(
        "Speko API returned 503: Service Unavailable; trace_id=x"
    )
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert len(platform.sent) == 2
    assert len(transcriber["calls"]) == 2
    assert _data(out)["url"] == "https://storage.example/joined.wav"
    assert _data(out)["timings_missing_parts"] == [2]
    assert "do not synthesize it again" in _text(out)

    transcriber["https://storage.example/2.wav"] = {"warnings": [{"kind": "transcript_truncated"}]}
    install(_Platform())
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert _data(out)["timings_missing_parts"] == [2]
    assert len(_data(out)["sentences"]) == 2


async def test_an_incomplete_narration_is_not_transcribed(
    install: Any, transcriber: dict[str, Any]
) -> None:
    install(_Platform(answer=lambda n, b: SpekoApiError(400, "bad") if n == 2 else None))
    out = await action_tools.synthesize_speech(_body(3_500), timestamps=True)
    assert transcriber["calls"] == []
    assert "words" not in _data(out)
    assert "No word times were made" in _text(out)


# --- voice previews ---------------------------------------------------------


async def test_preview_voices_speaks_only_the_first_sentence_in_each_voice(install: Any) -> None:
    platform = install(
        _Platform(
            answer=lambda n, b: (
                SpekoApiError(422, "unknown voice", code="VOICE_NOT_FOUND")
                if b["voice"] == "c"
                else {"warnings": [{"kind": "param_dropped", "message": "speed was dropped"}]}
            )
        )
    )
    out = await action_tools.synthesize_speech(
        {"text": "First line here. Second line is long.", "intent": {"language": "en"}},
        preview_voices=["a", "b", "a", "c", "d", "e"],
    )
    assert sorted(sent["voice"] for sent in platform.sent) == ["a", "b", "c", "d"]
    assert all(sent["text"] == "First line here." for sent in platform.sent)
    data, text = _data(out), _text(out)
    assert [preview["voice"] for preview in data["previews"]] == ["a", "b", "c", "d"]
    assert "unknown voice" in data["previews"][2]["error"]
    assert data["cost_usd"] == pytest.approx(0.03)
    assert data["warnings"] == ["speed was dropped"]
    assert data["not_previewed"] == ["e"]
    assert data["previews"][0]["url"] in text


async def test_preview_voices_raises_when_every_voice_fails(install: Any) -> None:
    install(_Platform(answer=lambda n, b: SpekoApiError(402, "x", code="INSUFFICIENT_CREDITS")))
    with pytest.raises(ToolError, match="INSUFFICIENT_CREDITS"):
        await action_tools.synthesize_speech(_body(100), preview_voices=["a", "b"])


async def test_preview_voices_needs_a_voice() -> None:
    with pytest.raises(ToolError, match="at least one voice"):
        await action_tools.synthesize_speech(_body(100), preview_voices=[" "])


@pytest.mark.parametrize("complete", [True, False])
async def test_every_part_uses_the_saved_pronunciations(install: Any, complete: bool) -> None:
    def answer(number: int, body: dict[str, Any]) -> Any:
        if number == 3 and not complete:
            return SpekoApiError(500, "The provider stopped.", code="PROVIDER_ERROR")
        # Only one part has a saved word.
        return {"savedPronunciationsApplied": number == 2}

    platform = install(_Platform(answer=answer))
    out = await action_tools.synthesize_speech(_body(9_000))
    assert len(platform.sent) > 2
    assert all(body["useSavedPronunciations"] is True for body in platform.sent)
    assert out.structured_content["saved_pronunciations_applied"] is True
    assert out.structured_content.get("complete", True) is complete
