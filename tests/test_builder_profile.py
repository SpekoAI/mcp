"""Tests for the deployment-bound builder tool profile.

Covers the three invariants of platform issue #1169 section 1:

1. The builder profile advertises exactly the curated preset.
2. The DEFAULT profile (no deployment setting) is byte-identical to the
   pre-profile surface — same
   names, same order, and builder-only tools are neither listed nor
   callable.
3. `code_snippets.get` returns non-empty, correct-by-anchor code for
   every supported framework.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from fastmcp.exceptions import NotFoundError

import spekoai_mcp.http_client as http_client
from spekoai_mcp.action_manifest import action_entries
from spekoai_mcp.action_tools import ACTION_TOOL_NAMES
from spekoai_mcp.builder_tools import BUILDER_TOOL_NAMES
from spekoai_mcp.code_snippets import SNIPPET_FRAMEWORKS
from spekoai_mcp.docs_tools import DOCS_TOOL_NAMES
from spekoai_mcp.profiles import (
    BUILDER_ONLY_TOOL_NAMES,
    BUILDER_PROFILE_TOOL_NAMES,
    DEFAULT_MANIFEST_ONLY_TOOL_NAMES,
    DEFAULT_PROFILE_ENV_VAR,
)
from spekoai_mcp.server import create_server

DEFAULT_TOOL_NAMES = ACTION_TOOL_NAMES + DEFAULT_MANIFEST_ONLY_TOOL_NAMES + DOCS_TOOL_NAMES


def _force_deployment_profile(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> None:
    """Configure the tool surface selected by one deployed host."""
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)


# --- profile constants stay coherent ---------------------------------------


def test_builder_preset_is_composed_of_known_tools() -> None:
    known = set(DEFAULT_TOOL_NAMES) | set(BUILDER_TOOL_NAMES)
    assert set(BUILDER_PROFILE_TOOL_NAMES) <= known
    assert BUILDER_ONLY_TOOL_NAMES == set(BUILDER_TOOL_NAMES)
    assert BUILDER_ONLY_TOOL_NAMES <= set(BUILDER_PROFILE_TOOL_NAMES)
    # Builder-only tools must not collide with the default surface.
    assert not BUILDER_ONLY_TOOL_NAMES & set(DEFAULT_TOOL_NAMES)


# --- default profile: byte-identical ----------------------------------------


async def test_default_profile_without_http_request_is_unchanged() -> None:
    """Outside HTTP (stdio, in-process) the default surface applies."""
    names = [tool.name for tool in await create_server().list_tools()]
    assert names == DEFAULT_TOOL_NAMES


async def test_default_profile_over_http_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, None)
    names = [tool.name for tool in await create_server().list_tools()]
    assert names == DEFAULT_TOOL_NAMES


async def test_unknown_deployment_profile_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "ops")
    with pytest.raises(RuntimeError, match=DEFAULT_PROFILE_ENV_VAR):
        await create_server().list_tools()


async def test_builder_only_tools_not_callable_on_default_profile() -> None:
    mcp = create_server()
    for name in sorted(BUILDER_ONLY_TOOL_NAMES):
        with pytest.raises(NotFoundError, match=f"Unknown tool: '{name}'"):
            await mcp.call_tool(name, {"framework": "curl"})


# --- builder profile ---------------------------------------------------------


async def test_builder_profile_lists_exactly_the_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    names = [tool.name for tool in await create_server().list_tools()]
    assert names == BUILDER_PROFILE_TOOL_NAMES


async def test_customer_profile_adds_manifest_control_plane_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "customer")
    names = [tool.name for tool in await create_server().list_tools()]
    manifest_names = [
        entry["id"] for entry in action_entries() if entry["id"] not in ACTION_TOOL_NAMES
    ]
    assert names == ACTION_TOOL_NAMES + manifest_names + DOCS_TOOL_NAMES + BUILDER_TOOL_NAMES
    assert "capabilities.search" in names
    assert "operations.wait" in names
    assert "operations.cancel" in names
    gateway_entries = [
        entry
        for entry in action_entries()
        if entry["id"].startswith("gateway.") or entry["id"].startswith("api_keys.")
    ]
    assert len(gateway_entries) == 21
    assert all(entry["profiles"] == ["customer"] for entry in gateway_entries)
    assert {entry["id"] for entry in gateway_entries}.issubset(names)


async def test_customer_gateway_tool_uses_generic_action_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "customer")
    captured = _capture_speko_api(monkeypatch)

    result = await create_server().call_tool("gateway.overview.get", {})

    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.speko.dev/v1/actions/gateway.overview.get"
    assert UUID(captured["headers"].pop("X-Speko-Invocation-Id")).version == 4
    assert captured["headers"] == {
        "Authorization": "Bearer sk_platform_test",
        "X-Speko-Source": "mcp",
        "X-Speko-MCP-Profile": "customer",
        "X-Speko-Client": "unknown-mcp-client",
        "X-Speko-Action-Id": "gateway.overview.get",
    }
    assert result.structured_content == {"ok": True}


async def test_builder_profile_tools_expose_quality_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    tools = await create_server().list_tools()
    assert all(tool.title for tool in tools)
    assert all(tool.output_schema for tool in tools)
    assert all(tool.output_schema["type"] == "object" for tool in tools)
    assert all(tool.annotations is not None for tool in tools)

    by_name = {tool.name: tool for tool in tools}
    assert by_name["code_snippets.get"].annotations.read_only_hint is True
    assert by_name["voices.list"].annotations.read_only_hint is True
    assert by_name["models.list"].annotations.read_only_hint is True
    assert by_name["agents.create"].annotations.read_only_hint is False


async def test_builder_profile_blocks_tools_outside_the_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    mcp = create_server()
    for name in ["agents.delete", "sessions.list", "phone_numbers.create"]:
        assert name not in BUILDER_PROFILE_TOOL_NAMES
        with pytest.raises(NotFoundError, match=f"Unknown tool: '{name}'"):
            await mcp.call_tool(name, {})


# --- code_snippets.get -------------------------------------------------------


async def test_get_code_snippet_returns_code_for_every_framework(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    mcp = create_server()
    for framework in SNIPPET_FRAMEWORKS:
        result = await mcp.call_tool("code_snippets.get", {"framework": framework})
        payload = result.structured_content or {}
        assert payload["framework"] == framework
        assert isinstance(payload["code"], str) and payload["code"].strip()
        assert payload["notes"]
        assert payload["docs_resources"]
        # The ready-to-paste code is also the text content.
        assert result.content[0].text == payload["code"]


async def test_code_snippets_carry_correctness_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anchor the snippets to the real integration surface: the session
    mint endpoint, the secret key env var, and the browser SDK entrypoint
    with its short-lived credential fields."""
    _force_deployment_profile(monkeypatch, "builder")
    mcp = create_server()

    async def code_for(framework: str) -> str:
        result = await mcp.call_tool("code_snippets.get", {"framework": framework})
        return (result.structured_content or {})["code"]

    for framework in SNIPPET_FRAMEWORKS:
        code = await code_for(framework)
        assert "transportToken" in code
        assert "transportUrl" in code

    # Server-side snippets mint the session against the real endpoint with
    # the secret key. The react snippet is deliberately browser-only (the
    # API key must never reach browser code), so it is excluded here.
    for framework in ("nextjs", "node", "python", "curl"):
        code = await code_for(framework)
        assert "/v1/sessions" in code
        assert "SPEKO_API_KEY" in code

    for framework in ("nextjs", "react"):
        code = await code_for(framework)
        assert "@spekoai/client" in code
        assert "VoiceConversation.create" in code
        assert "endSession" in code
        # Transcript rendering must use the SDK-reconciled onTranscript
        # feed; appending raw onMessage events duplicates segments
        # (they re-deliver cumulatively per packages/client/src/types.ts).
        assert "onTranscript" in code
        assert "onMessage:" not in code


async def test_get_code_snippet_rejects_unknown_framework(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    with pytest.raises(Exception, match="framework"):
        await create_server().call_tool("code_snippets.get", {"framework": "ruby"})


# --- voices.list / models.list relay -----------------------------------------


def _capture_speko_api(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    monkeypatch.setattr(
        http_client,
        "get_access_token",
        lambda: SimpleNamespace(token="sk_platform_test"),
    )
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200
        text = ""
        reason_phrase = "OK"
        content = b"{}"

        def json(self) -> dict[str, object]:
            return {"ok": True}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float, follow_redirects: bool, transport: object) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json: object,
        ) -> FakeResponse:
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(http_client.httpx, "AsyncClient", FakeAsyncClient)
    return captured


async def test_search_voices_relays_to_voice_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # tkt_944682ed4eb14c70: voices.list leaves ElevenLabs out, and a managed-key
    # customer had no other way to find an ElevenLabs voice id.
    _force_deployment_profile(monkeypatch, "builder")
    captured = _capture_speko_api(monkeypatch)
    await create_server().call_tool(
        "voices.search", {"vendor": "elevenlabs", "language": "es", "gender": "male"}
    )
    assert captured["method"] == "GET"
    assert captured["url"] == (
        "https://api.speko.dev/v1/tts/voices?vendor=elevenlabs&language=es&gender=male&limit=25"
    )


async def test_list_voices_relays_to_voices_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    captured = _capture_speko_api(monkeypatch)
    result = await create_server().call_tool("voices.list", {"provider": "cartesia"})
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.speko.dev/v1/voices?provider=cartesia"
    assert UUID(captured["headers"].pop("X-Speko-Invocation-Id")).version == 4
    assert captured["headers"] == {
        "Authorization": "Bearer sk_platform_test",
        "X-Speko-Source": "mcp",
        "X-Speko-MCP-Profile": "builder",
        "X-Speko-Client": "unknown-mcp-client",
    }
    assert result.structured_content == {"ok": True}


async def test_list_models_relays_to_providers_known_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    captured = _capture_speko_api(monkeypatch)
    result = await create_server().call_tool("models.list", {})
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.speko.dev/v1/providers/known"
    assert result.structured_content == {"ok": True}


async def test_list_models_says_which_pins_managed_keys_can_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unpriced STT/TTS rows are refused on managed keys; the description must
    # tell the model to read the `priced` flag before pinning.
    _force_deployment_profile(monkeypatch, "builder")
    tool = next(t for t in await create_server().list_tools() if t.name == "models.list")
    assert "`priced`" in (tool.description or "")


async def test_search_voices_description_says_how_to_price_and_describe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    tool = await create_server().get_tool("voices.search")
    description = tool.description or ""
    assert "`price.billed_per_1k_units_usd` is what this workspace pays" in description
    assert "a job's estimate comes from the chosen voice's own rate" in description
    assert "`price.estimated_per_min_usd`" in description
    # Builder serves no audio.synthesize, so nothing points at it.
    assert "audio.synthesize" not in description
    assert "search_ref" not in description
    assert "no person has checked them" in description
    assert "`price.language`" in description


async def test_search_voices_description_states_the_top_up_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_deployment_profile(monkeypatch, "builder")
    tool = await create_server().get_tool("voices.search")
    assert (
        "A row with `available_after_first_top_up: true` cannot be used on Speko's keys yet."
    ) in (tool.description or "")


def test_search_voices_description_names_no_top_up_where_prices_are_hidden() -> None:
    from spekoai_mcp.builder_tools import _profile_descriptions
    from spekoai_mcp.payment import NO_PRICING_PROFILES

    for profile in NO_PRICING_PROFILES:
        description = _profile_descriptions(profile)["search_voices"]
        assert "top_up" not in description
        assert "top-up" not in description
        assert "$" not in description
