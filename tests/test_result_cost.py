"""audio.synthesize and audio.transcribe say what the request cost.

Claude priced a 17.5-minute narration at "$1-2": the only per-minute price in
its context was the phone call rate, and no result carried a cost. The server
now sends `usage` on a linked synthesis and on the transcribe `done` frame;
these tools pass it on, and only it. Nothing is estimated here.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import spekoai_mcp.action_tools as action_tools
import spekoai_mcp.http_client as http_client
from spekoai_mcp.http_client import SpekoRawResponse
from spekoai_mcp.payment import NO_PRICING_PROFILES
from spekoai_mcp.profiles import CHATGPT_PROFILE, DEFAULT_PROFILE_ENV_VAR
from spekoai_mcp.server import create_server

SIGNED_URL = "https://storage.googleapis.com/speko-media/synth/abc.wav?X-Goog-Signature=sig"
COST_KEYS = {"cost_usd", "billed_quantity", "billed_unit", "rate", "balance_after_usd"}
USAGE = {
    "costUsd": 0.4725,
    "billedQuantity": 15750,
    "billedUnit": "characters",
    "rate": {"usd": 0.03, "per": "1,000 characters"},
    "balanceAfterUsd": 9.5275,
}
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 32
PCM = b"\x00\x01" * 64


def _profile(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> None:
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)


async def _synthesize(monkeypatch: pytest.MonkeyPatch, **link_fields: Any) -> Any:
    link = {
        "url": SIGNED_URL,
        "expiresAt": "2026-10-11T12:15:00.000Z",
        "contentType": "audio/wav",
        # Above the inline cap, so no download is attempted.
        "sizeBytes": action_tools._INLINE_AUDIO_MAX_BYTES + 1,
        "sampleRate": 24000,
        "durationSeconds": 1050,
        **link_fields,
    }

    async def fake_raw(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=json.dumps(link).encode(), content_type="application/json; charset=UTF-8"
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)
    return await action_tools._synthesize_speech({"text": "hi", "intent": {"language": "en"}})


async def _transcribe(monkeypatch: pytest.MonkeyPatch, done: dict[str, Any]) -> Any:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=f"event: done\ndata: {json.dumps(done)}\n\n".encode(),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)
    return await action_tools.transcribe_audio("https://storage.example.com/rec.mp3", language="en")


# --- synthesis ---------------------------------------------------------------


async def test_linked_synthesis_carries_the_cost_the_server_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    out = await _synthesize(monkeypatch, usage=USAGE)

    payload = out.structured_content
    assert payload["cost_usd"] == 0.4725
    assert payload["billed_quantity"] == 15750
    assert payload["billed_unit"] == "characters"
    assert payload["rate"] == {"usd": 0.03, "per": "1,000 characters"}
    assert payload["balance_after_usd"] == 9.5275
    # The payload is not rendered as text for a synthesis (it can hold base64),
    # so a text-only host reads the cost from this line.
    assert (
        "Cost: $0.4725 (15,750 characters at $0.0300 per 1,000 characters). Balance after: $9.53.\n"
    ) in out.content[0].text


async def test_linked_synthesis_is_unchanged_when_the_server_sends_no_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    out = await _synthesize(monkeypatch)

    assert not COST_KEYS & set(out.structured_content)
    assert out.content[0].text == (
        "Synthesized 1050.0 s of audio/wav.\n"
        f"Download link (valid until 2026-10-11T12:15:00.000Z): {SIGNED_URL}\n"
        "Pass this URL as audio_url to audio.transcribe to transcribe it."
    )


@pytest.mark.parametrize("profile", sorted(NO_PRICING_PROFILES))
async def test_linked_synthesis_names_no_amount_where_the_surface_names_no_price(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    _profile(monkeypatch, profile)
    out = await _synthesize(monkeypatch, usage=USAGE)

    assert not COST_KEYS & set(out.structured_content)
    assert "Cost" not in out.content[0].text and "$" not in out.content[0].text


async def test_each_usage_field_is_passed_only_when_it_is_well_formed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    out = await _synthesize(
        monkeypatch,
        usage={
            "costUsd": 0.002,
            "billedQuantity": "many",
            "billedUnit": "bytes",
            "rate": {"usd": None, "per": "1,000 bytes"},
            "balanceAfterUsd": True,
        },
    )

    assert COST_KEYS & set(out.structured_content) == {"cost_usd"}
    assert "Cost: $0.0020.\n" in out.content[0].text
    for malformed in ("0.47", None, [], {"costUsd": float("nan")}, {"costUsd": -1}):
        assert action_tools._usage_fields(malformed) == {}


async def test_a_negative_balance_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _profile(monkeypatch, None)
    assert action_tools._usage_fields({"costUsd": 2, "balanceAfterUsd": -0.12}) == {
        "cost_usd": 2,
        "balance_after_usd": -0.12,
    }


async def _router_synthesis(monkeypatch: pytest.MonkeyPatch, characters: int | None) -> Any:
    async def fake_router(
        request_payload: dict[str, Any], *, token: str
    ) -> http_client.RouterAudioResponse:
        return http_client.RouterAudioResponse(
            content=PCM,
            content_type="application/octet-stream",
            provider="inworld",
            model="inworld-tts-2",
            usage_characters=characters,
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", fake_router)
    return await action_tools._synthesize_speech({"text": "hi", "intent": {"language": "en"}})


async def test_router_synthesis_reports_billed_characters_and_never_a_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    payload = (await _router_synthesis(monkeypatch, 2)).structured_content
    assert payload["billed_quantity"] == 2
    assert payload["billed_unit"] == "characters"
    assert "cost_usd" not in payload and "balance_after_usd" not in payload

    assert not COST_KEYS & set((await _router_synthesis(monkeypatch, None)).structured_content)

    _profile(monkeypatch, CHATGPT_PROFILE)
    assert not COST_KEYS & set((await _router_synthesis(monkeypatch, 2)).structured_content)


async def test_router_synthesis_names_the_billed_characters_in_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The base64 payload is never rendered, so a text-only host reads this line only.
    _profile(monkeypatch, None)
    assert "Billed for 1,575 characters." in (
        (await _router_synthesis(monkeypatch, 1575)).content[0].text
    )
    assert "Billed" not in (await _router_synthesis(monkeypatch, None)).content[0].text

    _profile(monkeypatch, CHATGPT_PROFILE)
    assert "Billed" not in (await _router_synthesis(monkeypatch, 1575)).content[0].text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "$0.00"),
        (9.5275, "$9.53"),
        (0.4725, "$0.4725"),
        (0.03, "$0.0300"),
        (0.0001, "$0.0001"),
        (0.000021, "$0.000021"),
        (0.0000035, "$0.0000035"),
        (-0.00002, "$-0.000020"),
    ],
)
def test_a_small_nonzero_amount_never_reads_as_zero(value: float, expected: str) -> None:
    assert action_tools._usd(value) == expected


async def test_a_tiny_charge_and_rate_keep_their_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    _profile(monkeypatch, None)
    out = await _synthesize(
        monkeypatch,
        usage={
            "costUsd": 0.000021,
            "billedQuantity": 7,
            "billedUnit": "characters",
            "rate": {"usd": 0.000003, "per": "character"},
        },
    )
    assert "Cost: $0.000021 (7 characters at $0.0000030 per character)." in out.content[0].text


@pytest.mark.parametrize(
    ("header", "expected"),
    [("1575", 1575), (" 12 ", 12), ("0", 0), (None, None), ("", None), ("1.5", None), ("-3", None)],
)
def test_router_usage_header_is_a_plain_count(header: str | None, expected: int | None) -> None:
    assert http_client._header_count(header) == expected


# --- transcription -----------------------------------------------------------


async def test_platform_transcription_carries_the_cost_on_the_done_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    usage = {
        "costUsd": 0.0125,
        "billedQuantity": 62.5,
        "billedUnit": "seconds",
        "rate": {"usd": 0.012, "per": "minute"},
        "balanceAfterUsd": 4.2,
    }
    out = await _transcribe(monkeypatch, {"text": "Hello there.", "usage": usage})

    payload = out.structured_content
    assert payload["cost_usd"] == 0.0125
    assert payload["billed_quantity"] == 62.5
    assert payload["billed_unit"] == "seconds"
    assert payload["rate"] == {"usd": 0.012, "per": "minute"}
    assert payload["balance_after_usd"] == 4.2
    # A transcript's payload is the text a text-only host reads.
    assert "cost_usd" in out.content[0].text


async def test_a_long_transcript_does_not_cut_off_the_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spekoai_mcp.tool_text import TEXT_CHAR_CEILING

    _profile(monkeypatch, None)
    usage = {
        "costUsd": 1.2,
        "billedQuantity": 6000,
        "billedUnit": "seconds",
        "rate": {"usd": 0.012, "per": "minute"},
        "balanceAfterUsd": 3.3,
    }
    transcript = "word " * (TEXT_CHAR_CEILING // 4)
    out = await _transcribe(monkeypatch, {"text": transcript, "usage": usage})

    rendered = out.content[0].text
    assert len(transcript) > TEXT_CHAR_CEILING
    for key in ("cost_usd", "billed_quantity", "billed_unit", "rate", "balance_after_usd"):
        assert key in rendered[:TEXT_CHAR_CEILING], key
    assert rendered.index("cost_usd") < rendered.index('"text"')


async def test_platform_transcription_is_unchanged_without_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, None)
    out = await _transcribe(monkeypatch, {"text": "Hello there."})
    assert out.structured_content == {"text": "Hello there.", "language": "en"}


async def test_platform_transcription_names_no_amount_on_chatgpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _profile(monkeypatch, CHATGPT_PROFILE)
    out = await _transcribe(monkeypatch, {"text": "Hello there.", "usage": USAGE})
    assert out.structured_content == {"text": "Hello there.", "language": "en"}
    assert "$" not in out.content[0].text


# --- descriptions ------------------------------------------------------------


async def _descriptions(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> dict[str, str]:
    _profile(monkeypatch, profile)
    return {tool.name: tool.description or "" for tool in await create_server().list_tools()}


async def test_audio_descriptions_name_the_cost_fields_where_prices_are_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = await _descriptions(monkeypatch, None)
    chatgpt = await _descriptions(monkeypatch, CHATGPT_PROFILE)
    for name in ("audio.synthesize", "audio.transcribe"):
        assert default[name].endswith(action_tools._COST_NOTE)
        assert "cost_usd" not in chatgpt[name]
        assert default[name] == f"{chatgpt[name]}\n\n{action_tools._COST_NOTE}"


async def test_call_price_comes_from_the_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = await _descriptions(monkeypatch, None)
    phone_number = " ".join(default["phone_numbers.create"].split())
    for text in (default["sessions.phone.create"], phone_number):
        assert "sessions.phone.quote" in text
        assert "$" not in text
    # The buyer still hears the price, that setup is not refunded and that it renews.
    assert "tell the owner the price and get their OK first" in phone_number
    assert "Setup is never refunded" in phone_number
    assert "renews monthly until it is released" in phone_number


async def test_search_voices_prices_from_the_billed_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    description = (await _descriptions(monkeypatch, "builder"))["voices.search"]
    assert "`price.billed_per_1k_units_usd` is what this workspace pays per 1,000" in description
    assert "markup" not in description
    assert "`price: null` means there is no rate to quote for that voice." in description
