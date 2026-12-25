"""A repeat of a payment refusal that cannot pass is not sent again.

Agents narrating a long script send each part to audio.synthesize, and every
part got the same 402. After a PROVIDER_REQUIRES_TOP_UP refusal, a request that
pins only the refused providers returns that refusal again without a call to
the API; after INSUFFICIENT_CREDITS, every synthesis does. The memory lasts
90 seconds per workspace, shorter than a sign-in and checkout.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

import spekoai_mcp.http_client as http_client
import spekoai_mcp.profiles as profiles
from spekoai_mcp import action_tools, top_up_refusal_memory
from spekoai_mcp.http_client import SpekoRawResponse
from spekoai_mcp.profiles import DEFAULT_PROFILE_ENV_VAR

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00audio"
REFUSAL = (
    "ElevenLabs needs one top-up of the workspace, any amount from $5, before it runs on "
    "Speko's keys. Free credit covers every other provider: send the request without the "
    "ElevenLabs provider pin, voice and model. Every request pinned to ElevenLabs (provider, "
    "voice or model) gets this error until the top-up. Sending it again unchanged returns the "
    "same error."
)
PINNED = {
    "text": "Part one.",
    "constraints": {"allowedProviders": {"tts": ["elevenlabs"]}},
}
MODEL_PINNED = {"text": "Part two.", "model": "elevenlabs:eleven_v3"}
UNPINNED = {"text": "Part one.", "intent": {"language": "en"}}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    top_up_refusal_memory.clear()
    clock = _Clock()
    monkeypatch.setattr(top_up_refusal_memory, "_now", clock)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    yield clock
    top_up_refusal_memory.clear()


def _use(monkeypatch: pytest.MonkeyPatch, organization_id: str, profile: str = "customer") -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)
    token = SimpleNamespace(claims={"auth_method": "oauth", "organization_id": organization_id})
    monkeypatch.setattr(profiles, "get_access_token", lambda: token)


def _api(monkeypatch: pytest.MonkeyPatch, *, refuse: bool = True) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        sent.append(body)
        if refuse:
            raise http_client.SpekoApiError(
                402, REFUSAL, trace_id="req_402", code="PROVIDER_REQUIRES_TOP_UP"
            )
        return SpekoRawResponse(content=MP3, content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)
    return sent


async def _refusal_text(body: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as raised:
        await action_tools.synthesize_speech(body)
    return str(raised.value)


async def test_second_pinned_synth_in_the_window_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, _fresh: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    first = await _refusal_text(PINNED)
    assert len(sent) == 1
    assert not first.startswith("Not sent")

    _fresh.now += 42
    with caplog.at_level(logging.INFO, logger=top_up_refusal_memory.__name__):
        second = await _refusal_text(MODEL_PINNED)
        third = await _refusal_text(PINNED)

    assert len(sent) == 1
    assert second == (
        "Not sent: this workspace got the same refusal for ElevenLabs 42 seconds ago, and a "
        f"repeat within 90 seconds returns it again. {first}"
    )
    assert third == second
    lines = [r.getMessage() for r in caplog.records]
    assert (
        lines.count(
            "audio.synthesize not sent: repeat of PROVIDER_REQUIRES_TOP_UP for organization org_a"
        )
        == 2
    )


async def test_unpinned_synth_after_a_refusal_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text(PINNED)
    _api_ok = _api(monkeypatch, refuse=False)
    await action_tools.synthesize_speech(UNPINNED)
    assert len(sent) == 1
    assert len(_api_ok) == 1
    # Another vendor in the allowlist is not a repeat either.
    mixed = {"text": "x", "constraints": {"allowedProviders": {"tts": ["elevenlabs", "cartesia"]}}}
    await action_tools.synthesize_speech(mixed)
    assert len(_api_ok) == 2


async def test_pinned_synth_after_the_window_is_sent(
    monkeypatch: pytest.MonkeyPatch, _fresh: _Clock
) -> None:
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text(PINNED)
    _fresh.now += 89
    assert (await _refusal_text(PINNED)).startswith("Not sent")
    assert len(sent) == 1
    _fresh.now += 1
    assert not (await _refusal_text(PINNED)).startswith("Not sent")
    assert len(sent) == 2


async def test_another_organization_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text(PINNED)
    _use(monkeypatch, "org_b")
    assert not (await _refusal_text(PINNED)).startswith("Not sent")
    assert len(sent) == 2


async def test_chatgpt_repeat_names_no_top_up(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "org_a", profile="chatgpt")
    sent = _api(monkeypatch)
    first = await _refusal_text(PINNED)
    second = await _refusal_text(PINNED)
    assert len(sent) == 1
    assert second == (
        "Not sent: this workspace got the same refusal for ElevenLabs 0 seconds ago, and a "
        f"repeat within 90 seconds returns it again. {first}"
    )
    assert "top-up" not in second.lower()


async def test_no_organization_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")
    monkeypatch.setattr(profiles, "get_access_token", lambda: None)
    sent = _api(monkeypatch)
    await _refusal_text(PINNED)
    await _refusal_text(PINNED)
    assert len(sent) == 2


def test_memory_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(top_up_refusal_memory, "MAX_ENTRIES", 3)
    exc = http_client.SpekoApiError(402, REFUSAL, code="PROVIDER_REQUIRES_TOP_UP")
    for i in range(5):
        _use(monkeypatch, f"org_{i}")
        try:
            raise ToolError("refused") from exc
        except ToolError as error:
            top_up_refusal_memory.remember(PINNED, error)
    assert [org for org, _ in top_up_refusal_memory._refusals] == ["org_2", "org_3", "org_4"]


async def test_out_of_credit_holds_back_every_synthesis(
    monkeypatch: pytest.MonkeyPatch, _fresh: _Clock
) -> None:
    _use(monkeypatch, "org_a")
    sent: list[Any] = []

    async def broke(method: str, path: str, *, body: Any = None, timeout: float = 60.0) -> Any:
        sent.append(body)
        raise http_client.SpekoApiError(
            402, "Insufficient credit balance.", code="INSUFFICIENT_CREDITS", balance_usd=0.0
        )

    monkeypatch.setattr(http_client, "call_speko_api_raw", broke)
    first = await _refusal_text(UNPINNED)
    _fresh.now += 5
    second = await _refusal_text({"text": "Part two.", "intent": {"language": "en"}})
    assert len(sent) == 1
    assert second == (
        "Not sent: this workspace got the same refusal 5 seconds ago, and a repeat within "
        f"90 seconds returns it again. {first}"
    )
    _fresh.now += 90
    await _refusal_text(UNPINNED)
    assert len(sent) == 2


async def test_voice_only_and_bare_model_repeats_are_held_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate refuses an ElevenLabs voice alone and a bare `eleven_*` model too."""
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    voice_only = {"text": "Part one.", "voice": "Hi3DUV8jHzbYsJRTGATD"}
    await _refusal_text(voice_only)
    assert len(sent) == 1

    for body in (
        {"text": "Part two.", "voice": "Hi3DUV8jHzbYsJRTGATD"},
        {"text": "Part three.", "model": "eleven_v3"},
        {"text": "Part four.", "voice": "Hi3DUV8jHzbYsJRTGATD", "model": "eleven_flash_v2"},
    ):
        assert (await _refusal_text(body)).startswith("Not sent")
    assert len(sent) == 1


async def test_requests_that_can_route_elsewhere_are_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text({"text": "Part one.", "voice": "Hi3DUV8jHzbYsJRTGATD"})
    ok = _api(monkeypatch, refuse=False)
    for body in (
        {"text": "x", "voice": "another-voice"},
        {"text": "x", "model": "sonic-3"},
        {
            "text": "x",
            "voice": "Hi3DUV8jHzbYsJRTGATD",
            "constraints": {"allowedProviders": {"tts": ["cartesia"]}},
        },
    ):
        await action_tools.synthesize_speech(body)
    assert len(sent) == 1
    assert len(ok) == 3


async def test_voice_from_a_pinned_refusal_is_not_treated_as_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allowlist caused that refusal; the voice may be another vendor's."""
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text({**PINNED, "voice": "cartesia-voice-1"})
    ok = _api(monkeypatch, refuse=False)
    await action_tools.synthesize_speech({"text": "x", "voice": "cartesia-voice-1"})
    assert len(sent) == 1
    assert len(ok) == 1


async def test_gated_allowlist_holds_back_a_new_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit ElevenLabs allowlist decides before the voice, as on the server."""
    _use(monkeypatch, "org_a")
    sent = _api(monkeypatch)
    await _refusal_text(PINNED)
    held = await _refusal_text({**PINNED, "voice": "some-other-voice"})
    assert held.startswith("Not sent")
    assert len(sent) == 1
