"""Tests for the speech synthesis and transcription tools.

Two things are being pinned here:

1. The tools work — correct endpoint, correct body, and a transcript
   assembled out of the SSE frames `/v1/transcribe` actually answers with.
2. `audio.synthesize` is absent from the Anthropic host's surface while
   `audio.transcribe` stays. Anthropic's Software Directory Policy prohibits
   software that generates audio content, so the published listing omits
   synthesis; transcription returns text and is unaffected. Direct MCP
   clients keep both on the default `/mcp` path.
"""

from __future__ import annotations

import base64
import gzip
import importlib.util
import json
import logging
import socket
import traceback
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import NotFoundError, ToolError

import spekoai_mcp.action_tools as action_tools
import spekoai_mcp.http_client as http_client
from spekoai_mcp import profiles, server
from spekoai_mcp.action_manifest import action_entries, action_manifest
from spekoai_mcp.apps import AUDIO_PLAYER_URI, OPENAI_TEMPLATE_META_KEY
from spekoai_mcp.http_client import SpekoRawResponse
from spekoai_mcp.profiles import (
    CONNECTOR_EXCLUDED_TOOL_NAMES,
    CONNECTOR_PROFILE,
    DEFAULT_PROFILE_ENV_VAR,
)
from spekoai_mcp.server import create_server

MP3 = b"ID3\x04\x00audio-bytes"
DRIVE_MESSAGE = (
    "Google requires access to this file, so Speko received Google's web page instead of "
    "the audio. In Google Drive open Share, set General access to 'Anyone with the link', "
    "then send the same link again. Only the file's owner can change this: ask the user to "
    "do it and confirm before calling again, because the same link fails the same way "
    "until it is shared."
)
NO_SPEECH_MESSAGE = (
    "No speech was recognized in the audio. Check the recording before trying again."
)
INCOMPLETE_MESSAGE = "Speko returned an incomplete transcription response. Try again."


def _web_page_message(host: str, kind: str) -> str:
    return (
        f"The link returned a web page ({kind}) from {host}, not an audio file. "
        "Send a link that downloads the audio directly "
        "(mp3, wav, m4a, ogg, flac, webm) without a sign-in."
    )


def _public_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]


class _FakeNetworkStream:
    """Stands in for the live socket httpx exposes via extensions."""

    def __init__(self, peer: str) -> None:
        self._peer = peer

    def get_extra_info(self, name: str) -> Any:
        return (self._peer, 443) if name == "server_addr" else None


class _FakeStream:
    """One httpx streaming response."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        peer: str | None = "93.184.216.34",
    ) -> None:
        self.status_code = status_code
        # The fetch must use its redirect walk, not a response URL supplied by a transport.
        self.url = httpx.URL("https://unrelated-response.example.com/")
        self.headers = headers or {}
        self._chunks = chunks or []
        self.extensions: dict[str, Any] = {}
        if peer is not None:
            self.extensions["network_stream"] = _FakeNetworkStream(peer)

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308)

    def raise_for_status(self) -> None:
        httpx.Response(self.status_code, request=httpx.Request("GET", self.url)).raise_for_status()

    async def aiter_bytes(self) -> Any:
        for chunk in self._chunks:
            yield chunk

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _client_returning(
    response: _FakeStream | list[_FakeStream],
    *,
    requested: list[str] | None = None,
    client_options: list[dict[str, Any]] | None = None,
) -> Any:
    """Allow a real redirect walk while keeping every response deterministic."""

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            self._responses = iter(response) if isinstance(response, list) else None
            if client_options is not None:
                client_options.append(kwargs)

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def stream(self, method: str, url: str) -> _FakeStream:
            if requested is not None:
                requested.append(url)
            if self._responses is not None:
                return next(self._responses)
            assert isinstance(response, _FakeStream)
            return response

    return FakeClient


def _force_deployment_profile(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> None:
    """Configure the tool surface selected by one deployed host."""
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)


# --- the tools are registered ----------------------------------------------


async def test_both_audio_tools_are_on_the_default_surface() -> None:
    names = [tool.name for tool in await create_server().list_tools()]
    assert "audio.synthesize" in names
    assert "audio.transcribe" in names


async def test_synthesize_teaches_the_pin_form_the_server_parses() -> None:
    # The description once said "'provider/model' such as 'cartesia/sonic-3'";
    # nothing split on `/`, so those pins 422'd as unknown providers.
    tool = next(t for t in await create_server().list_tools() if t.name == "audio.synthesize")
    description = json.dumps(tool.parameters)
    assert "provider/model" not in description
    assert "cartesia/sonic-3" not in description
    assert "'provider:model'" in description
    assert "'soniox:tts-rt-v2'" in description


async def test_synthesize_examples_do_not_steer_to_a_top_up_gated_provider() -> None:
    # Claude copies the examples. They named ElevenLabs, which a workspace on
    # free credit cannot run on Speko's key (PROVIDER_REQUIRES_TOP_UP), so the
    # examples are providers free credit covers. The gate itself is stated by
    # the refusal (payment.py), not by the description: a top-up sentence in
    # tool text reads as promotion to directory reviewers.
    tool = next(t for t in await create_server().list_tools() if t.name == "audio.synthesize")
    description = json.dumps(tool.parameters)
    assert "eleven_multilingual_v2" not in description
    assert "'elevenlabs'" not in description
    assert "PROVIDER_REQUIRES_TOP_UP" not in description
    assert "top-up" not in description


async def test_synthesize_says_it_does_not_clone_a_voice() -> None:
    tool = next(t for t in await create_server().list_tools() if t.name == "audio.synthesize")
    description = tool.parameters["properties"]["body"]["description"]
    assert "takes no reference audio and does not clone a voice" in description
    assert "voice_clones" not in description


# --- synthesis -------------------------------------------------------------


async def test_synthesize_posts_the_body_and_returns_base64_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server with no media bucket streams bytes; that result is unchanged."""
    seen: dict[str, Any] = {}

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        seen.update(method=method, path=path, body=body, timeout=timeout)
        return SpekoRawResponse(content=MP3, content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    body = {"text": "Your table is ready.", "intent": {"language": "en"}, "sampleRate": 24000}
    out = await action_tools.synthesize_speech(body)

    assert seen["method"] == "POST"
    assert seen["path"] == "/v1/synthesize"
    assert seen["body"] == {**body, "delivery": "link", "useSavedPronunciations": True}
    assert "delivery" not in body
    assert seen["timeout"] == action_tools._LINKED_SYNTHESIS_TIMEOUT_S
    assert out.content[0].text == f"Synthesized {len(MP3)} bytes of audio/mpeg."
    assert out.structured_content == {
        "audio_base64": base64.b64encode(MP3).decode("ascii"),
        "content_type": "audio/mpeg",
        "size_bytes": len(MP3),
        "sample_rate": 24000,
    }
    assert base64.b64decode(out.structured_content["audio_base64"]) == MP3


async def test_synthesize_rejects_an_empty_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silent success is worse than an error: empty audio must not look synthesized."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        return SpekoRawResponse(content=b"", content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError, match="empty body"):
        await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})


async def test_synthesize_no_provider_says_change_the_request_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 422 repeated unchanged is the same 422; the generic step said "Retry"."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            422, "No TTS provider available at 48000 Hz", code="NO_PROVIDER_AVAILABLE"
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError) as raised:
        await action_tools.synthesize_speech(
            {"text": "hi", "intent": {"language": "en"}, "sampleRate": 48000}
        )
    message = str(raised.value)
    assert action_tools.NO_PROVIDER_AVAILABLE_NEXT_STEP in message
    assert "Retry the Speko MCP request" not in message


async def test_synthesize_text_too_long_says_split_the_text_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same text returns the same 422, so the step names the split, not a retry."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            422,
            "Text is 8000 characters, and no provider for this request can synthesize it in "
            "one request. Split the text into parts of at most 3861 characters and send each "
            "part as its own request.",
            code="TEXT_TOO_LONG",
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError) as raised:
        await action_tools.synthesize_speech({"text": "x" * 8000, "intent": {"language": "en"}})
    message = str(raised.value)
    assert action_tools.TEXT_TOO_LONG_NEXT_STEP in message
    assert "3861 characters" in message
    assert "Retry the Speko MCP request" not in message


def test_phone_purchase_gate_codes_do_not_invite_an_auth_retry() -> None:
    for code in (
        "PHONE_NUMBER_KYB_REQUIRED",
        "PHONE_NUMBER_KYB_REVIEW_HOLD",
        "BUY_PHONE_NUMBERS_DISABLED_FOR_ORG",
    ):
        exc = http_client.SpekoApiError(403, "gated", code=code)
        step = action_tools.next_step_for_error(exc, path="/v1/phone-numbers/available")
        assert "Check authentication" not in step


PCM = b"\x00\x01" * 64


async def test_synthesize_prefers_the_router_with_an_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_router(
        request_payload: dict[str, Any], *, token: str
    ) -> http_client.RouterAudioResponse:
        seen.update(payload=request_payload, token=token)
        return http_client.RouterAudioResponse(
            content=PCM,
            content_type="application/octet-stream",
            provider="inworld",
            model="inworld-tts-2",
        )

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the Platform endpoint must not be reached")

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", fake_router)
    monkeypatch.setattr(http_client, "call_speko_api_raw", unreachable)

    out = await action_tools.synthesize_speech(
        {
            "text": "Your table is ready.",
            "intent": {"language": "es-MX", "optimizeFor": "accuracy"},
            "voice": "Aoede",
            "sampleRate": 24000,
        }
    )

    assert seen["token"] == "sk_live_test"
    assert seen["payload"] == {
        # Platform's `accuracy` is the Router's `quality`.
        "routing": {"mode": "auto", "objective": "quality"},
        "input": "Your table is ready.",
        "audio": {"encoding": "pcm_s16le", "sample_rate_hz": 24000, "channels": 1},
        "voice": "Aoede",
        "language": "es-MX",
    }
    # The Router streams headerless PCM labelled application/octet-stream; the
    # tool wraps it in WAV so a saved file opens and audio.transcribe takes it.
    assert out.structured_content["content_type"] == "audio/wav"
    assert out.structured_content["provider"] == "inworld"
    assert out.structured_content["model"] == "inworld-tts-2"
    wav = base64.b64decode(out.structured_content["audio_base64"])
    assert action_tools._is_wav(wav)
    assert wav[44:] == PCM
    assert int.from_bytes(wav[24:28], "little") == 24000
    assert int.from_bytes(wav[40:44], "little") == len(PCM)
    assert out.structured_content["size_bytes"] == len(PCM) + 44


async def test_synthesize_maps_a_single_pin_to_explicit_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_router(
        request_payload: dict[str, Any], *, token: str
    ) -> http_client.RouterAudioResponse:
        seen["payload"] = request_payload
        return http_client.RouterAudioResponse(PCM, "application/octet-stream", None, None)

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", fake_router)

    await action_tools.synthesize_speech(
        {
            "text": "hi",
            "intent": {"language": "en"},
            "constraints": {"allowedProviders": {"tts": ["cartesia:sonic-3.5"]}},
        }
    )

    assert seen["payload"]["routing"] == {
        "mode": "explicit",
        "provider": "cartesia",
        "model": "sonic-3.5",
    }
    # Unstated sample rate still has to reach the Router: its body requires one.
    assert seen["payload"]["audio"]["sample_rate_hz"] == 24000


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"text": "hi", "intent": {"language": "en"}, "speed": 1.2}, "speed"),
        ({"text": "hi", "intent": {"language": "en"}, "spokenForm": True}, "spokenForm"),
        (
            {
                "text": "hi",
                "intent": {"language": "en"},
                "pronunciations": [{"word": "hi", "sayAs": "high"}],
            },
            "pronunciations",
        ),
        (
            {"text": "hi", "intent": {"language": "en"}, "speakBracketedText": True},
            "speakBracketedText",
        ),
        ({"text": "hi", "intent": {"language": "en"}, "instructions": "warmly"}, "instructions"),
        ({"text": "hi", "intent": {"language": "en"}, "model": "sonic-2"}, "bare model id"),
        ({"text": "hi", "intent": {"language": "en", "region": "us"}}, "intent.region"),
        ({"text": " ... ", "intent": {"language": "en"}}, "speechless text"),
        (
            {
                "text": "hi",
                "intent": {"language": "en"},
                "constraints": {"allowedProviders": {"tts": ["a:1", "b:2"]}},
            },
            "a candidate set",
        ),
    ],
)
async def test_synthesize_stays_on_platform_for_what_the_router_cannot_say(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], why: str
) -> None:
    """Losing a knob silently is worse than using the older endpoint."""
    seen: dict[str, Any] = {}

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"{why} has no Router equivalent and must not be dropped")

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        seen["path"] = path
        return SpekoRawResponse(content=MP3, content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", unreachable)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    await action_tools.synthesize_speech(body)

    assert seen["path"] == "/v1/synthesize"


async def test_synthesize_falls_back_when_the_router_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def failing_router(*args: Any, **kwargs: Any) -> Any:
        raise http_client.SpekoApiError(400, "refused", code="capability_unsupported")

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        seen["path"] = path
        return SpekoRawResponse(content=MP3, content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", failing_router)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    assert seen["path"] == "/v1/synthesize"
    assert out.structured_content["content_type"] == "audio/mpeg"


async def test_synthesize_raises_a_router_provider_error_rather_than_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying a provider failure on Platform synthesizes and bills twice."""

    async def failing_router(*args: Any, **kwargs: Any) -> Any:
        raise http_client.SpekoApiError(502, "upstream died", code="provider_error")

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a provider error must not fall back")

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", failing_router)
    monkeypatch.setattr(http_client, "call_speko_api_raw", unreachable)

    with pytest.raises(ToolError) as raised:
        await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})
    # Raised with a next step, and the Platform error kept as the cause so the
    # tool_error log line still carries its status and code.
    assert isinstance(raised.value.__cause__, http_client.SpekoApiError)
    assert "next_step=" in str(raised.value)


# --- linked synthesis (`delivery: 'link'`) ---------------------------------

SHORT_URL = "https://api.speko.dev/audio/d/" + "a" * 32
SIGNED_URL = (
    "https://storage.googleapis.com/speko-action-media/org_1/abc/speech.wav"
    "?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=deadbeef"
)


def _link_response(**overrides: Any) -> SpekoRawResponse:
    link = {
        "url": SIGNED_URL,
        "expiresAt": "2026-10-11T12:15:00.000Z",
        "contentType": "audio/wav",
        "sizeBytes": 48_044,
        "sampleRate": 24000,
        "durationSeconds": 1,
        "provider": "cartesia",
        "model": "sonic-3",
        **overrides,
    }
    return SpekoRawResponse(
        content=json.dumps(link).encode(), content_type="application/json; charset=UTF-8"
    )


def _platform_returning(monkeypatch: pytest.MonkeyPatch, response: SpekoRawResponse) -> None:
    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        return response

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)


async def test_linked_synthesis_puts_the_url_in_the_text_and_keeps_small_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A text-only host sees only the text block, so the link has to be in it."""
    wav = action_tools._pcm_to_wav(PCM, 24000)
    fetched: list[str] = []

    async def fake_download(url: str) -> bytes:
        fetched.append(url)
        return wav

    _platform_returning(monkeypatch, _link_response(sizeBytes=len(wav)))
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", fake_download)

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    text = out.content[0].text
    assert SIGNED_URL in text
    assert "audio_url" in text and "audio.transcribe" in text
    assert text.startswith("Synthesized 1.0 s of audio/wav (cartesia sonic-3).")
    assert fetched == [SIGNED_URL]
    assert out.structured_content == {
        "url": SIGNED_URL,
        "expires_at": "2026-10-11T12:15:00.000Z",
        "content_type": "audio/wav",
        "size_bytes": len(wav),
        "sample_rate": 24000,
        "duration_seconds": 1,
        "provider": "cartesia",
        "model": "sonic-3",
        # Still embedded, so the bundled player keeps playing short clips.
        "audio_base64": base64.b64encode(wav).decode("ascii"),
    }


async def test_short_link_plays_inline_but_only_the_short_url_reaches_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = action_tools._pcm_to_wav(PCM, 24000)
    real_client = httpx.AsyncClient
    requested = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == SHORT_URL:
            return httpx.Response(302, headers={"location": SIGNED_URL})
        return httpx.Response(200, content=wav)

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(action_tools.httpx, "AsyncClient", client)
    _platform_returning(monkeypatch, _link_response(url=SHORT_URL, sizeBytes=len(wav)))
    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})
    assert requested == [SHORT_URL, SIGNED_URL]
    assert out.structured_content["audio_base64"] == base64.b64encode(wav).decode("ascii")
    assert out.structured_content["url"] == SHORT_URL
    assert SHORT_URL in out.content[0].text
    assert "X-Goog-" not in out.content[0].text


@pytest.mark.parametrize("location", ["https://storage.googleapis.com.evil.test/a", SIGNED_URL])
async def test_inline_audio_refuses_foreign_or_additional_redirects(
    monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    real_client = httpx.AsyncClient
    requested = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": location})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(action_tools.httpx, "AsyncClient", client)
    assert await action_tools._download_synthesized_audio(SHORT_URL) is None
    assert requested == ([SHORT_URL, SIGNED_URL] if location == SIGNED_URL else [SHORT_URL])


async def test_expired_short_link_points_back_to_the_stored_synthesis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, None)
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx, "AsyncClient", _client_returning(_FakeStream(status_code=410))
    )
    with pytest.raises(ToolError, match="audio.synthesis.get") as error:
        await action_tools._fetch_audio(SHORT_URL)
    assert SHORT_URL not in str(error.value)


@pytest.mark.parametrize("size", [48_044, 10**9])
async def test_unavailable_short_link_keeps_the_id_and_hides_the_fallback_url(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    synthesis_id = "0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f"
    raw = _link_response(id=synthesis_id, sizeBytes=size, shortLinkUnavailable=True)

    async def refresh(clip_id: str) -> dict[str, Any]:
        assert clip_id == synthesis_id
        return json.loads(raw.content)

    async def download(url: str) -> bytes:
        assert url == SIGNED_URL
        return b"RIFF-clip"

    monkeypatch.setattr(action_tools, "_fresh_synthesis_link", refresh)
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", download)
    first = await action_tools._linked_synthesis_result(raw.content)
    refreshed = await action_tools.get_synthesis_link(synthesis_id)
    for out in (first, refreshed):
        assert out.structured_content["synthesis_id"] == synthesis_id
        assert out.structured_content["short_link_unavailable"]
        assert "url" not in out.structured_content
        assert ("audio_base64" in out.structured_content) == (size == 48_044)
        assert SIGNED_URL not in out.content[0].text
        assert f"audio.synthesis.get with synthesis_id '{synthesis_id}'" in out.content[0].text


async def test_linked_synthesis_names_its_id_and_the_way_back_to_the_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The link expires; the id is how a later turn gets the audio back."""
    synthesis_id = "0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f"
    _platform_returning(monkeypatch, _link_response(id=synthesis_id, sizeBytes=10**9))

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    assert out.structured_content["synthesis_id"] == synthesis_id
    assert f"audio.synthesis.get with synthesis_id '{synthesis_id}'" in out.content[0].text


async def test_synthesis_get_re_signs_without_synthesizing_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthesis_id = "0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f"
    seen: list[tuple[str, str]] = []

    async def fake_api(method: str, path: str, body: Any = None) -> dict[str, Any]:
        seen.append((method, path))
        return {
            "id": synthesis_id,
            "url": SHORT_URL,
            "expiresAt": "2026-11-09T12:15:00.000Z",
            "contentType": "audio/wav",
            "sizeBytes": 48_044,
        }

    async def fake_download(url: str) -> bytes:
        assert url == SHORT_URL
        return b"RIFF-clip"

    monkeypatch.setattr(http_client, "call_speko_api", fake_api)
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", fake_download)

    out = await action_tools.get_synthesis_link(synthesis_id)

    assert seen == [("GET", f"/v1/synthesize/{synthesis_id}/link")]
    assert out.structured_content == {
        "synthesis_id": synthesis_id,
        "url": SHORT_URL,
        "expires_at": "2026-11-09T12:15:00.000Z",
        "content_type": "audio/wav",
        "size_bytes": 48_044,
        # Every client, not only Claude Code: the bundled player reads it.
        "audio_base64": base64.b64encode(b"RIFF-clip").decode("ascii"),
    }
    assert SHORT_URL in out.content[0].text
    assert "audio_base64" not in out.content[0].text


async def test_synthesis_get_renders_in_the_audio_player() -> None:
    """tkt_f3aea6b394f24a18: a refreshed link showed only text, no player."""
    mcp = create_server()
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    meta = tools["audio.synthesis.get"].meta or {}
    assert (meta.get("ui") or {}).get("resourceUri") == AUDIO_PLAYER_URI
    assert meta.get(OPENAI_TEMPLATE_META_KEY) == AUDIO_PLAYER_URI


async def test_synthesis_get_passes_the_clip_length_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unreachable(url: str) -> bytes:
        raise AssertionError("a clip over the cap must not be downloaded")

    async def fake_api(method: str, path: str, body: Any = None) -> dict[str, Any]:
        return {
            "url": SIGNED_URL,
            "expiresAt": "2026-11-09T12:15:00.000Z",
            "contentType": "audio/wav",
            "sizeBytes": 10**9,
            "sampleRate": 24_000,
            "durationSeconds": 31.6,
        }

    monkeypatch.setattr(http_client, "call_speko_api", fake_api)
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", unreachable)

    out = await action_tools.get_synthesis_link("0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f")

    assert out.structured_content["sample_rate"] == 24_000
    assert out.structured_content["duration_seconds"] == 31.6
    # Above the inline cap the link alone carries the clip.
    assert "audio_base64" not in out.structured_content
    assert "31.6 s" in out.content[0].text


async def test_synthesis_get_says_synthesize_again_once_the_audio_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_api(method: str, path: str, body: Any = None) -> dict[str, Any]:
        raise http_client.SpekoApiError(
            404, "No stored audio for this id", code="SYNTHESIS_AUDIO_NOT_FOUND"
        )

    monkeypatch.setattr(http_client, "call_speko_api", fake_api)

    with pytest.raises(ToolError, match="Synthesize the text again with audio.synthesize"):
        await action_tools.get_synthesis_link("0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f")


async def test_synthesis_get_follows_synthesize_off_the_directory_surface() -> None:
    assert "audio.synthesis.get" in CONNECTOR_EXCLUDED_TOOL_NAMES


async def test_linked_synthesis_omits_base64_above_the_inline_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long narration base64 overran Cloud Run's 32 MiB response cap."""

    async def unreachable(url: str) -> bytes:
        raise AssertionError("a clip over the cap must not be downloaded")

    _platform_returning(
        monkeypatch,
        _link_response(sizeBytes=action_tools._INLINE_AUDIO_MAX_BYTES + 1, durationSeconds=180.5),
    )
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", unreachable)

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    assert "audio_base64" not in out.structured_content
    assert out.structured_content["url"] == SIGNED_URL
    assert "180.5 s" in out.content[0].text
    assert SIGNED_URL in out.content[0].text


async def test_linked_synthesis_does_not_offer_transcription_past_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """audio.transcribe fetches at most 25 MB, so the step would only fail."""
    too_big = action_tools._MAX_AUDIO_BYTES + 1
    _platform_returning(monkeypatch, _link_response(sizeBytes=too_big, durationSeconds=600))

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    text = out.content[0].text
    assert SIGNED_URL in text
    assert "Pass this URL as audio_url" not in text
    assert "larger than audio.transcribe accepts (25 MB)" in text


async def test_text_too_long_to_inline_goes_to_platform_for_a_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Router audio is inline only; text whose audio could outgrow the cap is linked."""
    seen: dict[str, Any] = {}

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("text this long must not go to the Router")

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        seen["body"] = body
        return _link_response(sizeBytes=action_tools._INLINE_AUDIO_MAX_BYTES + 1)

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_speech", unreachable)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    long_text = "word " * 400  # 2,000 chars: over the 24 kHz bound of ~1,750
    out = await action_tools.synthesize_speech({"text": long_text, "intent": {"language": "en"}})

    assert seen["body"]["delivery"] == "link"
    assert SIGNED_URL in out.content[0].text


def test_the_router_inline_bound_covers_short_narration() -> None:
    payload = {"input": "x" * 1_700, "audio": {"sample_rate_hz": 24000}}
    assert action_tools._router_audio_fits_inline(payload)
    payload["input"] = "x" * 1_800
    assert not action_tools._router_audio_fits_inline(payload)


async def test_linked_synthesis_keeps_the_link_when_the_read_back_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failed_download(url: str) -> None:
        return None

    _platform_returning(monkeypatch, _link_response())
    monkeypatch.setattr(action_tools, "_download_synthesized_audio", failed_download)

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    assert "audio_base64" not in out.structured_content
    assert SIGNED_URL in out.content[0].text


async def test_linked_synthesis_without_a_url_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _platform_returning(monkeypatch, _link_response(url=None))

    with pytest.raises(ToolError, match="no audio link"):
        await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})


async def test_linked_synthesis_names_the_text_that_was_not_spoken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings = [
        {"kind": "param_dropped", "param": "speed", "reason": "unsupported"},
        {"kind": "bracketed_text_removed", "message": "Not read.", "removed": ["Sales", "Enter"]},
    ]
    big = action_tools._INLINE_AUDIO_MAX_BYTES + 1
    _platform_returning(monkeypatch, _link_response(sizeBytes=big, warnings=warnings))

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    assert out.structured_content["warnings"] == ["Not read. Not spoken: [Sales], [Enter]."]
    assert "Not spoken: [Sales], [Enter]." in out.content[0].text


@pytest.mark.parametrize(
    ("link", "listed", "warned"),
    [
        ({}, True, True),
        ({"pronunciationsApplied": True}, True, False),
        ({"pronunciationsApplied": False}, True, False),
        ({}, False, False),
    ],
)
async def test_a_server_that_ignores_pronunciations_is_not_passed_over(
    monkeypatch: pytest.MonkeyPatch, link: dict[str, Any], listed: bool, warned: bool
) -> None:
    big = action_tools._INLINE_AUDIO_MAX_BYTES + 1
    _platform_returning(monkeypatch, _link_response(sizeBytes=big, **link))
    body: dict[str, Any] = {"text": "Isa", "intent": {"language": "en"}}
    if listed:
        body["pronunciations"] = [{"word": "Isa", "sayAs": "ee sah"}]

    out = await action_tools.synthesize_speech(body)

    texts = " ".join(getattr(block, "text", "") for block in out.content)
    assert ("did not confirm that it used `pronunciations`" in texts) is warned
    assert out.structured_content.get("pronunciations_applied") == link.get("pronunciationsApplied")


async def test_an_oauth_session_uses_the_saved_pronunciations_and_hears_about_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    big = action_tools._INLINE_AUDIO_MAX_BYTES + 1
    sent: list[dict[str, Any]] = []

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        sent.append(body)
        used = body["useSavedPronunciations"]
        return _link_response(sizeBytes=big, savedPronunciationsApplied=used)

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)
    body: dict[str, Any] = {"text": "Isa", "intent": {"language": "en"}}

    used = await action_tools.synthesize_speech(body)
    left_out = await action_tools.synthesize_speech({**body, "useSavedPronunciations": False})

    assert [item["useSavedPronunciations"] for item in sent] == [True, False]
    assert used.structured_content["saved_pronunciations_applied"] is True
    assert "saved pronunciations were used" in used.content[0].text
    assert "saved_pronunciations_applied" not in left_out.structured_content
    assert "saved pronunciations" not in left_out.content[0].text


async def test_an_api_key_session_sends_the_saved_list_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        sent.append(body)
        return SpekoRawResponse(content=MP3, content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_test")
    # `speed` alone already takes the request to Platform.
    body: dict[str, Any] = {"text": "Isa", "intent": {"language": "en"}, "speed": 1.1}

    await action_tools.synthesize_speech(body)
    await action_tools.synthesize_speech({**body, "useSavedPronunciations": True})

    assert "useSavedPronunciations" not in sent[0]
    assert sent[1]["useSavedPronunciations"] is True
    plain = {"text": "Isa", "intent": {"language": "en"}}
    assert action_tools._router_speech_payload(plain) is not None
    assert action_tools._router_speech_payload({**plain, "useSavedPronunciations": True}) is None


async def test_the_synthesis_link_is_a_fetchable_transcription_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narration -> transcription: the signed URL passes audio.transcribe's fetch."""
    wav = action_tools._pcm_to_wav(PCM, 24000)
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(chunks=[wav], headers={"content-type": "audio/wav"})),
    )

    url = action_tools._normalize_audio_url(SIGNED_URL)
    assert url == SIGNED_URL
    assert await action_tools._fetch_audio(url) == (wav, "audio/wav")


# --- transcription ---------------------------------------------------------


async def test_transcribe_forwards_bytes_with_the_intent_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        seen["url"] = url
        return MP3, "audio/mpeg"

    async def fake_post(
        path: str,
        payload: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> SpekoRawResponse:
        seen.update(path=path, payload=payload, content_type=content_type, headers=extra_headers)
        return SpekoRawResponse(
            content=(
                b'event: meta\ndata: {"provider": "assemblyai", "model": "universal"}\n\n'
                b'event: transcript\ndata: {"text": "Your table", "isFinal": true}\n\n'
                b'event: done\ndata: {"text": "Your table is ready.", "confidence": 0.97}\n\n'
            ),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio(
        "https://storage.example.com/rec.mp3", language="es-MX", keywords=["Speko"]
    )

    assert seen["url"] == "https://storage.example.com/rec.mp3"
    assert seen["path"] == "/v1/transcribe"
    assert seen["payload"] == MP3
    assert seen["content_type"] == "audio/mpeg"
    assert json.loads(seen["headers"]["X-Speko-Intent"]) == {"language": "es-MX"}
    assert json.loads(seen["headers"]["X-Speko-Stt-Options"]) == {"keywords": ["Speko"]}
    # `done.text` only -- not the incremental final appended to it as well.
    assert out.structured_content == {"text": "Your table is ready.", "language": "es-MX"}


async def test_transcribe_surfaces_a_truncated_transcript_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SERVER-24: a Gemini transcript that stopped early must not read as complete."""

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=(
                b'event: done\ndata: {"text": "Your table is", "provider": "gemini", '
                b'"model": "gemini-3.5-transcribe", "warnings": [{"kind": "transcript_truncated", '
                b'"provider": "gemini", "model": "gemini-3.5-transcribe"}, '
                b'"junk", {"kind": 7}]}\n\n'
            ),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio("https://storage.example.com/rec.mp3", language="en")

    assert out.structured_content["text"] == "Your table is"
    # Malformed entries are dropped; the real warning keeps only its string fields.
    assert out.structured_content["warnings"] == [
        {"kind": "transcript_truncated", "provider": "gemini", "model": "gemini-3.5-transcribe"}
    ]
    assert out.structured_content["message"].startswith(
        "The provider cut the transcript short; speech after the cut is missing."
    )
    assert "transcribe the audio after the cut" in out.structured_content["message"]
    # The text block is the rendered payload, so a text-only host sees the cut too,
    # and it sees it FIRST: the renderer truncates long payloads from the end.
    rendered = json.loads(out.content[0].text)
    assert list(rendered)[:2] == ["warnings", "message"]
    assert rendered["warnings"][0]["kind"] == "transcript_truncated"
    assert rendered["message"] == out.structured_content["message"]


async def test_transcribe_keeps_the_servers_warning_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`param_dropped` carries a readable `message`; the host should see it."""
    sentence = "diarization was dropped for soniox/stt-async-v4: unsupported"

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        warning = {
            "kind": "param_dropped",
            "provider": "soniox",
            "model": "stt-async-v4",
            "param": "diarization",
            "reason": "unsupported",
            "message": sentence,
        }
        done = {"text": "Hello there.", "warnings": [warning]}
        return SpekoRawResponse(
            content=f"event: done\ndata: {json.dumps(done)}\n\n".encode(),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio("https://storage.example.com/rec.mp3", language="en")

    assert out.structured_content["warnings"][0]["message"] == sentence
    # Not a truncation, so the payload-level note stays unset.
    assert "message" not in out.structured_content


async def test_transcribe_omits_warnings_when_the_list_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=b'event: done\ndata: {"text": "Your table is ready.", "warnings": []}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio("https://storage.example.com/rec.mp3", language="en")

    assert out.structured_content == {"text": "Your table is ready.", "language": "en"}


async def test_transcribe_rejects_a_missing_done_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incremental text cannot prove that the backend completed the recording."""

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=b'event: transcript\ndata: {"text": "partial", "isFinal": true}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://cdn.example.com/recording.mp3")

    assert str(error.value) == INCOMPLETE_MESSAGE


async def test_transcribe_http_503_says_split_the_audio_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 used to escape raw; one org resent the same long file 14 times."""

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            503, "All providers failed", trace_id="req-1", code="ALL_PROVIDERS_FAILED"
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://cdn.example.com/long.m4a")

    message = str(error.value)
    assert "Speko API returned 503" in message
    assert "trace_id=req-1" in message
    assert action_tools.TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP in message
    assert "Retry the Speko MCP request" not in message


async def test_synthesize_all_providers_failed_says_route_around_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One org resent a Munsit-pinned request 48 times in 13 minutes on "Retry"."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            503, "All providers failed: munsit 429", trace_id="req-2", code="ALL_PROVIDERS_FAILED"
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError) as error:
        await action_tools.synthesize_speech(
            {
                "text": "hi",
                "intent": {"language": "ar"},
                "constraints": {"allowedProviders": {"tts": ["munsit"]}},
            }
        )

    message = str(error.value)
    assert "Speko API returned 503" in message
    assert "trace_id=req-2" in message
    assert action_tools.SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP in message
    assert "constraints.allowedProviders.tts" in message
    assert "Retry the Speko MCP request" not in message
    # ElevenLabs on Speko's key needs a top-up, so a free workspace would only
    # trade this refusal for PROVIDER_REQUIRES_TOP_UP.
    for step in (
        action_tools.SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP,
        action_tools.SYNTHESIZE_PROVIDER_TIMEOUT_NEXT_STEP,
    ):
        assert "elevenlabs" not in step


async def test_synthesize_rejected_own_key_points_at_provider_keys_not_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A customer rotated three keys on Gateway -> BYOK, which synthesize never reads."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            422,
            "All providers failed (1 attempted): Your ElevenLabs key was rejected (401). "
            "Check the key and its credit, then replace it with PUT /v1/providers or remove "
            "it with DELETE /v1/providers/elevenlabs. Provider keys are saved with PUT "
            "/v1/providers; a key saved on Gateway → BYOK serves the Router only.",
            trace_id="req-3",
            code="ALL_PROVIDERS_FAILED",
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError) as error:
        await action_tools.synthesize_speech(
            {"text": "hola", "voice": "21m00Tcm4TlvDq8ikWAM", "intent": {"language": "es"}}
        )

    message = str(error.value)
    assert "Your ElevenLabs key was rejected (401)" in message
    assert action_tools.BYOK_KEY_REJECTED_NEXT_STEP in message
    assert action_tools.SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP not in message
    assert "gateway.provider_credentials keys serve the Router only" in message


async def test_synthesize_managed_key_failure_with_curated_hint_is_not_byok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tkt_00e74cb6b0564b80: the curated hint quotes a rejected-key line as an example."""

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        raise http_client.SpekoApiError(
            503,
            "All providers failed (1 attempted): The provider is temporarily unavailable. "
            "Read the per-provider reasons in the message. A line such as `Your ElevenLabs "
            "key was rejected (401)` means the provider refused your own key saved with "
            "`PUT /v1/providers`: replace it there, or remove it with `DELETE "
            "/v1/providers/:provider` to use Speko's key.",
            trace_id="req-4",
            code="ALL_PROVIDERS_FAILED",
        )

    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)

    with pytest.raises(ToolError) as error:
        await action_tools.synthesize_speech(
            {"text": "bonjour", "voice": "Fenrir", "intent": {"language": "fr-FR"}}
        )

    message = str(error.value)
    assert action_tools.BYOK_KEY_REJECTED_NEXT_STEP not in message
    assert action_tools.SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP in message


# --- expired Speko links ---------------------------------------------------

GCS_EXPIRED_V4 = (
    b"<?xml version='1.0' encoding='UTF-8'?><Error><Code>ExpiredToken</Code>"
    b"<Message>Invalid argument.</Message><Details>The provided token has expired. "
    b"Request signature expired at: 2026-11-20T10:00:00+00:00</Details></Error>"
)
GCS_EXPIRED_V2 = (
    b"<?xml version='1.0' encoding='UTF-8'?><Error><Code>AccessDenied</Code>"
    b"<Message>Access denied.</Message><Details>Request has expired: 1763632800"
    b"</Details></Error>"
)
GCS_ACCESS_DENIED = (
    b"<?xml version='1.0' encoding='UTF-8'?><Error><Code>AccessDenied</Code>"
    b"<Message>Access denied.</Message><Details>Anonymous caller does not have "
    b"storage.objects.get access.</Details></Error>"
)
GCS_URL = "https://storage.googleapis.com/speko-media/synth/abc.wav?X-Goog-Signature=x"


async def _fetch_gcs_error(monkeypatch: pytest.MonkeyPatch, status: int, body: bytes) -> str:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(
                status_code=status,
                headers={"content-type": "application/xml"},
                chunks=[body[:40], body[40:]],
            )
        ),
    )
    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(GCS_URL)
    return str(error.value)


@pytest.mark.parametrize(("status", "body"), [(400, GCS_EXPIRED_V4), (403, GCS_EXPIRED_V2)])
async def test_an_expired_speko_link_names_the_tools_that_re_sign_it(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> None:
    """About 380 a week, when synthesis links lasted 15 minutes; recording links last 300 s."""
    _force_deployment_profile(monkeypatch, None)
    message = await _fetch_gcs_error(monkeypatch, status, body)
    assert "has expired" in message
    assert "audio.synthesis.get" in message
    assert "sessions.recording.get or calls.recording.get" in message
    assert "without a sign-in" not in message


async def test_an_expired_link_names_only_the_tools_the_profile_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replit serves calls.recording.get but not sessions.recording.get."""
    _force_deployment_profile(monkeypatch, "replit")
    message = await _fetch_gcs_error(monkeypatch, 400, GCS_EXPIRED_V4)
    assert "audio.synthesis.get" in message
    assert "calls.recording.get" in message
    assert "sessions.recording.get" not in message


async def test_other_cloud_storage_refusals_keep_the_sign_in_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = await _fetch_gcs_error(monkeypatch, 403, GCS_ACCESS_DENIED)
    assert message == (
        "The link answered HTTP 403 from storage.googleapis.com. "
        "Send a link that downloads the audio directly without a sign-in."
    )


GCS_SIGNATURE_MISMATCH = (
    b"<?xml version='1.0' encoding='UTF-8'?><Error><Code>SignatureDoesNotMatch</Code>"
    b"<Message>Access denied.</Message><Details>The request signature we calculated "
    b"does not match the signature you provided.</Details></Error>"
)


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (403, GCS_ACCESS_DENIED, "http_403 storage_code=AccessDenied"),
        (403, GCS_SIGNATURE_MISMATCH, "http_403 storage_code=SignatureDoesNotMatch"),
        (404, b"<Error><Code>NoSuchKey</Code></Error>", "http_404 storage_code=NoSuchKey"),
        (403, b"Forbidden", "http_403"),
        (400, GCS_EXPIRED_V4, "expired_signed_link storage_code=ExpiredToken"),
        (403, GCS_EXPIRED_V2, "expired_signed_link storage_code=AccessDenied"),
    ],
)
async def test_cloud_storage_refusal_logs_its_error_code_and_host_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: bytes,
    reason: str,
) -> None:
    """41 failures in 48 h said only "HTTP 403 from storage.googleapis.com"."""
    with caplog.at_level(logging.WARNING, logger=action_tools.__name__):
        await _fetch_gcs_error(monkeypatch, status, body)
    lines = [record.getMessage() for record in caplog.records]
    assert lines == [f"audio.transcribe rejected storage.googleapis.com: {reason}"]
    # Never the signed URL, its path or its query string.
    assert "X-Goog-Signature" not in lines[0]
    assert "speko-media" not in lines[0]


# --- SSE semantics ---------------------------------------------------------


def test_done_text_wins_over_the_incremental_finals() -> None:
    """The route sends finals AND an assembled `done.text`; using both duplicates it."""
    stream = (
        'event: transcript\ndata: {"text": "Your table", "isFinal": true}\n\n'
        'event: transcript\ndata: {"text": "is ready.", "isFinal": true}\n\n'
        'event: done\ndata: {"text": "Your table is ready."}\n\n'
    )
    assert action_tools._transcript_from_sse(stream) == "Your table is ready."


def test_finals_are_the_fallback_when_no_done_frame_arrives() -> None:
    stream = (
        'event: transcript\ndata: {"text": "Your table", "isFinal": true}\n\n'
        'event: transcript\ndata: {"text": "is rea", "isFinal": false}\n\n'
        'event: transcript\ndata: {"text": "is ready.", "isFinal": true}\n\n'
    )
    assert action_tools._transcript_from_sse(stream) == "Your table is ready."


def test_an_error_frame_raises_even_though_the_status_was_200() -> None:
    """An SSE `error` frame arrives with HTTP 200; swallowing it reads as silence."""
    stream = (
        'event: meta\ndata: {"provider": "assemblyai"}\n\n'
        'event: error\ndata: {"error": "provider_unavailable", "code": "upstream"}\n\n'
    )
    with pytest.raises(ToolError, match="Transcription failed"):
        action_tools._transcript_from_sse(stream)


def test_meta_frame_contributes_no_text() -> None:
    stream = 'event: meta\ndata: {"provider": "deepgram", "model": "nova-3"}\n\n'
    assert action_tools._transcript_from_sse(stream) == ""


def test_malformed_and_empty_frames_are_skipped() -> None:
    stream = (
        "event: transcript\ndata: not-json\n\n"
        "event: transcript\n\n"
        'event: transcript\ndata: {"text": "hello", "isFinal": true}\n\n'
        "data: [DONE]\n\n"
    )
    assert action_tools._transcript_from_sse(stream) == "hello"


def test_empty_stream_yields_empty_transcript() -> None:
    assert action_tools._transcript_from_sse("") == ""


# --- fetching the audio is not an SSRF primitive ---------------------------


WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


def _router_response(words: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "text": "Your table is ready.",
        "segments": [{"text": "Your table is ready.", "start_ms": 0, "end_ms": 1400}],
        "route": {
            "provider": "gemini",
            "model": "gemini-3.5-transcribe",
            "region": "us-east-1",
            "attempt_id": "ratt_1",
        },
        "usage": {"duration_ms": 1400},
    }
    if words:
        payload["words"] = [
            {"text": "Your", "start_ms": 0, "end_ms": 300},
            {"text": "table", "start_ms": 320, "end_ms": 700},
        ]
    return payload


async def test_transcribe_prefers_the_router_for_wav_with_an_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def fake_router(
        audio: bytes,
        *,
        request_payload: dict[str, Any],
        token: str,
        content_type: str = "audio/wav",
    ) -> dict[str, Any]:
        seen.update(audio=audio, request=request_payload, token=token)
        return _router_response()

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the Platform endpoint must not be reached")

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", fake_router)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", unreachable)

    out = await action_tools.transcribe_audio(
        "https://storage.example.com/rec.wav",
        language="uz",
        keywords=["Speko"],
        word_timestamps=True,
    )

    assert seen["audio"] == WAV
    assert seen["token"] == "sk_live_test"
    # Automatic routing, not a pin: the Router filters candidates on the
    # capability itself and lands on a model that can answer.
    assert seen["request"]["routing"] == {"mode": "auto", "objective": "balanced"}
    assert seen["request"]["language"] == "uz"
    assert seen["request"]["options"] == {"keywords": ["Speko"], "word_timestamps": True}
    assert out.structured_content == {
        "text": "Your table is ready.",
        "language": "uz",
        "provider": "gemini",
        "model": "gemini-3.5-transcribe",
        "words": [
            {"text": "Your", "start_ms": 0, "end_ms": 300},
            {"text": "table", "start_ms": 320, "end_ms": 700},
        ],
    }


async def test_transcribe_stays_on_platform_for_a_container_the_router_cannot_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call recording is Ogg/Opus and the Router answers 415 for it."""
    seen: dict[str, Any] = {}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a non-WAV upload must never reach the Router")

    async def fake_post(
        path: str,
        payload: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> SpekoRawResponse:
        seen.update(path=path, content_type=content_type)
        return SpekoRawResponse(
            content=b'event: done\ndata: {"text": "Your table is ready."}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", unreachable)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio("https://storage.example.com/rec.mp3")

    assert seen["path"] == "/v1/transcribe"
    assert seen["content_type"] == "audio/mpeg"
    assert out.structured_content["text"] == "Your table is ready."


async def test_transcribe_stays_on_platform_without_a_speko_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OAuth-delegated session holds no credential the Router accepts."""
    called: dict[str, Any] = {}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a session without an API key must not reach the Router")

    async def fake_post(
        path: str,
        payload: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> SpekoRawResponse:
        called["path"] = path
        return SpekoRawResponse(
            content=b'event: done\ndata: {"text": "ok"}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_router_transcription", unreachable)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    await action_tools.transcribe_audio("https://storage.example.com/rec.wav")

    assert called["path"] == "/v1/transcribe"


@pytest.mark.parametrize(
    ("code", "falls_back"),
    [
        ("unsupported_media", True),
        ("capability_unsupported", True),
        ("authentication_failed", True),
        ("provider_error", False),
        ("request_timeout", False),
    ],
)
async def test_router_refusals_fall_back_only_when_platform_can_serve_them(
    monkeypatch: pytest.MonkeyPatch, code: str, falls_back: bool
) -> None:
    """A provider failure is a real failure — retrying it bills the audio twice."""

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def failing_router(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise http_client.SpekoApiError(400, f"{code}: refused", code=code)

    async def fake_post(
        path: str,
        payload: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=b'event: done\ndata: {"text": "fallback"}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", failing_router)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    if falls_back:
        out = await action_tools.transcribe_audio("https://storage.example.com/rec.wav")
        assert out.structured_content["text"] == "fallback"
    else:
        with pytest.raises(ToolError) as error:
            await action_tools.transcribe_audio("https://storage.example.com/rec.wav")
        assert isinstance(error.value.__cause__, http_client.SpekoApiError)
        assert "next_step=" in str(error.value)


async def test_platform_word_timestamps_pin_the_capable_model_and_arrive_in_ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unpinned, Platform answers 422: it demotes rather than selects."""
    seen: dict[str, Any] = {}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(
        path: str,
        payload: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> SpekoRawResponse:
        seen["headers"] = extra_headers
        return SpekoRawResponse(
            content=(
                b'event: done\ndata: {"text": "Salom dunyo", "provider": "gemini", '
                b'"model": "gemini-3.5-transcribe", "words": ['
                b'{"text": "Salom", "start": 0.12, "end": 0.48}, '
                b'{"text": "dunyo", "start": 0.51, "end": 1}]}\n\n'
            ),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio(
        "https://storage.example.com/rec.mp3", language="uz", word_timestamps=True
    )

    assert json.loads(seen["headers"]["X-Speko-Stt-Options"]) == {"wordTimestamps": True}
    assert json.loads(seen["headers"]["X-Speko-Constraints"]) == {
        "allowedProviders": {"stt": ["gemini:gemini-3.5-transcribe"]}
    }
    assert out.structured_content["words"] == [
        {"text": "Salom", "start_ms": 120, "end_ms": 480},
        {"text": "dunyo", "start_ms": 510, "end_ms": 1000},
    ]
    assert out.structured_content["provider"] == "gemini"


async def test_transcribe_refuses_non_https_urls() -> None:
    for url in ("http://example.com/a.mp3", "file:///etc/passwd", "s3://bucket/a.mp3"):
        with pytest.raises(ToolError, match="https"):
            await action_tools.transcribe_audio(url)


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",  # cloud metadata -- the service account token
        "127.0.0.1",  # loopback
        "10.0.0.5",  # private
        "192.168.1.10",  # private
        "::1",  # loopback, v6
    ],
)
async def test_urls_resolving_to_non_public_addresses_are_refused(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """https alone proves nothing -- a public name can resolve anywhere."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET

    def fake_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))]

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(ToolError, match="non-public address"):
        await action_tools.transcribe_audio("https://evil.example.com/a.mp3")


async def test_a_redirect_to_a_private_address_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dangerous hop is the second one, so every hop is validated."""
    resolutions = iter(
        [
            [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))],
            [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("169.254.169.254", 443),
                )
            ],
        ]
    )
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", lambda *a, **k: next(resolutions))
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(
                status_code=302,
                headers={"location": "https://metadata.example.com/token"},
            )
        ),
    )

    with pytest.raises(ToolError, match="non-public address"):
        await action_tools._fetch_audio("https://cdn.example.com/rec.mp3")


async def test_an_oversized_body_is_refused_before_it_is_buffered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming with a cap: a huge URL must not OOM the process serving every tool."""
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    chunk = b"\x00" * (1024 * 1024)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(chunks=[chunk] * 30)),
    )

    with pytest.raises(ToolError, match="exceeds the 25 MB limit"):
        await action_tools._fetch_audio("https://cdn.example.com/big.wav")


async def test_an_empty_body_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx, "AsyncClient", _client_returning(_FakeStream(chunks=[]))
    )

    with pytest.raises(ToolError, match="is empty"):
        await action_tools._fetch_audio("https://cdn.example.com/silence.wav")


async def test_a_public_url_is_fetched_with_its_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(chunks=[MP3[:4], MP3[4:]], headers={"content-type": "audio/mpeg"})
        ),
    )

    assert await action_tools._fetch_audio("https://cdn.example.com/rec.mp3") == (MP3, "audio/mpeg")


# --- the connector surface omits synthesis ---------------------------------


async def test_connector_profile_hides_synthesis_but_keeps_transcription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, CONNECTOR_PROFILE)
    names = [tool.name for tool in await create_server().list_tools()]
    assert "audio.synthesize" not in names
    assert "audio.transcribe" in names


async def test_connector_profile_refuses_to_call_synthesis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hidden must also mean uncallable, or the filter is cosmetic."""
    _force_deployment_profile(monkeypatch, CONNECTOR_PROFILE)
    with pytest.raises(NotFoundError, match="Unknown tool"):
        await create_server().call_tool(
            "audio.synthesize", {"body": {"text": "hi", "intent": {"language": "en"}}}
        )


async def test_studio_stays_off_connector_and_builder_even_with_every_profile_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "studio.test.generate"
    entries = action_entries()
    studio = {**entries[0], "id": name, "profiles": ["default", *profiles.KNOWN_PROFILES]}
    control = {**studio, "id": "example.test.generate"}
    monkeypatch.setitem(action_manifest(), "actions", [*entries, studio, control])

    # Build the import-time profile sets in isolation and install that middleware on the server.
    spec = profiles.__spec__
    assert spec and spec.loader
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    monkeypatch.setattr(policy, "session_has_studio", profiles.session_has_studio)
    monkeypatch.setattr(server, "ToolProfileMiddleware", policy.ToolProfileMiddleware)

    for profile in (CONNECTOR_PROFILE, profiles.BUILDER_PROFILE):
        _force_deployment_profile(monkeypatch, profile)
        mcp = create_server()
        names = {tool.name for tool in await mcp.list_tools()}
        assert control["id"] in names, "the server must see the added manifest entries"
        assert name not in names
        assert not policy.profile_serves_tool(name, profile)
        with pytest.raises(NotFoundError, match="Unknown tool"):
            await mcp.call_tool(name, {})

    _force_deployment_profile(monkeypatch, profiles.CUSTOMER_PROFILE)
    assert name in {tool.name for tool in await create_server().list_tools()}


async def test_default_profile_still_exposes_synthesis(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exclusion is scoped to the published listing, not to every client."""
    _force_deployment_profile(monkeypatch, None)
    names = [tool.name for tool in await create_server().list_tools()]
    assert "audio.synthesize" in names


def test_the_exclusion_set_names_only_real_tools() -> None:
    """A typo here would silently exclude nothing."""
    known = set(action_tools.ACTION_TOOL_NAMES) | {entry["id"] for entry in action_entries()}
    assert CONNECTOR_EXCLUDED_TOOL_NAMES <= known


async def test_dns_rebinding_is_caught_at_the_connected_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-validation resolves public, the connection lands private: refuse anyway.

    This is the check-then-use gap. The body must never be read, let alone
    forwarded to the transcription API.
    """
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    body = b"a-service-account-token"
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(chunks=[body], peer="169.254.169.254")),
    )

    with pytest.raises(ToolError, match="non-public address"):
        await action_tools._fetch_audio("https://rebind.example.com/a.mp3")


async def test_a_missing_network_stream_does_not_break_the_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No live socket to inspect must not become a hard failure."""
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(chunks=[MP3], headers={"content-type": "audio/mpeg"}, peer=None)
        ),
    )

    assert await action_tools._fetch_audio("https://cdn.example.com/rec.mp3") == (MP3, "audio/mpeg")


# --- share links and document responses ------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://drive.google.com/file/d/Abc_123-xyz/view?usp=sharing",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz/edit",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz/preview",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/open?id=Abc_123-xyz",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/uc?id=Abc_123-xyz",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/uc?id=Abc_123-xyz&export=view",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://docs.google.com/uc?id=Abc_123-xyz",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz/view?resourcekey=0-access_key&usp=sharing",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&resourcekey=0-access_key",
        ),
        (
            "https://drive.google.com/open?resourcekey=0-access_key&id=Abc_123-xyz",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&resourcekey=0-access_key",
        ),
        (
            "https://drive.google.com/uc?id=Abc_123-xyz&resourcekey=0-access_key",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&resourcekey=0-access_key",
        ),
        (
            "https://docs.google.com/uc?id=Abc_123-xyz&resourcekey=0-access_key",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&resourcekey=0-access_key",
        ),
        (
            "https://www.dropbox.com/s/abc/recording.mp3?dl=0",
            "https://www.dropbox.com/s/abc/recording.mp3?dl=1",
        ),
        (
            "https://dropbox.com/scl/fi/abc/recording.wav?rlkey=access_key&dl=0",
            "https://dropbox.com/scl/fi/abc/recording.wav?rlkey=access_key&dl=1",
        ),
        (
            "https://www.dropbox.com/scl/fi/abc/recording.wav?rlkey=access_key",
            "https://www.dropbox.com/scl/fi/abc/recording.wav?rlkey=access_key&dl=1",
        ),
        (
            "https://dropbox.com/s/abc/recording.mp3",
            "https://dropbox.com/s/abc/recording.mp3?dl=1",
        ),
        (
            "https://www.dropbox.com/s/abc/recording.mp3?rlkey=access_key&empty=&tag=a&tag=b&dl=0",
            "https://www.dropbox.com/s/abc/recording.mp3?rlkey=access_key&empty=&tag=a&tag=b&dl=1",
        ),
        (
            "https://dl.dropboxusercontent.com/s/abc/recording.mp3?dl=0",
            "https://dl.dropboxusercontent.com/s/abc/recording.mp3?dl=0",
        ),
        (
            "https://cdn.example.com/recording.mp3?signature=secret",
            "https://cdn.example.com/recording.mp3?signature=secret",
        ),
        (
            "https://drive.google.com.attacker.example/file/d/abc/view",
            "https://drive.google.com.attacker.example/file/d/abc/view",
        ),
        (
            "https://dropbox.com.attacker.example/s/abc/recording.mp3?dl=0",
            "https://dropbox.com.attacker.example/s/abc/recording.mp3?dl=0",
        ),
        (
            "https://drive.google.com/file/d/not.a.file.id/view",
            "https://drive.google.com/file/d/not.a.file.id/view",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz?resourcekey=key",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&resourcekey=key",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz/view/",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/file/d/Abc_123-xyz/",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz",
        ),
        (
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&confirm=t&uuid=token",
            "https://drive.google.com/uc?export=download&id=Abc_123-xyz&confirm=t&uuid=token",
        ),
        ("https://drive.google.com/open?id=", "https://drive.google.com/open?id="),
        (
            "https://drive.google.com/file/d/abc/view;extra",
            "https://drive.google.com/file/d/abc/view;extra",
        ),
        ("https://drive.google.com/uc;extra?id=abc", "https://drive.google.com/uc;extra?id=abc"),
        (
            "https://drive.google.com/file/d/abc/view\n",
            "https://drive.google.com/file/d/abc/view\n",
        ),
        (
            "https://drive.google.com\t/file/d/abc/view",
            "https://drive.google.com\t/file/d/abc/view",
        ),
        ("https://[broken", "https://[broken"),
        ("not a URL", "not a URL"),
        ("", ""),
    ],
)
def test_normalize_audio_share_urls(url: str, expected: str) -> None:
    assert action_tools._normalize_audio_url(url) == expected


@pytest.mark.parametrize(
    ("url", "message"),
    [
        *[
            (
                f"https://docs.google.com/{kind}/d/file_id/edit?usp=sharing",
                "That link is a Google Docs document, not an audio file. "
                "Send the link of the audio file itself.",
            )
            for kind in ("document", "spreadsheets", "presentation")
        ],
        *[
            (
                url,
                "That link is a folder. Send the link of one audio file inside it.",
            )
            for url in (
                "https://drive.google.com/drive/folders/folder_id?usp=sharing",
                "https://dropbox.com/sh/folder_id/access_key?dl=0",
                "https://www.dropbox.com/sh/folder_id/access_key?dl=0",
                "https://dropbox.com/scl/fo/folder_id?rlkey=access_key&dl=0",
                "https://www.dropbox.com/scl/fo/folder_id?rlkey=access_key&dl=0",
            )
        ],
    ],
)
async def test_non_audio_share_links_are_rejected_before_fetch(
    monkeypatch: pytest.MonkeyPatch, url: str, message: str
) -> None:
    clients: list[dict[str, Any]] = []

    def unreachable_client(**kwargs: Any) -> Any:
        clients.append(kwargs)
        raise AssertionError("a document or folder must not create an HTTP client")

    monkeypatch.setattr(action_tools.httpx, "AsyncClient", unreachable_client)

    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio(url)

    assert str(error.value) == message
    assert clients == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://drive.google.com/file/d/abc/view?resourcekey=access_key",
            "https://drive.google.com/uc?export=download&id=abc&resourcekey=access_key",
        ),
        (
            "https://www.dropbox.com/scl/fi/abc/recording.mp3?rlkey=access_key&dl=0",
            "https://www.dropbox.com/scl/fi/abc/recording.mp3?rlkey=access_key&dl=1",
        ),
    ],
)
async def test_transcribe_fetches_the_normalized_audio_url(
    monkeypatch: pytest.MonkeyPatch, url: str, expected: str
) -> None:
    fetched: list[str] = []

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        fetched.append(url)
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=b'event: done\ndata: {"text": "hello"}\n\n',
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio(url)

    assert fetched == [expected]
    assert out.structured_content == {"text": "hello", "language": "en"}


async def test_google_sign_in_redirect_chain_returns_drive_guidance(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    requested: list[str] = []
    resolved: list[str] = []
    options: list[dict[str, Any]] = []
    redirects = [
        "https://drive.google.com/uc?export=download&id=private_file&resourcekey=access_key",
        "https://drive.usercontent.google.com/download?id=private_file&token=secret",
        "https://accounts.google.com/ServiceLogin?continue=secret",
        "https://accounts.google.com/v3/signin/identifier?continue=secret",
    ]

    def fake_getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        resolved.append(host)
        return _public_getaddrinfo()

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a sign-in page must not reach transcription")

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            [
                _FakeStream(status_code=303, headers={"location": redirects[1]}),
                _FakeStream(status_code=302, headers={"location": redirects[2]}),
                _FakeStream(status_code=302, headers={"location": redirects[3]}),
                _FakeStream(
                    headers={"content-type": "text/html; charset=utf-8"},
                    chunks=[b"<!doctype html><html>Sign in to Google</html>"],
                ),
            ],
            requested=requested,
            client_options=options,
        ),
    )
    monkeypatch.setattr(http_client, "post_speko_api_bytes", unreachable)
    monkeypatch.setattr(http_client, "post_router_transcription", unreachable)

    with caplog.at_level(logging.WARNING, logger=action_tools.__name__):
        with pytest.raises(ToolError) as error:
            await action_tools.transcribe_audio(
                "https://drive.google.com/file/d/private_file/view?resourcekey=access_key"
            )

    assert str(error.value) == DRIVE_MESSAGE
    assert requested == redirects
    assert resolved == [
        "drive.google.com",
        "drive.usercontent.google.com",
        "accounts.google.com",
        "accounts.google.com",
    ]
    assert options == [{"timeout": 60.0, "follow_redirects": False}]
    assert [record.getMessage() for record in caplog.records] == [
        "audio.transcribe rejected accounts.google.com: document:text/html"
    ]


@pytest.mark.parametrize(
    ("content_type", "body", "kind", "reason"),
    [
        (" Text/HTML ; charset=secret", b"page", "html", "document:text/html"),
        ("application/xhtml+xml", b"page", "html", "document:application/xhtml+xml"),
        ("application/json", b"page", "json", "document:application/json"),
        ("application/xml", b"page", "xml", "document:application/xml"),
        ("text/xml", b"page", "xml", "document:text/xml"),
        ("application/octet-stream", b"<!doctype html><html>", "html", "document:sniffed"),
        ("application/octet-stream", b'{"a": 1}', "json", "document:sniffed"),
        ("application/octet-stream", b'[{"a": 1}]', "json", "document:sniffed"),
        ("application/octet-stream", b"\xef\xbb\xbf \t\r\n<HTML>", "html", "document:sniffed"),
        ("audio/mpeg", b"<head><title>Sign in</title>", "html", "document:sniffed"),
        ("text/plain", b"<body>Sign in", "html", "document:sniffed"),
        ("application/octet-stream", b'<?XML version="1.0"?>', "xml", "document:sniffed"),
        ("application/octet-stream", b'<svg width="20">', "xml", "document:sniffed"),
        ("application/secret-header-value", b"<html>", "html", "document:sniffed"),
    ],
)
async def test_document_responses_are_refused_and_logged_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    content_type: str,
    body: bytes,
    kind: str,
    reason: str,
) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(headers={"content-type": content_type}, chunks=[body])),
    )

    with caplog.at_level(logging.WARNING, logger=action_tools.__name__):
        with pytest.raises(ToolError) as error:
            await action_tools._fetch_audio(
                "https://user:password@cdn.example.com/recording?signature=secret"
            )

    assert str(error.value) == _web_page_message("cdn.example.com", kind)
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", f"audio.transcribe rejected cdn.example.com: {reason}")
    ]


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("host", ["drive.google.com", "cdn.example.com"])
async def test_http_errors_report_only_the_host_and_status(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    host: str,
) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(status_code=status, chunks=[b"secret response body"])),
    )

    with caplog.at_level(logging.WARNING, logger=action_tools.__name__):
        with pytest.raises(ToolError) as error:
            await action_tools._fetch_audio(f"https://{host}/recording?signature=secret")

    expected = (
        DRIVE_MESSAGE
        if host == "drive.google.com"
        else (
            f"The link answered HTTP {status} from {host}. "
            "Send a link that downloads the audio directly without a sign-in."
        )
    )
    assert str(error.value) == expected
    assert [record.getMessage() for record in caplog.records] == [
        f"audio.transcribe rejected {host}: http_{status}"
    ]


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("accounts.google.com", True),
        ("drive.google.com", True),
        ("drive.usercontent.google.com", True),
        ("docs.google.com", True),
        ("other.google.com", True),
        ("download.googleusercontent.com", True),
        ("nested.download.googleusercontent.com", True),
        ("evilgoogle.com", False),
        ("evilgoogleusercontent.com", False),
        ("google.com.attacker.example", False),
        ("cdn.example.com", False),
        (None, False),
    ],
)
def test_google_host_matching_respects_domain_boundaries(host: str | None, expected: bool) -> None:
    assert action_tools._is_google_host(host) is expected


@pytest.mark.parametrize("host", ["evilgoogle.com", "evilgoogleusercontent.com"])
async def test_lookalike_google_hosts_receive_generic_guidance(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(headers={"content-type": "text/html"}, chunks=[b"<html>Sign in"])
        ),
    )

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(f"https://{host}/recording")

    assert str(error.value) == _web_page_message(host, "html")


@pytest.mark.parametrize("host", ["drive.google.com", "drive.usercontent.google.com"])
async def test_google_virus_confirmation_uses_direct_download_guidance(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    requested: list[str] = []
    body = (
        b"<!DOCTYPE html><html><title>Google Drive - Virus scan warning</title>"
        b"<p>Google Drive can't scan this file for viruses.</p>"
        b'<form id="download-form" action="https://drive.usercontent.google.com/download">'
        b'<input name="confirm" value="secret"><input type="submit" value="Download anyway">'
        b"</form></html>"
    )
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(headers={"content-type": "text/html"}, chunks=[body]),
            requested=requested,
        ),
    )

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(f"https://{host}/download?id=large_file")

    assert str(error.value) == _web_page_message(host, "html")
    assert requested == [f"https://{host}/download?id=large_file"]


@pytest.mark.parametrize(
    "body",
    [
        WAV,
        MP3,
        b"\xff\xfb\x90\x00mp3-frames",
        b"OggS\x00\x02opus-frames",
        b"fLaC\x00\x00flac-frames",
        b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00",
        b"\x1a\x45\xdf\xa3\x9f\x42\x86webm-frames",
        b"<A\x00\x00" + PCM,
        b"<html\x00\x00" + PCM,
        b"<svg\x00\x00" + PCM,
        b'{\xa0"\x00":' + PCM,
    ],
    ids=[
        "wav",
        "id3",
        "mp3-sync",
        "ogg",
        "flac",
        "m4a",
        "webm",
        "pcm-angle-bracket",
        "pcm-html-no-boundary",
        "pcm-svg-no-boundary",
        "pcm-json-latin1-whitespace",
    ],
)
async def test_octet_stream_audio_signatures_are_accepted(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(headers={"content-type": "application/octet-stream"}, chunks=[body])
        ),
    )

    assert await action_tools._fetch_audio("https://cdn.example.com/recording") == (
        body,
        "application/octet-stream",
    )


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/octet-stream", b"<"),
        ("application/octet-stream", b"{"),
        ("application/octet-stream", b"["),
        ("application/octet-stream", b"<A\x00\x00"),
        ("text/plain", MP3),
        ("text/custom", WAV),
        ("application/octet-stream", b'{"' + b"a" * 65 + b'": 1}'),
        ("application/octet-stream", b'{"line\nbreak": 1}'),
        ("application/octet-stream", b"<html\x00\x00" + PCM),
        ("application/octet-stream", b"<svg\x00\x00" + PCM),
        ("application/octet-stream", b'{\xa0"\x00":' + PCM),
        ("application/octet-stream", b"[1,true,null]"),
        ("application/octet-stream", b"<!--" + PCM),
        ("application/octet-stream", b"<!-- unterminated comment " + PCM),
        ("application/octet-stream", b"<!--" + b"x" * 70000 + b"--><html>"),
    ],
)
def test_document_detection_requires_a_matching_label_or_signature(
    content_type: str, body: bytes
) -> None:
    assert action_tools._looks_like_document(content_type, body) is False


@pytest.mark.parametrize(
    ("content_type", "body", "kind"),
    [
        ("application/problem+json", b'{"title": "Access denied"}', "json"),
        ("application/atom+xml", b"<feed/>", "xml"),
        ("application/octet-stream", b" " * 4096 + b"<html>Sign in</html>", "html"),
        ("application/octet-stream", b"\xef\xbb\xbf\r\n<!DOCTYPE html><html>", "html"),
        ("application/octet-stream", b"<html lang=en>", "html"),
        ("application/octet-stream", b"<HEAD>", "html"),
        ("application/octet-stream", b'<?xml version="1.0"?>', "xml"),
        ("application/octet-stream", b"<svg xmlns='x'>", "xml"),
        ("application/octet-stream", b'{"detail": "private"}', "json"),
        ("application/octet-stream", b'[ {"detail": "private"} ]', "json"),
        ("application/octet-stream", b'["Access denied"]', "json"),
        ("application/octet-stream", b'[ "one", "two" ]', "json"),
        ("application/octet-stream", b"<!-- gateway response --><!doctype html>", "html"),
        ("application/octet-stream", b"<!-- a -->\n<!-- b -->\n<html>", "html"),
        ("application/octet-stream", b"<!-- x --><?xml version='1.0'?>", "xml"),
        ("application/octet-stream", b"<!--" + b"x" * 5000 + b"--><html>", "html"),
        (
            "application/octet-stream",
            b"<!--" + b"x" * 3000 + b"-->\n<!--" + b"y" * 2000 + b"--><!doctype html>",
            "html",
        ),
    ],
)
def test_document_detection_names_the_kind(content_type: str, body: bytes, kind: str) -> None:
    assert action_tools._document_kind(content_type, body) == kind


async def test_gzip_document_is_decoded_by_httpx_before_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decoded body guard also catches compressed pages with an audio MIME label."""
    body = b"<!doctype html><html>Sign in</html>"
    real_client = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/octet-stream",
                "content-encoding": "gzip",
            },
            content=gzip.compress(body),
        )

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(action_tools.httpx, "AsyncClient", client)

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio("https://cdn.example.com/recording?signature=secret")

    assert str(error.value) == _web_page_message("cdn.example.com", "html")


# --- a completed backend response distinguishes silence from interruption ---


@pytest.mark.parametrize("text", ["", " \n\t "])
@pytest.mark.parametrize("metadata", [{}, {"provider": "modulate", "model": "velma"}])
async def test_platform_empty_transcript_has_explicit_no_speech_payload(
    monkeypatch: pytest.MonkeyPatch, text: str, metadata: dict[str, str]
) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        done = json.dumps({"text": text, **metadata})
        return SpekoRawResponse(
            content=(
                'event: transcript\ndata: {"text": "discarded partial", "isFinal": true}\n\n'
                f"event: done\ndata: {done}\n\n"
            ).encode(),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    out = await action_tools.transcribe_audio(
        "https://cdn.example.com/recording.mp3", language="uz"
    )

    assert out.structured_content == {
        "text": "",
        "language": "uz",
        "no_speech": True,
        "message": NO_SPEECH_MESSAGE,
        **metadata,
    }


@pytest.mark.parametrize(
    "stream",
    [
        b"",
        b'event: meta\ndata: {"provider": "modulate"}\n\n',
        b"event: done\ndata: {}\n\n",
        b'event: done\ndata: {"text": null}\n\n',
        b'event: done\ndata: {"text": 0}\n\n',
        b'event: done\ndata: {"text": false}\n\n',
        b'event: done\ndata: {"text": []}\n\n',
        b'event: done\ndata: {"text": {}}\n\n',
        b"event: done\ndata: not-json\n\n",
    ],
    ids=["empty", "meta-only", "missing-text", "null", "number", "bool", "list", "dict", "invalid"],
)
async def test_transcribe_rejects_an_incomplete_platform_response(
    monkeypatch: pytest.MonkeyPatch, stream: bytes
) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(content=stream, content_type="text/event-stream")

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)

    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://cdn.example.com/recording.mp3")

    assert str(error.value) == INCOMPLETE_MESSAGE


@pytest.mark.parametrize("text", ["", " \n\t "])
@pytest.mark.parametrize("metadata", [{}, {"provider": "modulate", "model": "velma"}])
async def test_router_empty_transcript_has_explicit_no_speech_payload(
    monkeypatch: pytest.MonkeyPatch, text: str, metadata: dict[str, str]
) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def fake_router(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"text": text, "route": metadata}

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", fake_router)

    out = await action_tools.transcribe_audio(
        "https://cdn.example.com/recording.wav", language="uz"
    )

    assert out.structured_content == {
        "text": "",
        "language": "uz",
        "no_speech": True,
        "message": NO_SPEECH_MESSAGE,
        **metadata,
    }


@pytest.mark.parametrize(
    "response",
    [{}, {"text": None}, {"text": 0}, {"text": False}, {"text": []}, {"text": {}}],
    ids=["missing", "null", "number", "bool", "list", "dict"],
)
async def test_transcribe_rejects_an_incomplete_router_response(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]
) -> None:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def fake_router(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return response

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an interrupted Router response must not retry on Platform")

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", fake_router)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", unreachable)

    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://cdn.example.com/recording.wav")

    assert str(error.value) == INCOMPLETE_MESSAGE


async def test_audio_url_description_explains_file_sharing_requirements() -> None:
    tool = next(
        tool for tool in await create_server().list_tools() if tool.name == "audio.transcribe"
    )

    assert tool.parameters["properties"]["audio_url"]["description"] == (
        "HTTPS URL of the audio file (mp3, wav, m4a, ogg, flac, webm; up to 25 MB) "
        "that downloads without a sign-in. Google Drive and Dropbox share links to a FILE "
        "are accepted and converted to direct downloads; in Drive the file must be shared "
        "as 'Anyone with the link'. Signed recording URLs from sessions.recording.get "
        "and calls.recording.get work directly."
    )
    assert "virus" in tool.description.lower()
    assert "confirmation" in tool.description.lower()


# --- credentials stay out of fetch errors and logs -------------------------


@pytest.mark.parametrize("address", ["93.184.216.34", "169.254.169.254"])
def test_fetchable_uses_httpx_idna_host_for_dns(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """DNS must check the same IDNA name that httpx later connects to."""
    resolved: list[str] = []

    def fake_getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        resolved.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))]

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", fake_getaddrinfo)
    url = "https://faß.example/recording?signature=secret"

    if address == "169.254.169.254":
        with pytest.raises(ToolError, match="non-public address"):
            action_tools._assert_fetchable(url)
    else:
        action_tools._assert_fetchable(url)

    assert resolved == ["xn--fa-hia.example"]


def test_invalid_idna_hosts_raise_a_redacted_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreachable_lookup(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an invalid IDNA host must not reach DNS")

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", unreachable_lookup)

    with pytest.raises(ToolError) as error:
        action_tools._assert_fetchable("https://xn--a.example/a?signature=secret")

    assert "audio_url" in str(error.value)
    assert "signature=secret" not in str(error.value)
    assert "https://xn--a.example" not in str(error.value)


async def test_the_normalized_url_still_passes_through_the_ssrf_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[str] = []
    checked: list[str] = []
    assert_fetchable = action_tools._assert_fetchable

    def record_check(url: str) -> None:
        checked.append(url)
        assert_fetchable(url)

    def private_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("169.254.169.254", 443))
        ]

    monkeypatch.setattr(action_tools, "_assert_fetchable", record_check)
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", private_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(_FakeStream(chunks=[MP3]), requested=requested),
    )

    with pytest.raises(ToolError, match="non-public address"):
        await action_tools.transcribe_audio(
            "https://drive.google.com/file/d/private_file/view?resourcekey=access_key"
        )

    assert checked == [
        "https://drive.google.com/uc?export=download&id=private_file&resourcekey=access_key"
    ]
    assert requested == []


@pytest.mark.parametrize("address", ["169.254.169.254", "not-an-ip?signature=secret"])
@pytest.mark.parametrize("source", ["audio_url", "the address audio_url connected to"])
def test_public_address_errors_do_not_expose_resolved_addresses(address: str, source: str) -> None:
    with pytest.raises(ToolError) as error:
        action_tools._assert_public_address(address, source=source)

    assert str(error.value) == (
        "audio_url resolves to a non-public address. Pass a publicly reachable HTTPS URL, "
        "such as a signed recording URL."
    )


def test_dns_errors_do_not_expose_resolver_details(monkeypatch: pytest.MonkeyPatch) -> None:
    def failed_lookup(*args: Any, **kwargs: Any) -> list[Any]:
        raise OSError("resolver-secret: https://user:password@example.com/?signature=secret")

    monkeypatch.setattr(action_tools.socket, "getaddrinfo", failed_lookup)

    with pytest.raises(ToolError) as error:
        action_tools._assert_fetchable("https://cdn.example.com/recording?signature=secret")

    assert str(error.value) == "Unable to resolve the host of audio_url."
    assert "resolver-secret" not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("failure", ["missing-location", "oversized", "empty"])
async def test_fetch_body_and_redirect_errors_report_only_the_host(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    responses = {
        "missing-location": _FakeStream(status_code=302),
        "oversized": _FakeStream(chunks=[b"\x00" * (1024 * 1024)] * 26),
        "empty": _FakeStream(),
    }
    messages = {
        "missing-location": "cdn.example.com redirected without a Location header.",
        "oversized": "Audio at cdn.example.com exceeds the 25 MB limit.",
        "empty": "Audio at cdn.example.com is empty.",
    }
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(action_tools.httpx, "AsyncClient", _client_returning(responses[failure]))

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(
            "https://user:password@cdn.example.com/recording?signature=secret"
        )

    assert str(error.value) == messages[failure]


async def test_fetch_network_errors_do_not_expose_signed_urls(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://user:password@cdn.example.com/recording?signature=secret"
    fake_client = _client_returning(_FakeStream())

    def failed_stream(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError(f"connection-secret for {url}", request=httpx.Request("GET", url))

    monkeypatch.setattr(fake_client, "stream", failed_stream)
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(action_tools.httpx, "AsyncClient", fake_client)

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(url)

    assert str(error.value) == "Unable to fetch audio from cdn.example.com."
    assert "connection-secret" not in "".join(traceback.format_exception(error.value))
    assert "signature=secret" not in caplog.text
    assert "user:password" not in caplog.text


def test_sse_errors_do_not_expose_backend_response_details() -> None:
    detail = "https://user:password@example.com/?signature=secret; X-Token: raw-header"
    stream = f"event: error\ndata: {json.dumps({'error': detail})}\n\n"

    with pytest.raises(ToolError) as error:
        action_tools._transcript_from_sse(stream)

    assert str(error.value) == "Transcription failed. Try again."
    assert "password" not in str(error.value)
    assert "signature=secret" not in str(error.value)


def test_sse_error_codes_outside_the_server_enum_shape_are_dropped() -> None:
    code = "https://user:password@example.com/?signature=secret"
    stream = f"event: error\ndata: {json.dumps({'code': code})}\n\n"

    with pytest.raises(ToolError) as error:
        action_tools._transcript_from_sse(stream)

    assert str(error.value) == "Transcription failed. Try again."


async def test_userinfo_in_audio_url_never_reaches_the_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """urllib raises with the credentials in its message; the host must come from httpx."""
    monkeypatch.setattr(action_tools.socket, "getaddrinfo", _public_getaddrinfo)
    monkeypatch.setattr(
        action_tools.httpx,
        "AsyncClient",
        _client_returning(
            _FakeStream(headers={"content-type": "text/html"}, chunks=[b"<html>Sign in</html>"])
        ),
    )

    with pytest.raises(ToolError) as error:
        await action_tools._fetch_audio(
            "https://user:pass\uff1aword@example.com/audio?signature=secret"
        )

    assert str(error.value) == _web_page_message("example.com", "html")
    assert "pass" not in str(error.value)
    assert "signature" not in str(error.value)


def test_an_error_frame_is_not_reported_as_incomplete() -> None:
    """A failed transcription must never read as a truncated response."""
    stream = (
        'event: error\ndata: {"error": "All providers failed", "code": "ALL_PROVIDERS_FAILED"}\n\n'
    )
    with pytest.raises(ToolError) as error:
        action_tools._transcript_from_sse(stream)
    assert str(error.value) == (
        "Transcription failed (ALL_PROVIDERS_FAILED). "
        f"{action_tools.TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP}"
    )
    assert "All providers failed" not in str(error.value)


@pytest.mark.asyncio
async def test_an_error_frame_without_done_is_a_failure_not_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform sends `error` with HTTP 200; the tool must relay the failure code."""

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return MP3, "audio/mpeg"

    async def fake_post(*args: Any, **kwargs: Any) -> SpekoRawResponse:
        return SpekoRawResponse(
            content=(
                b"event: error\n"
                b'data: {"error": "provider_unavailable", "code": "ALL_PROVIDERS_FAILED"}\n\n'
            ),
            content_type="text/event-stream",
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: None)
    monkeypatch.setattr(http_client, "post_speko_api_bytes", fake_post)
    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://cdn.example.com/a.mp3")
    assert str(error.value) == (
        "Transcription failed (ALL_PROVIDERS_FAILED). "
        f"{action_tools.TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP}"
    )


# --- synthesis_id input (audio.transcribe) ------------------------------------
# 667 link refusals in 5 days: agents passed the 15-minute synthesis link to
# audio.transcribe after it expired, or re-typed it.


async def test_transcribe_by_synthesis_id_re_signs_the_stored_clip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthesis_id = "0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f"
    seen: dict[str, Any] = {"api": [], "fetched": []}

    async def fake_api(method: str, path: str, body: Any = None) -> dict[str, Any]:
        seen["api"].append((method, path))
        return {"id": synthesis_id, "url": SIGNED_URL, "contentType": "audio/wav"}

    async def fake_fetch(url: str) -> tuple[bytes, str]:
        seen["fetched"].append(url)
        return WAV, "audio/wav"

    async def fake_router(audio: bytes, **kwargs: Any) -> dict[str, Any]:
        seen["audio"] = audio
        return _router_response()

    monkeypatch.setattr(http_client, "call_speko_api", fake_api)
    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", fake_router)

    out = await action_tools.transcribe_audio(synthesis_id=synthesis_id, language="en")

    assert seen["api"] == [("GET", f"/v1/synthesize/{synthesis_id}/link")]
    # Only the freshly signed link is fetched, never one the agent kept.
    assert seen["fetched"] == [SIGNED_URL]
    assert seen["audio"] == WAV
    assert out.structured_content["text"] == "Your table is ready."


async def test_transcribe_by_synthesis_id_says_synthesize_again_once_the_audio_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_api(method: str, path: str, body: Any = None) -> dict[str, Any]:
        raise http_client.SpekoApiError(
            404, "No stored audio for this id", code="SYNTHESIS_AUDIO_NOT_FOUND"
        )

    async def unreachable(url: str) -> tuple[bytes, str]:
        raise AssertionError("nothing is fetched without a fresh link")

    monkeypatch.setattr(http_client, "call_speko_api", fake_api)
    monkeypatch.setattr(action_tools, "_fetch_audio", unreachable)

    with pytest.raises(ToolError, match="Synthesize the text again with audio.synthesize"):
        await action_tools.transcribe_audio(synthesis_id="0b6f3c1e")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"audio_url": "https://x.test/a.wav", "synthesis_id": "abc"}, "not both"),
        ({}, "Send audio_url"),
        ({"audio_url": "  ", "synthesis_id": ""}, "Send audio_url"),
    ],
)
async def test_transcribe_needs_exactly_one_audio_source(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], message: str
) -> None:
    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no request is made")

    monkeypatch.setattr(action_tools, "_fetch_audio", unreachable)
    monkeypatch.setattr(http_client, "call_speko_api", unreachable)
    with pytest.raises(ToolError, match=message):
        await action_tools.transcribe_audio(**kwargs)


async def test_linked_synthesis_sends_transcription_by_synthesis_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthesis_id = "0b6f3c1e-9a52-4c1d-8e2f-3a4b5c6d7e8f"
    _platform_returning(monkeypatch, _link_response(id=synthesis_id, sizeBytes=10**6))

    out = await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})

    text = out.content[0].text
    assert f"pass synthesis_id '{synthesis_id}' to audio.transcribe" in text
    assert "Pass this URL as audio_url" not in text
    assert "synthesis_id" in (action_tools.synthesize_speech.__doc__ or "")


# --- Router failures on audio.transcribe ---------------------------------------


async def _router_failure(monkeypatch: pytest.MonkeyPatch, status: int, code: str) -> ToolError:
    async def fake_fetch(url: str) -> tuple[bytes, str]:
        return WAV, "audio/wav"

    async def failing_router(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise http_client.SpekoApiError(
            status, f"{code}: refused", code=code, trace_id="rreq_abcdefghijklmnopqrstuvwx"
        )

    monkeypatch.setattr(action_tools, "_fetch_audio", fake_fetch)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
    monkeypatch.setattr(http_client, "post_router_transcription", failing_router)
    with pytest.raises(ToolError) as error:
        await action_tools.transcribe_audio("https://storage.example.com/rec.wav")
    return error.value


@pytest.mark.parametrize(
    ("can_read_balance", "first_step"),
    [
        (True, "Call credits.balance.get to read the balance."),
        (False, "Ask the user to check the credit balance in the Speko dashboard."),
    ],
)
async def test_router_insufficient_credit_says_to_check_the_balance_and_wait(
    monkeypatch: pytest.MonkeyPatch, can_read_balance: bool, first_step: str
) -> None:
    monkeypatch.setattr(
        action_tools,
        "session_can_call",
        lambda name: can_read_balance if name == "credits.balance.get" else True,
    )
    error = await _router_failure(monkeypatch, 402, "insufficient_credit")
    text = str(error)
    assert f"next_step={first_step}" in text
    assert (
        "If the balance is positive, recent requests still hold part of it for a few minutes. "
        "Wait a few minutes and retry before you ask the user to top up."
    ) in text
    assert "trace_id=rreq_abcdefghijklmnopqrstuvwx" in text


@pytest.mark.parametrize("tool", ["synthesize", "transcribe"])
@pytest.mark.parametrize("result", ["starter", "hold", "control", "unavailable"])
async def test_router_offer_after_platform_confirmation(
    monkeypatch: pytest.MonkeyPatch, tool: str, result: str
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")
    calls = []
    starter = "https://platform.speko.ai/v1/public/top-up/tu1.starter.mac"
    billing = "https://platform.speko.ai/v1/public/top-up/tu1.billing.mac"

    async def check(method: str, path: str) -> dict[str, Any]:
        calls.append((method, path))
        if result == "hold":
            return {}
        if result == "unavailable":
            raise http_client.SpekoApiError(503, "Unavailable")
        raise http_client.SpekoApiError(
            402,
            "Exhausted",
            code="INSUFFICIENT_CREDITS",
            starter_url=starter if result == "starter" else None,
            top_up_url=billing,
        )

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise http_client.SpekoApiError(402, "refused", code="insufficient_credit")

    monkeypatch.setattr(http_client, "call_speko_api", check)
    if tool == "transcribe":
        error = await _router_failure(monkeypatch, 402, "insufficient_credit")
    else:
        monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_live_test")
        monkeypatch.setattr(http_client, "post_router_speech", refuse)
        with pytest.raises(ToolError) as raised:
            await action_tools.synthesize_speech({"text": "hi", "intent": {"language": "en"}})
        error = raised.value
    assert calls == [("POST", "/v1/credits/router-credit-check")]
    if result == "starter":
        assert starter in str(error) and billing in str(error)
        assert "$5/month" in str(error)
    else:
        assert "Wait a few minutes" in str(error)
        assert starter not in str(error)


async def test_router_provider_error_does_not_say_to_retry_the_same_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = await _router_failure(monkeypatch, 502, "provider_error")
    text = str(error)
    assert f"next_step={action_tools.TRANSCRIBE_PROVIDER_ERROR_NEXT_STEP}" in text
    assert "could not return a complete transcript" in text
    assert "Retry the Speko MCP request" not in text


@pytest.mark.parametrize(
    ("headers", "body", "request_id"),
    [
        (
            {"Speko-Request-ID": "rreq_abcdefghijklmnopqrstuvwx"},
            {"error": {"code": "provider_error", "message": "failed"}},
            "rreq_abcdefghijklmnopqrstuvwx",
        ),
        (
            {},
            {
                "error": {
                    "code": "provider_error",
                    "message": "failed",
                    "request_id": "rreq_ABCDEFGHIJKLMNOPQRSTUVWX",
                }
            },
            "rreq_ABCDEFGHIJKLMNOPQRSTUVWX",
        ),
        ({"Speko-Request-ID": "not-a-request-id"}, {"error": {"code": "x"}}, None),
    ],
)
async def test_router_errors_carry_the_router_request_id(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    body: dict[str, Any],
    request_id: str | None,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json=body, headers=headers)

    monkeypatch.setenv("SPEKOAI_ROUTER_URL", "https://router.example.test")
    monkeypatch.setattr(http_client, "_TEST_TRANSPORT", httpx.MockTransport(handler))
    with pytest.raises(http_client.SpekoApiError) as error:
        await http_client.post_router_transcription(
            WAV, request_payload={"language": "en"}, token="sk_live_test"
        )
    assert error.value.trace_id == request_id


def test_router_insufficient_credit_on_synthesize_gets_the_same_wait_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(action_tools, "session_can_call", lambda name: True)
    exc = http_client.SpekoApiError(402, "insufficient credit", code="insufficient_credit")
    step = action_tools.next_step_for_error(exc, path="/v1/synthesize")
    assert step.startswith("Call credits.balance.get to read the balance.")
    assert "Wait a few minutes and retry before you ask the user to top up." in step


# --- search_ref --------------------------------------------------------------

_REF = "vs1.AAECAwQFBgcATfjITg"


async def test_search_ref_goes_to_the_platform_beside_an_unchanged_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_raw(
        method: str, path: str, *, body: Any = None, timeout: float = 60.0
    ) -> SpekoRawResponse:
        sent.append(body)
        return SpekoRawResponse(content=b"\xff\xfb\x90", content_type="audio/mpeg")

    monkeypatch.setattr(http_client, "call_speko_api_raw", fake_raw)
    body = {"text": "hi", "intent": {"language": "en"}, "voice": "Charon"}
    await action_tools.synthesize_speech(body, _REF)
    await action_tools.synthesize_speech(body)
    platform_body = {**body, "delivery": "link", "useSavedPronunciations": True}
    assert sent[0] == {**platform_body, "searchRef": _REF}
    assert sent[1] == platform_body


def test_search_ref_is_lifted_out_of_the_body() -> None:
    from spekoai_mcp.argument_shape import normalize_arguments

    schema = {"properties": {"body": {}, "search_ref": {}}, "required": ["body"]}
    body = {"text": "hi", "intent": {"language": "en"}}
    expected = {"body": body, "search_ref": _REF}
    for sent in ({"body": {**body, "search_ref": _REF}}, {**body, "search_ref": _REF}, expected):
        assert normalize_arguments("audio.synthesize", schema, sent) == expected
