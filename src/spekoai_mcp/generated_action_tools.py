"""FastMCP Tool instances generated from the canonical TypeScript manifest."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from uuid import uuid4

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.tools import Tool, ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from spekoai_mcp import http_client, payment
from spekoai_mcp.action_manifest import action_entries
from spekoai_mcp.action_tools import DRIVE_MESSAGE, _is_google_host, _normalize_audio_url
from spekoai_mcp.credit_exhaustion import BALANCE_ACTION_ID, balance_result_text
from spekoai_mcp.profiles import current_profile, profile_serves_tool
from spekoai_mcp.tool_text import payload_text

DESCRIBE_ACTION_ID = "capabilities.describe"
VOICE_CLONE_CREATE_ACTION_ID = "voice_clones.create"


# The API takes this in a header, outside the strict action body. A client must
# be able to replay the same paid request after losing the entire first reply.
_STUDIO_KEY_PATTERN = r"^[A-Za-z0-9._:-]{1,200}$"


def _tool_input(entry: dict[str, Any]) -> dict[str, Any]:
    schema = entry["inputSchema"]
    if not entry["id"].startswith("studio.") or entry["idempotency"] != "required":
        return schema
    return {
        **schema,
        "properties": {
            **schema["properties"],
            "idempotencyKey": {
                "type": "string",
                "pattern": _STUDIO_KEY_PATTERN,
                "description": "A fresh UUID for a new request. Keep it unchanged on retry.",
            },
        },
        "required": [*schema.get("required", []), "idempotencyKey"],
    }


class ManifestActionTool(Tool):
    action_id: str = Field(exclude=True)
    idempotency: str = Field(exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if self.action_id == DESCRIBE_ACTION_ID:
            described = await _describe_mcp_tool(arguments.get("actionId"))
            if described is not None:
                return described
        if self.action_id == VOICE_CLONE_CREATE_ACTION_ID:
            arguments = _with_download_link(arguments)
        idempotency_key = None
        if self.idempotency == "required":
            if self.action_id.startswith("studio."):
                arguments = arguments.copy()
                key = arguments.pop("idempotencyKey", None)
                if not isinstance(key, str) or not re.fullmatch(_STUDIO_KEY_PATTERN, key):
                    raise ToolError("Studio requests require a valid idempotencyKey.")
                idempotency_key = key
            else:
                idempotency_key = _idempotency_key(self.action_id, arguments)
        try:
            payload = await http_client.call_action(
                self.action_id,
                arguments,
                idempotency_key=idempotency_key,
            )
        except http_client.SpekoApiError as exc:
            if self.action_id == VOICE_CLONE_CREATE_ACTION_ID and _is_drive_access_refusal(
                exc, arguments
            ):
                raise ToolError(DRIVE_MESSAGE) from exc
            # A payment refusal reads the same here as on a handwritten tool.
            # Every other error keeps escaping as before.
            if not payment.is_payment_refusal(exc):
                raise
            raise ToolError(
                http_client.tool_error_message(exc, next_step=payment.payment_step(exc))
            ) from exc
        if self.action_id == DESCRIBE_ACTION_ID:
            # Platform must authorize the description first. Advertise the same
            # MCP argument as tools/list in both text and structured content.
            target = arguments.get("actionId")
            if isinstance(target, str) and target.startswith("studio."):
                action = payload.get("data", {}).get("action")
                if isinstance(action, dict) and action.get("id") == target:
                    # Only the listing expands local references and applies session filters.
                    for tool in await get_context().fastmcp.list_tools():
                        if tool.name == target:
                            action["inputSchema"] = tool.parameters
                            break
        text = payload_text(payload, action=self.action_id)
        if self.action_id == BALANCE_ACTION_ID:
            text = balance_result_text(payload, text)
        return ToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload,
        )


def _with_download_link(arguments: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a Drive or Dropbox share link in `audio_url` to its download link.

    The same rewrite `audio.transcribe` applies. Without it the share link
    returned a web page, and the clone failed with VOICE_CLIP_UNSUPPORTED_TYPE.
    """
    audio_url = arguments.get("audio_url")
    if not isinstance(audio_url, str):
        return arguments
    return {**arguments, "audio_url": _normalize_audio_url(audio_url)}


def _is_drive_access_refusal(exc: http_client.SpekoApiError, arguments: dict[str, Any]) -> bool:
    """Platform could not read a Google Drive link as audio.

    Google answers a file that is not shared with a sign-in page or an access
    refusal (401 or 403). Only the file's owner can fix that, so the caller
    gets the same sharing guidance as `audio.transcribe`. A 404, a 429 or any
    other status keeps Platform's own message.
    """
    message = exc.message or ""
    page = exc.code == "VOICE_CLIP_UNSUPPORTED_TYPE" and "web page" in message
    refused = exc.code == "VOICE_CLIP_FETCH_FAILED" and (
        "answered HTTP 401" in message or "answered HTTP 403" in message
    )
    if not (page or refused):
        return False
    audio_url = arguments.get("audio_url")
    if not isinstance(audio_url, str):
        return False
    try:
        host = httpx.URL(audio_url).host
    except (httpx.InvalidURL, ValueError, TypeError):
        return False
    return _is_google_host(host)


def _idempotency_key(action_id: str, arguments: dict[str, Any]) -> str:
    """One key per tool invocation, never shared with a later invocation.

    The key used to hash the JSON-RPC request id. That id is only unique within
    one client connection, and this server is stateless HTTP: every new chat
    starts numbering again, so the same user calling `billing.portal.create`
    (no arguments) as request 3 twice produced the same key. Platform scopes the
    key by organization, principal and action, so the second call replayed the
    first: 409 ONE_TIME_SECRET_NOT_REPLAYABLE for an action with a secret
    output (14 in prod 2026-10-19..21 across billing.portal.create,
    billing.checkout.create and integrations.connect), and a silently replayed
    old result for any other required-idempotency action.
    """
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{action_id}:{uuid4().hex}:{canonical}".encode()).hexdigest()
    return f"mcp-{digest}"


async def _describe_mcp_tool(target: Any) -> ToolResult | None:
    """Answer `capabilities.describe` for a tool this server already lists.

    Platform's registry holds only manifest actions, so describing a
    hand-written tool (`sessions.phone.create`, `audio.synthesize`,
    `agents.update`) answered 404 ACTION_NOT_FOUND: 20 times in prod
    2026-10-19..21, every one a model asking for the schema it needed. The tool
    is in this server's tools/list, so return its schema here instead.
    Manifest actions, and anything this profile does not serve, still go to
    Platform, which owns their contract and authorization.
    """
    if not isinstance(target, str) or target in _MANIFEST_ACTION_IDS:
        return None
    if not profile_serves_tool(target, current_profile()):
        return None
    tool = await get_context().fastmcp.get_tool(target)
    if tool is None:
        return None
    annotations = tool.annotations
    effect = "read" if annotations is not None and annotations.read_only_hint else "write"
    if annotations is not None and annotations.destructive_hint:
        effect = "destructive"
    warning = (
        f"{target} is an MCP tool in your tool list, not a registry action. Call it "
        "directly with arguments matching inputSchema; do not route it through "
        "another tool."
    )
    payload = {
        "kind": "result",
        "data": {
            "action": {
                "id": target,
                "version": 1,
                "description": tool.description or "",
                "inputSchema": tool.parameters,
                "outputSchema": tool.output_schema or {},
                "effect": effect,
                "requiredScopes": [],
                "allowedPrincipals": ["oauth-user", "api-key"],
                "idempotency": "none",
                "execution": "sync",
                "profiles": [],
                "secretInputPaths": [],
                "secretOutputPaths": [],
            }
        },
        "warnings": [{"code": "MCP_TOOL_NOT_REGISTRY_ACTION", "message": warning}],
        "resourceLinks": [],
    }
    text = f"{warning}\n\ninputSchema: {json.dumps(tool.parameters, separators=(',', ':'))}"
    return ToolResult(content=[TextContent(type="text", text=text)], structured_content=payload)


def _open_output_schema(schema: Any) -> Any:
    """Allow fields the manifest does not list yet, at every depth.

    Clients validate a tool's structured content against its output schema,
    and Platform deploys ahead of this server. With `additionalProperties:
    false`, one new response field fails the whole call in the client while the
    action itself succeeded: on 2026-10-12 `support.ticket.create` began
    returning `ticketUrl`, and every agent was told its ticket failed although it
    was stored. Additive fields must never break a released server.
    """
    if isinstance(schema, dict):
        return {
            key: _open_output_schema(value)
            for key, value in schema.items()
            if not (key == "additionalProperties" and value is False)
        }
    if isinstance(schema, list):
        return [_open_output_schema(item) for item in schema]
    return schema


def _title(action_id: str) -> str:
    return " ".join(part.replace("_", " ").title() for part in action_id.split("."))


_MANIFEST_ACTION_IDS: frozenset[str] = frozenset(entry["id"] for entry in action_entries())

# Manifest writes whose effect is destructive in the sense of OpenAI's plugin
# guidelines (6.3) but whose contract effect stays `write`: the contract maps
# `destructive` to a required idempotency key, which would break callers. A new
# ticket and a reply are sent to the Speko team and cannot be unsent; a rating
# replaces the earlier one.
DESTRUCTIVE_HINT_ACTION_IDS: frozenset[str] = frozenset(
    {
        "support.ticket.create",
        "support.ticket.reply",
        "support.ticket.rate",
        # Overwrites and removes entries of a list the whole workspace shares.
        "pronunciations.update",
    }
)


def manifest_action_tools() -> dict[str, ManifestActionTool]:
    """One tool per manifest action, keyed by id, in manifest order."""
    tools: dict[str, ManifestActionTool] = {}
    for entry in action_entries():
        effect = entry["effect"]
        action_id = entry["id"]
        title = _title(action_id)
        tools[action_id] = ManifestActionTool(
            name=action_id,
            title=title,
            description=entry["description"],
            parameters=_tool_input(entry),
            output_schema=_open_output_schema(entry["outputSchema"]),
            annotations=ToolAnnotations(
                title=title,
                read_only_hint=effect == "read",
                destructive_hint=(
                    effect == "destructive" or action_id in DESTRUCTIVE_HINT_ACTION_IDS
                ),
                idempotent_hint=entry["idempotency"] != "none" or effect == "read",
                open_world_hint=True,
            ),
            meta={
                "speko": {
                    "actionVersion": entry["version"],
                    "effect": effect,
                    "requiredScopes": entry["requiredScopes"],
                    "profiles": entry["profiles"],
                }
            },
            action_id=action_id,
            idempotency=entry["idempotency"],
        )
    return tools


def register_generated_action_tools(
    mcp: FastMCP,
    tools: dict[str, ManifestActionTool] | None = None,
    *,
    skip: frozenset[str] = frozenset(),
) -> None:
    """Register the manifest tools, except the ids in ``skip``.

    ``skip`` holds the ids `register_action_tools` already registered from
    the same ``tools``.
    """
    if tools is None:
        tools = manifest_action_tools()
    for action_id, tool in tools.items():
        if action_id not in skip:
            mcp.add_tool(tool)
