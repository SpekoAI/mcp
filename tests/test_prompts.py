"""Tests for hosted MCP workflow prompts."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import PromptError

from spekoai_mcp.server import create_server


async def test_prompts_are_advertised() -> None:
    mcp = create_server()
    names = {prompt.name for prompt in await mcp.list_prompts()}

    assert names == {"scaffold_project", "migrate_voice_agent", "ticket"}


async def test_migrate_voice_agent_renders_vapi_guide_and_parse_tool() -> None:
    mcp = create_server()
    rendered = await mcp.render_prompt(
        "migrate_voice_agent",
        {"from_platform": "vapi"},
    )
    text = "\n".join(message.content.text for message in rendered.messages)

    assert "spekoai://docs/migration-vapi" in text
    assert "migration.external_config.parse" in text


async def test_an_unfilled_placeholder_gets_the_valid_values() -> None:
    """Clients sent their literal '$1'; a Literal argument failed with an ERROR traceback."""
    mcp = create_server()
    with pytest.raises(PromptError, match=r"scenario='\$1' is not a valid value. Use one of: "):
        await mcp.render_prompt("scaffold_project", {"scenario": "$1"})
    with pytest.raises(PromptError, match="'livekit', 'pipecat', 'retell', 'vapi'"):
        await mcp.render_prompt("migrate_voice_agent", {"from_platform": "$1"})
    with pytest.raises(PromptError, match="runtime="):
        await mcp.render_prompt("scaffold_project", {"scenario": "quickstart", "runtime": "$2"})


async def test_prompt_values_are_read_case_insensitively() -> None:
    mcp = create_server()
    rendered = await mcp.render_prompt(
        "scaffold_project", {"scenario": "Quickstart", "language": "Python"}
    )
    assert rendered.messages
