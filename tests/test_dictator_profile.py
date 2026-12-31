"""Tests for the Dictator host's deployment-bound tool profile.

Dictator is Telegram's assistant for the Mac. It calls real people for a
consumer, so the AI-disclosure policy applies even though Telegram reviews no
MCP servers. The surface leads with calls, then numbers the user owns, then
the receptionist, then one-shot audio.
"""

from __future__ import annotations

import json
import re

import pytest
from fastmcp.exceptions import NotFoundError

from spekoai_mcp import payment
from spekoai_mcp.action_manifest import action_entries, manifest_tool_names
from spekoai_mcp.action_tools import ACTION_TOOL_NAME_BY_FUNCTION, ACTION_TOOL_NAMES
from spekoai_mcp.builder_tools import BUILDER_TOOL_NAMES
from spekoai_mcp.docs_tools import DOCS_TOOL_NAMES
from spekoai_mcp.profiles import (
    DEFAULT_MANIFEST_ONLY_TOOL_NAMES,
    DEFAULT_PROFILE_ENV_VAR,
    DICTATOR_PROFILE,
    DICTATOR_PROFILE_TOOL_NAMES,
    DIRECTORY_PROFILES,
    KNOWN_PROFILES,
    profile_serves_phone_calls,
    profile_serves_tool,
)
from spekoai_mcp.server import create_server

MANIFEST_TOOL_NAMES = {name for profile in KNOWN_PROFILES for name in manifest_tool_names(profile)}
ALL_TOOL_NAMES = (
    set(ACTION_TOOL_NAMES)
    | set(DEFAULT_MANIFEST_ONLY_TOOL_NAMES)
    | set(DOCS_TOOL_NAMES)
    | set(BUILDER_TOOL_NAMES)
    | MANIFEST_TOOL_NAMES
)

# Descriptions name tools dotted (sessions.transcript.get) or by function name.
TOOL_NAME_PATTERN = re.compile(r"[a-z_]+(?:\.[a-z_]+)+|[a-z]+_[a-z_]+")

# Tools that build, edit or deploy a free-form voice agent. The receptionist
# configures one agent from the owner's facts, and agents.test_call rehearses
# it against a simulated caller; nothing else here arms an agent.
AGENT_BUILDING_TOOL_NAMES = {
    "agents.create",
    "agents.update",
    "agents.deploy",
    "agents.rollback",
    "agents.duplicate",
    "agents.graph.replace",
    "agents.tools.create",
    "agents.tools.update",
    "sessions.create",
    "voice_clones.create",
}


async def _served(monkeypatch: pytest.MonkeyPatch) -> list:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, DICTATOR_PROFILE)
    return list(await create_server().list_tools())


def test_dictator_is_a_known_directory_profile_that_places_calls() -> None:
    # Directory membership is what forces the AI disclosure opener.
    assert DICTATOR_PROFILE in KNOWN_PROFILES
    assert DICTATOR_PROFILE in DIRECTORY_PROFILES
    assert profile_serves_phone_calls(DICTATOR_PROFILE)
    assert profile_serves_tool("sessions.phone.quote", DICTATOR_PROFILE)


def test_dictator_preset_is_composed_of_known_tools_without_duplicates() -> None:
    unknown = [name for name in DICTATOR_PROFILE_TOOL_NAMES if name not in ALL_TOOL_NAMES]
    assert unknown == [], f"preset names no such tool: {unknown}"
    assert len(DICTATOR_PROFILE_TOOL_NAMES) == len(set(DICTATOR_PROFILE_TOOL_NAMES))


def test_dictator_builds_no_free_form_agent() -> None:
    leaked = sorted(
        n for n in AGENT_BUILDING_TOOL_NAMES if profile_serves_tool(n, DICTATOR_PROFILE)
    )
    assert leaked == [], f"agent-building tools leaked: {leaked}"


def test_dictator_serves_no_sms_send_secrets_or_operator_tools() -> None:
    leaked = [
        name
        for name in DICTATOR_PROFILE_TOOL_NAMES
        if name.startswith(
            (
                "sms.",
                "api_keys.",
                "gateway.",
                "agents.evals.",
                "agents.monitors.",
                "migration.",
                "knowledge_bases.",
            )
        )
    ]
    assert leaked == []


def test_dictator_serves_own_numbers_and_the_receptionist() -> None:
    for name in (
        "phone_numbers.verified_caller_ids.start",
        "phone_numbers.verified_caller_ids.confirm",
        "phone_numbers.create",
        "phone_numbers.delete",
        "receptionist.setup",
        "receptionist.go_live",
        "receptionist.cancel",
    ):
        assert profile_serves_tool(name, DICTATOR_PROFILE), name


def test_dictator_payment_refusals_carry_the_top_up_link() -> None:
    assert DICTATOR_PROFILE in payment.LINK_PROFILES
    assert DICTATOR_PROFILE not in payment.NO_PRICING_PROFILES
    assert profile_serves_tool(payment.TOP_UP_LINK_TOOL, DICTATOR_PROFILE)
    assert payment.profile_shows_prices(DICTATOR_PROFILE)


def test_every_platform_action_on_the_preset_is_authorized_for_dictator() -> None:
    """The Platform action router runs a manifest action only for the profiles it
    is tagged with. An untagged one is listed here and refused with
    ACTION_NOT_FOUND when called."""
    manifest = {entry["id"]: entry for entry in action_entries()}
    untagged = [
        name
        for name in DICTATOR_PROFILE_TOOL_NAMES
        if name in manifest and DICTATOR_PROFILE not in manifest[name].get("profiles", [])
    ]
    assert untagged == []


async def test_dictator_serves_exactly_the_preset_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = [tool.name for tool in await _served(monkeypatch)]
    assert served[: len(DICTATOR_PROFILE_TOOL_NAMES)] == DICTATOR_PROFILE_TOOL_NAMES
    assert set(served[len(DICTATOR_PROFILE_TOOL_NAMES) :]) <= manifest_tool_names(DICTATOR_PROFILE)


async def test_dictator_tool_availability_matches_the_served_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = {tool.name for tool in await _served(monkeypatch)}
    assert {
        name for name in ALL_TOOL_NAMES if profile_serves_tool(name, DICTATOR_PROFILE)
    } == served


async def test_every_tool_a_served_description_names_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept tool whose description or schema names a dropped tool dead-ends
    the model on 'Unknown tool'."""
    tools = await _served(monkeypatch)
    served = {tool.name for tool in tools}
    dangling = set()
    for tool in tools:
        text = f"{tool.description or ''} {json.dumps(tool.parameters)}"
        for token in set(TOOL_NAME_PATTERN.findall(text)):
            referenced = (
                token if token in ALL_TOOL_NAMES else ACTION_TOOL_NAME_BY_FUNCTION.get(token)
            )
            if referenced in ALL_TOOL_NAMES and referenced not in served:
                dangling.add((tool.name, referenced))
    assert dangling == set(), f"descriptions name tools this host does not serve: {dangling}"


async def test_dictator_instructions_name_only_served_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, DICTATOR_PROFILE)
    server = create_server()
    served = {tool.name for tool in await server.list_tools()}
    named = {
        token
        for token in TOOL_NAME_PATTERN.findall(server.instructions or "")
        if token in ALL_TOOL_NAMES
    }
    assert named <= served, f"instructions name tools this host does not serve: {named - served}"


async def test_dictator_refuses_tools_outside_the_preset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, DICTATOR_PROFILE)
    server = create_server()
    for name in ("agents.create", "agents.deploy", "sms.messages.send", "api_keys.create"):
        with pytest.raises(NotFoundError):
            await server.call_tool(name, {})
