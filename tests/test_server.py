"""Tests for the hosted Speko MCP server."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.auth import AccessToken, MultiAuth, RemoteAuthProvider, TokenVerifier
from starlette.testclient import TestClient

import spekoai_mcp.http_client as http_client
from spekoai_mcp import __version__, profiles
from spekoai_mcp.action_tools import ACTION_TOOL_NAMES
from spekoai_mcp.apps import CONNECT_URI
from spekoai_mcp.docs_tools import DOCS_TOOL_NAMES
from spekoai_mcp.maintenance import read_status
from spekoai_mcp.profiles import (
    BUILDER_PROFILE_TOOL_NAMES,
    DEFAULT_MANIFEST_ONLY_TOOL_NAMES,
    DEFAULT_PROFILE_ENV_VAR,
)
from spekoai_mcp.server import (
    MCP_PATH,
    MCP_PROTOCOL_VERSION,
    PUBLIC_MCP_PATH,
    MCPProtocolGuard,
    create_app,
    create_public_server,
    create_server,
)
from spekoai_mcp.setup_tools import INSTALLER, SETUP_DOCS_URL, SETUP_TOOL_NAMES

LEGACY_MCP_PROTOCOL_VERSION = "2025-11-25"


class StubVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        if token != "sk_valid":
            return None
        return AccessToken(
            token=token,
            client_id="api-key:key_1",
            scopes=["gateway.keys.manage"],
            claims={"organization_id": "org_1"},
        )


class StubOAuthVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        if token != "oauth_valid":
            return None
        return AccessToken(
            token=token,
            client_id="cursor-test-client",
            scopes=["openid", "profile", "email"],
            claims={"sub": "user_1", "auth_method": "oauth"},
        )


def remote_oauth_auth() -> MultiAuth:
    return MultiAuth(
        server=RemoteAuthProvider(
            token_verifier=StubOAuthVerifier(),
            authorization_servers=["https://platform.example/api/auth"],
            base_url="https://mcp.example",
            scopes_supported=["openid", "profile", "email"],
            challenge_scopes=["openid", "profile", "email"],
        ),
        verifiers=[StubVerifier()],
        base_url="https://mcp.example",
    )


def modern_request(method: str, params: dict[str, object] | None = None) -> dict[str, object]:
    merged_params = dict(params or {})
    merged_params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
    }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": merged_params}


def modern_headers(method: str, *, token: str = "sk_valid") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        "Mcp-Method": method,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def legacy_initialize_request() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LEGACY_MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "cursor", "version": "3.17.8"},
        },
    }


def legacy_headers(*, token: str = "sk_valid") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": LEGACY_MCP_PROTOCOL_VERSION,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def legacy_initialize_headers(*, token: str = "sk_valid") -> dict[str, str]:
    headers = legacy_headers(token=token)
    headers.pop("MCP-Protocol-Version")
    return headers


async def test_server_lists_operational_and_docs_tools() -> None:
    mcp = create_server()
    names = [tool.name for tool in await mcp.list_tools()]
    assert names == ACTION_TOOL_NAMES + DEFAULT_MANIFEST_ONLY_TOOL_NAMES + DOCS_TOOL_NAMES
    assert all(not name.startswith("gateway.keys.") for name in names)
    assert all(not name.startswith("speko_") for name in names)
    assert "docs.search" in names
    assert "search_docs" not in names
    assert "create_agent" not in names
    assert "private_mcp_setup" not in names
    assert "recommended_stack" not in names
    assert "scaffold_voice_app" not in names


async def test_public_server_is_docs_and_setup_only() -> None:
    """The unauthenticated surface: docs plus the static setup card. Nothing
    that reads account data or writes."""
    mcp = create_public_server()
    names = [tool.name for tool in await mcp.list_tools()]
    assert names == DOCS_TOOL_NAMES + SETUP_TOOL_NAMES
    assert all(tool.annotations.read_only_hint is True for tool in await mcp.list_tools())
    resources = await mcp.list_resources()
    assert [str(resource.uri) for resource in resources] == [
        "spekoai://docs/index",
        CONNECT_URI,
    ]


# Wording that restates a constraint the schema already carries: bounds,
# defaults, optionality, or advice on how big to make a bounded number.
_CONSTRAINT_WORDING = re.compile(
    r"\b(default|defaults|optional|omit|minimum|maximum|at most|at least|"
    r"keep it small|raise it)\b|\d",
    re.IGNORECASE,
)


def _is_constrained(field: dict[str, object]) -> bool:
    if any(key in field for key in ("minimum", "maximum", "default", "enum")):
        return True
    variants = field.get("anyOf")
    return isinstance(variants, list) and any(
        isinstance(variant, dict) and variant.get("type") == "null" for variant in variants
    )


async def test_public_input_descriptions_do_not_restate_their_schema() -> None:
    """Constrained inputs describe meaning and effect; bounds, defaults and
    optionality stay in the schema."""
    for tool in await create_public_server().list_tools():
        for name, field in tool.parameters.get("properties", {}).items():
            if not _is_constrained(field):
                continue
            description = field.get("description") or ""
            assert description, f"{tool.name}.{name} has no description"
            assert not _CONSTRAINT_WORDING.search(description), (
                f"{tool.name}.{name} restates its schema: {description!r}"
            )


async def test_tools_expose_quality_metadata() -> None:
    tools = await create_server().list_tools()

    assert all(tool.title for tool in tools)
    assert all(tool.output_schema for tool in tools)
    assert all(tool.output_schema["type"] == "object" for tool in tools)
    assert all(tool.annotations is not None for tool in tools)

    by_name = {tool.name: tool for tool in tools}
    assert by_name["organization.get"].annotations.read_only_hint is True
    assert by_name["organization.get"].annotations.destructive_hint is False
    assert by_name["agents.create"].annotations.read_only_hint is False
    assert by_name["agents.create"].annotations.destructive_hint is False
    assert by_name["agents.delete"].annotations.destructive_hint is True
    # Overwrites and irreversible sends are destructive too (OpenAI plugin
    # guidelines 6.3): an update replaces the live agent, a call cannot be unsent.
    assert by_name["agents.update"].annotations.destructive_hint is True
    assert by_name["sessions.phone.create"].annotations.destructive_hint is True
    assert by_name["support.ticket.create"].annotations.destructive_hint is True
    assert by_name["support.ticket.get"].annotations.read_only_hint is False
    assert by_name["docs.search"].annotations.open_world_hint is False
    assert by_name["docs.search"].output_schema["properties"]["result"]["type"] == "array"


async def test_docs_resources_are_advertised() -> None:
    mcp = create_server()
    resources = await mcp.list_resources()
    assert any(str(r.uri) == "spekoai://docs/index" for r in resources)
    templates = await mcp.list_resource_templates()
    assert any(t.uri_template == "spekoai://docs/{slug}" for t in templates)


async def test_get_credit_balance_forwards_auth_and_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
            return {
                "kind": "result",
                "data": {
                    "balanceUsd": 5,
                    "currency": "USD",
                    "updatedAt": "2026-05-14T16:00:00.000Z",
                },
                "warnings": [],
                "resourceLinks": [],
            }

    class FakeAsyncClient:
        def __init__(self, *, timeout: float, follow_redirects: bool, transport: object) -> None:
            captured["timeout"] = timeout
            captured["follow_redirects"] = follow_redirects
            captured["transport"] = transport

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
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr(http_client.httpx, "AsyncClient", FakeAsyncClient)

    result = await create_server().call_tool("credits.balance.get", {})
    payload = result.structured_content or {}

    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.speko.dev/v1/actions/credits.balance.get"
    assert UUID(captured["headers"].pop("X-Speko-Invocation-Id")).version == 4
    assert captured["headers"] == {
        "Authorization": "Bearer sk_platform_test",
        "X-Speko-Source": "mcp",
        "X-Speko-MCP-Profile": "default",
        "X-Speko-Client": "unknown-mcp-client",
        "X-Speko-Action-Id": "credits.balance.get",
    }
    assert captured["json"] == {}
    assert payload == {
        "kind": "result",
        "data": {
            "balanceUsd": 5,
            "currency": "USD",
            "updatedAt": "2026-05-14T16:00:00.000Z",
        },
        "warnings": [],
        "resourceLinks": [],
    }


async def test_api_errors_become_tool_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        http_client,
        "get_access_token",
        lambda: SimpleNamespace(token="sk_platform_test"),
    )

    class FakeAsyncClient:
        def __init__(self, *, timeout: float, follow_redirects: bool, transport: object) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def request(self, *_args: object, **_kwargs: object) -> object:
            raise http_client.httpx.ConnectError("tls failed")

    monkeypatch.setattr(http_client.httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(ToolError, match="Speko API returned 0"):
        await create_server().call_tool("credits.balance.get", {})


def test_asgi_health_is_public() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.text == "OK"


def test_asgi_mcp_rejects_missing_bearer() -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers={
                key: value
                for key, value in modern_headers("server/discover").items()
                if key != "Authorization"
            },
            json=modern_request("server/discover"),
        )
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == -32001


def test_public_mcp_lists_and_reads_docs_without_authentication() -> None:
    headers = legacy_headers()
    headers.pop("Authorization")
    with TestClient(create_app(auth=StubVerifier())) as client:
        initialize = client.post(
            PUBLIC_MCP_PATH,
            headers=headers,
            json=legacy_initialize_request(),
        )
        resources = client.post(
            PUBLIC_MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
        )
        read = client.post(
            PUBLIC_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "spekoai://docs/index"},
            },
        )

    assert initialize.status_code == 200
    assert "resources" in initialize.json()["result"]["capabilities"]
    assert resources.status_code == 200
    listed = resources.json()["result"]["resources"]
    assert [entry["uri"] for entry in listed] == ["spekoai://docs/index", CONNECT_URI]
    assert listed[0]["name"] == "docs_index"
    assert listed[0]["title"] == "Speko documentation index"
    assert listed[0]["uri"] == "spekoai://docs/index"
    assert listed[0]["mimeType"] == "text/markdown"
    assert listed[0]["description"]
    assert read.status_code == 200
    content = read.json()["result"]["contents"][0]
    assert content["uri"] == "spekoai://docs/index"
    assert content["mimeType"] == "text/markdown"
    assert content["text"].startswith("# Speko documentation index")

    # The same no-auth request must not gain access to operational tools.
    with TestClient(create_app(auth=StubVerifier())) as client:
        protected = client.post(
            MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
        )
    assert protected.status_code == 401


def test_public_mcp_root_post_alias_lists_docs_without_authentication() -> None:
    headers = legacy_headers()
    headers.pop("Authorization")
    with TestClient(create_app(auth=StubVerifier())) as client:
        initialize = client.post(
            "/",
            headers=headers,
            json=legacy_initialize_request(),
        )
        tools = client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        resources = client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        )

    assert initialize.status_code == 200
    assert initialize.json()["result"]["serverInfo"]["name"] == "speko"
    assert tools.status_code == 200
    assert [tool["name"] for tool in tools.json()["result"]["tools"]] == (
        DOCS_TOOL_NAMES + SETUP_TOOL_NAMES
    )
    assert resources.status_code == 200
    assert resources.json()["result"]["resources"][0]["uri"] == "spekoai://docs/index"

    # GET / stays human-facing: a 200 setup page, not a redirect, because the
    # origin is the audio player's widget domain and Manufact's
    # `view-domain-responds` check fails a 3xx.
    with TestClient(create_app(auth=StubVerifier()), follow_redirects=False) as client:
        landing = client.get("/")
        head = client.head("/")
    assert landing.status_code == 200
    assert landing.headers["content-type"].startswith("text/html")
    assert 'http-equiv="refresh"' not in landing.text
    assert f'href="{SETUP_DOCS_URL}"' in landing.text
    assert head.status_code == 200


def _page_text(page: str) -> str:
    """The page as a crawler that strips tags reads it."""
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))


@pytest.mark.parametrize(
    ("base_url", "origin"),
    [
        (None, "https://mcp.speko.ai"),
        ("https://mcp.speko.ai", "https://mcp.speko.ai"),
        ("https://chatgpt.speko.ai/", "https://chatgpt.speko.ai"),
    ],
)
def test_root_page_publishes_connection_steps_for_its_own_host(
    monkeypatch: pytest.MonkeyPatch, base_url: str | None, origin: str
) -> None:
    if base_url is None:
        monkeypatch.delenv("SPEKOAI_MCP_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("SPEKOAI_MCP_BASE_URL", base_url)
    with TestClient(create_app(auth=StubVerifier()), follow_redirects=False) as client:
        page = client.get("/").text
    text = _page_text(page)

    # Manufact's "Setup instructions at MCP URL" check passes pages that print
    # the reviewed URL itself as its own token; a page that showed only
    # `<origin>/mcp` failed it (mcp.resend.com, 2026-10-24).
    assert re.search(re.escape(origin) + r"(?![\w/.-])", text)
    assert f"{origin}/mcp" in text
    assert f"claude mcp add --transport http speko {origin}/mcp" in text
    assert f'url = "{origin}/mcp"' in text
    assert INSTALLER in text
    assert "Bearer <key>" in text  # escaped in the HTML, readable as text
    assert "Bearer <key>" not in page


def test_asgi_mcp_auth_path_is_not_mounted() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/mcp-auth")
    assert response.status_code == 404


def test_asgi_mcp_rejects_invalid_api_key() -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("server/discover", token="sk_invalid"),
            json=modern_request("server/discover"),
        )
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


def test_asgi_serves_glama_manifest() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/.well-known/glama.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["$schema"] == "https://glama.ai/mcp/schemas/connector.json"
    assert body["maintainers"][0]["email"] == "abat@speko.ai"


def test_asgi_serves_muse_challenge() -> None:
    token = "b966c6ce36cf0f1e666625975633a4bdeb077d59e6d28cd505f81fed8bc4b09e"
    with TestClient(create_app()) as client:
        response = client.get(f"/.well-known/muse-challenge/{token}", follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.content == f"muse-challenge={token}".encode()


def test_asgi_publishes_oauth_resource_metadata_but_keeps_as_external() -> None:
    with TestClient(create_app(auth=remote_oauth_auth())) as client:
        metadata = client.get("/.well-known/oauth-protected-resource/mcp")
        assert metadata.status_code == 200
        assert metadata.json() == {
            "resource": "https://mcp.example/mcp",
            "authorization_servers": ["https://platform.example/api/auth"],
            "scopes_supported": ["openid", "profile", "email"],
            "bearer_methods_supported": ["header"],
        }
        for path in ["/.well-known/oauth-authorization-server", "/authorize", "/token"]:
            assert client.get(path).status_code == 404


def test_oauth_challenge_points_clients_to_protected_resource_metadata() -> None:
    with TestClient(create_app(auth=remote_oauth_auth())) as client:
        response = client.post(
            MCP_PATH,
            headers={
                key: value
                for key, value in modern_headers("server/discover").items()
                if key != "Authorization"
            },
            json=modern_request("server/discover"),
        )
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert (
        'resource_metadata="https://mcp.example/.well-known/oauth-protected-resource/mcp"'
        in challenge
    )
    assert 'scope="openid profile email"' in challenge


def test_legacy_oauth_initialize_gets_json_challenge() -> None:
    headers = legacy_initialize_headers()
    headers.pop("Authorization")
    with TestClient(create_app(auth=remote_oauth_auth())) as client:
        response = client.post(
            MCP_PATH,
            headers=headers,
            json=legacy_initialize_request(),
        )
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == -32001
    challenge = response.headers["www-authenticate"]
    assert (
        'resource_metadata="https://mcp.example/.well-known/oauth-protected-resource/mcp"'
        in challenge
    )
    assert 'scope="openid profile email"' in challenge


def _assert_server_identity(info: dict[str, object]) -> None:
    """Directories (Manufact's catalog among them) score these fields."""
    assert info["name"] == "speko"
    assert info["title"] == "Speko"
    assert info["description"]
    # The package's own version, not fastmcp's (the default when unset).
    assert info["version"] == __version__
    assert info["websiteUrl"] == "https://docs.speko.ai"
    icons = info["icons"]
    assert isinstance(icons, list)
    assert {"src": "https://speko.com/icon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]} in (
        icons
    )


def test_browser_clients_can_preflight_and_read_the_oauth_challenge() -> None:
    """A browser MCP client (Manufact's catalog review, a web inspector) must
    preflight `/mcp` and read the 401's challenge, or it never starts OAuth.
    The preflight used to hit the POST-only guard and get a 405.
    """
    origin = "https://manufact.com"
    with TestClient(create_app(auth=StubVerifier())) as client:
        preflight = client.options(
            MCP_PATH,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type,mcp-protocol-version",
            },
        )
        challenge = client.post(
            MCP_PATH,
            headers={
                "Origin": origin,
                **{
                    key: value
                    for key, value in modern_headers("server/discover").items()
                    if key != "Authorization"
                },
            },
            json=modern_request("server/discover"),
        )
        authorized = client.post(
            MCP_PATH,
            headers={"Origin": origin, **modern_headers("server/discover")},
            json=modern_request("server/discover"),
        )

    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "*"
    assert "POST" in preflight.headers["access-control-allow-methods"]
    assert "authorization" in preflight.headers["access-control-allow-headers"].lower()
    # Bearer tokens, never cookies: credentials stay off with a wildcard origin.
    assert "access-control-allow-credentials" not in preflight.headers

    assert challenge.status_code == 401
    assert challenge.headers["access-control-allow-origin"] == "*"
    exposed = challenge.headers["access-control-expose-headers"].lower()
    assert "www-authenticate" in exposed
    assert challenge.headers["www-authenticate"].startswith("Bearer")

    assert authorized.status_code == 200
    assert authorized.headers["access-control-allow-origin"] == "*"


def test_both_endpoints_advertise_the_speko_identity() -> None:
    public_headers = legacy_headers()
    public_headers.pop("Authorization")
    with TestClient(create_app(auth=StubVerifier())) as client:
        discover = client.post(
            MCP_PATH,
            headers=modern_headers("server/discover"),
            json=modern_request("server/discover"),
        )
        public = client.post("/", headers=public_headers, json=legacy_initialize_request())

    # The modern protocol carries serverInfo in discover's `_meta`. Both
    # endpoints present the same Speko identity.
    authenticated_info = discover.json()["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
    public_info = public.json()["result"]["serverInfo"]
    _assert_server_identity(authenticated_info)
    _assert_server_identity(public_info)
    assert public_info["description"] == authenticated_info["description"]


def test_modern_discover_is_json_only_and_sessionless() -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("server/discover"),
            json=modern_request("server/discover"),
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in response.headers
    body = response.json()
    assert body["result"]["supportedVersions"] == [MCP_PROTOCOL_VERSION]


def test_modern_tools_list_needs_no_initialize() -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("tools/list"),
            json=modern_request("tools/list"),
        )
    assert response.status_code == 200
    assert any(tool["name"] == "organization.get" for tool in response.json()["result"]["tools"])
    assert "mcp-session-id" not in response.headers


def test_modern_tool_call_needs_no_initialize() -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        headers = modern_headers("tools/call")
        headers["Mcp-Name"] = "docs.search"
        response = client.post(
            MCP_PATH,
            headers=headers,
            json=modern_request(
                "tools/call",
                {"name": "docs.search", "arguments": {"query": "voice agent"}},
            ),
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "result" in response.json()
    assert "mcp-session-id" not in response.headers


@pytest.mark.parametrize(
    ("auth", "token"),
    [
        (StubVerifier(), "sk_valid"),
        (remote_oauth_auth(), "oauth_valid"),
    ],
)
def test_legacy_cursor_sequence_is_authenticated_and_sessionless(
    auth: TokenVerifier | MultiAuth,
    token: str,
) -> None:
    initialize_headers = legacy_initialize_headers(token=token)
    initialize_headers["User-Agent"] = "Cursor/3.17.8"
    with TestClient(create_app(auth=auth)) as client:
        initialize = client.post(
            MCP_PATH,
            headers=initialize_headers,
            json=legacy_initialize_request(),
        )
        initialized = client.post(
            MCP_PATH,
            headers=legacy_headers(token=token),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        tools_list = client.post(
            MCP_PATH,
            headers=legacy_headers(token=token),
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        tool_call = client.post(
            MCP_PATH,
            headers=legacy_headers(token=token),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "docs.search", "arguments": {"query": "voice agent"}},
            },
        )

    assert initialize.status_code == 200
    assert initialize.json()["result"]["protocolVersion"] == LEGACY_MCP_PROTOCOL_VERSION
    assert initialized.status_code == 202
    assert tools_list.status_code == 200
    assert any(tool["name"] == "organization.get" for tool in tools_list.json()["result"]["tools"])
    assert tool_call.status_code == 200
    assert "result" in tool_call.json()
    assert all(
        "mcp-session-id" not in response.headers
        for response in (initialize, initialized, tools_list, tool_call)
    )


def test_legacy_success_emits_sanitized_compatibility_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user_agent = "Cursor/3.17.8 " + "x" * 200
    headers = legacy_initialize_headers()
    headers["User-Agent"] = user_agent
    with caplog.at_level(logging.INFO, logger="spekoai_mcp.server"):
        with TestClient(create_app(auth=StubVerifier())) as client:
            response = client.post(
                MCP_PATH,
                headers=headers,
                json=legacy_initialize_request(),
            )

    assert response.status_code == 200
    events = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "mcp_legacy_protocol_request_accepted"
    ]
    assert len(events) == 1
    assert events[0].protocol_era == "legacy"
    assert events[0].user_agent == user_agent[:128]


def test_legacy_telemetry_replaces_user_agent_control_characters() -> None:
    scope = {"headers": [(b"user-agent", b"Cursor/3.17.8\x00private\nvalue")]}
    assert MCPProtocolGuard._sanitized_user_agent(scope) == "Cursor/3.17.8?private?value"


def test_invalid_deployment_profile_fails_during_app_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "costumer")

    with pytest.raises(RuntimeError, match=DEFAULT_PROFILE_ENV_VAR):
        create_app(auth=StubVerifier())


@pytest.mark.parametrize(
    ("deployment_profile", "expected_names"),
    [
        (None, None),
        ("builder", BUILDER_PROFILE_TOOL_NAMES),
    ],
)
def test_tool_profiles_match_in_both_protocol_eras(
    deployment_profile: str | None,
    expected_names: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if deployment_profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, deployment_profile)
    with TestClient(create_app(auth=StubVerifier())) as client:
        modern = client.post(
            MCP_PATH,
            headers=modern_headers("tools/list"),
            json=modern_request("tools/list"),
        )
        legacy = client.post(
            MCP_PATH,
            headers=legacy_headers(),
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )

    assert modern.status_code == legacy.status_code == 200
    modern_names = [tool["name"] for tool in modern.json()["result"]["tools"]]
    legacy_names = [tool["name"] for tool in legacy.json()["result"]["tools"]]
    assert legacy_names == modern_names
    if expected_names is not None:
        assert legacy_names == expected_names
    assert "mcp-session-id" not in modern.headers
    assert "mcp-session-id" not in legacy.headers


def test_requests_are_independent_across_app_instances() -> None:
    responses = []
    for _ in range(2):
        with TestClient(create_app(auth=StubVerifier())) as client:
            responses.append(
                client.post(
                    MCP_PATH,
                    headers=modern_headers("server/discover"),
                    json=modern_request("server/discover"),
                )
            )
    assert [response.status_code for response in responses] == [200, 200]
    assert all("mcp-session-id" not in response.headers for response in responses)


def test_malformed_modern_envelope_is_rejected() -> None:
    request = modern_request("server/discover")
    request["params"] = {"_meta": {}}
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("server/discover"),
            json=request,
        )
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == -32602


def test_modern_header_envelope_version_mismatch_is_rejected() -> None:
    request = modern_request("server/discover")
    request["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = (
        LEGACY_MCP_PROTOCOL_VERSION
    )
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("server/discover"),
            json=request,
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32020


def test_unsupported_modern_version_is_rejected() -> None:
    requested = "2099-01-01"
    request = modern_request("server/discover")
    request["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = requested
    headers = modern_headers("server/discover")
    headers["MCP-Protocol-Version"] = requested
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(MCP_PATH, headers=headers, json=request)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32022
    assert response.json()["error"]["data"] == {
        "supported": [MCP_PROTOCOL_VERSION],
        "requested": requested,
    }


def test_protocol_guard_rejects_session_id() -> None:
    headers = legacy_headers()
    headers["Mcp-Session-Id"] = "legacy-session"
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(
            MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32020


def test_protocol_guard_rejects_duplicate_version_header() -> None:
    headers = list(modern_headers("server/discover").items())
    headers.append(("MCP-Protocol-Version", MCP_PROTOCOL_VERSION))
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.post(MCP_PATH, headers=headers, json=modern_request("server/discover"))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32020


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_mcp_allows_post_only(method: str) -> None:
    with TestClient(create_app(auth=StubVerifier())) as client:
        response = client.request(method, MCP_PATH, headers=modern_headers("server/discover"))
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    assert response.headers["content-type"].startswith("application/json")


_STUDIO_SCOPES = {
    "studio.projects.create": "speko:write",
    "studio.projects.get": "speko:read",
    "studio.projects.list": "speko:read",
    "studio.lines.update": "speko:write",
    "studio.imports.start": "speko:execute",
    "studio.takes.make": "speko:execute",
    "studio.renders.join": "speko:execute",
}


class StudioVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        claims = {"auth_method": "api_key"} if token.startswith("sk_") else {"sub": "user_1"}
        return AccessToken(
            token=token,
            client_id="studio-test",
            scopes=sorted(set(_STUDIO_SCOPES.values())),
            claims=claims,
        )


@pytest.mark.parametrize("token", ["sk_valid", "oauth_valid"])
def test_studio_customer_tools_relay_over_http(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")
    monkeypatch.setenv("SPEKOAI_MCP_DELEGATION_SECRET", "test-only-" * 4)
    calls: list[httpx.Request] = []
    project = {"projectId": "sproj_0123456789abcdef"}
    url = f"https://dashboard.test/studio/projects/{project['projectId']}"
    job_id = "00000000-0000-4000-8000-000000000001"
    inputs = {
        "studio.projects.create": {"script": "Hello."},
        "studio.projects.get": {**project, "jobId": job_id},
        "studio.projects.list": {},
        "studio.lines.update": {
            **project, "lineId": "blk_0123456789abcdef", "baseRevision": 1, "text": "Hi."
        },
        "studio.imports.start": {
            **project, "source": {"type": "text", "text": "Hello."}, "cast": False
        },
        "studio.takes.make": {**project, "scope": {"type": "project"}},
        "studio.renders.join": {
            **project, "selectedTakes": True, "targetLufs": -16, "truePeakDbtp": -1
        },
    }

    def platform(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if _STUDIO_SCOPES[request.headers["X-Speko-Action-Id"]] == "speko:execute":
            return httpx.Response(200, json={
                **project, "kind": "operation", "jobId": job_id, "operationId": job_id,
                "status": "queued", "pollAfterMs": 2000, "projectUrl": url,
            })
        return httpx.Response(200, json={
            "kind": "result", "data": {**project, "projectUrl": url},
            "warnings": [], "resourceLinks": [],
        })

    monkeypatch.setattr(http_client, "_TEST_TRANSPORT", httpx.MockTransport(platform))
    with TestClient(create_app(auth=StudioVerifier())) as client:
        listing = client.post(
            MCP_PATH,
            headers=modern_headers("tools/list", token=token),
            json=modern_request("tools/list"),
        ).json()["result"]["tools"]
        studio = {t["name"]: t for t in listing if t["name"].startswith("studio.")}
        assert studio.keys() == inputs.keys() == _STUDIO_SCOPES.keys()
        for name, body in inputs.items():
            writes = _STUDIO_SCOPES[name] != "speko:read"
            schema = studio[name]["inputSchema"]
            assert schema["type"] == "object"
            assert ("idempotencyKey" in schema.get("required", [])) is writes
            key = f"retry-{name}" if writes else None
            arguments = {**body, "idempotencyKey": key} if writes else body
            for _ in range(2 if writes else 1):
                before = len(calls)
                result = client.post(
                    MCP_PATH,
                    headers={**modern_headers("tools/call", token=token), "Mcp-Name": name},
                    json=modern_request("tools/call", {"name": name, "arguments": arguments}),
                ).json()["result"]
                assert not result.get("isError"), result
                assert url in result["content"][0]["text"]
                assert len(calls) == before + 1
                request = calls[-1]
                assert request.method == "POST"
                assert request.url.path == f"/v1/actions/{name}"
                assert request.headers["X-Speko-Source"] == "mcp"
                assert request.headers["X-Speko-MCP-Profile"] == "customer"
                assert request.headers["X-Speko-Action-Id"] == name
                assert request.headers.get("Idempotency-Key") == key
                assert json.loads(request.content) == body
                bearer = request.headers["Authorization"]
                if token.startswith("sk_"):
                    assert bearer == f"Bearer {token}"
                else:
                    assert bearer.startswith("Bearer ") and token not in bearer


@pytest.mark.parametrize("profile", [None, *sorted(profiles.KNOWN_PROFILES)])
async def test_studio_profile_access(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> None:
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)
    mcp = create_server()
    names = {t.name for t in await mcp.list_tools() if t.name.startswith("studio.")}
    served = profile == "customer"
    assert names == (set(_STUDIO_SCOPES) if served else set())
    for name in _STUDIO_SCOPES:
        assert profiles.profile_serves_tool(name, profile) is served
        if not served:
            with pytest.raises(NotFoundError, match="Unknown tool"):
                await mcp.call_tool(name, {"idempotencyKey": "test-key"})


@pytest.mark.parametrize("auth_method", ["api_key", "oauth"])
@pytest.mark.parametrize("scope", ["speko:read", "speko:write", "speko:execute", "openid", None])
async def test_studio_requires_the_granted_scope(
    monkeypatch: pytest.MonkeyPatch, auth_method: str, scope: str | None
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")
    token = SimpleNamespace(scopes=[scope] if scope else [], claims={"auth_method": auth_method})
    monkeypatch.setattr(profiles, "get_access_token", lambda: token)
    mcp = create_server()
    listed = {t.name for t in await mcp.list_tools() if t.name.startswith("studio.")}
    assert listed == {name for name, required in _STUDIO_SCOPES.items() if scope == required}
    for name in _STUDIO_SCOPES.keys() - listed:
        with pytest.raises(NotFoundError, match="Unknown tool"):
            await mcp.call_tool(name, {"idempotencyKey": "test-key"})


@pytest.mark.parametrize("key", [None, "", "a" * 201, "a\nb", 1])
async def test_studio_never_invents_or_truncates_a_retry_key(
    monkeypatch: pytest.MonkeyPatch, key: object
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")
    args = {"projectId": "sproj_0123456789abcdef", "scope": {"type": "project"}}
    if key is not None:
        args["idempotencyKey"] = key
    with pytest.raises(ToolError, match="idempotencyKey"):
        await create_server().call_tool("studio.takes.make", args)


# The real gate, captured at import: the autouse `studio_on` fixture patches the
# module attribute the middleware calls.
_real_session_has_studio = profiles.session_has_studio


async def test_studio_tools_are_not_listed_without_studio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, "customer")

    async def off() -> bool:
        return False

    monkeypatch.setattr(profiles, "session_has_studio", off)
    names = {t.name for t in await create_server().list_tools()}
    assert not {name for name in names if name.startswith("studio.")}
    assert "capabilities.search" in names


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"features": {"studio": {"enabled": True}}}, True),
        ({"features": {"studio": {"enabled": False}}}, False),
        ({"features": {}}, False),
        ({}, False),
        (http_client.SpekoApiError(503, "Unavailable"), False),
    ],
)
async def test_session_has_studio_reads_the_workspace_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, reply: object, expected: bool
) -> None:
    token = SimpleNamespace(scopes=["speko:read"], claims={"sub": "user_1"})
    monkeypatch.setattr(profiles, "get_access_token", lambda: token)

    async def organization(method: str, path: str, body: object = None) -> object:
        assert (method, path) == ("GET", "/v1/organization")
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(http_client, "call_speko_api", organization)
    assert await _real_session_has_studio() is expected


async def test_session_has_studio_hides_studio_after_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = SimpleNamespace(scopes=["speko:read"], claims={"sub": "user_1"})
    monkeypatch.setattr(profiles, "get_access_token", lambda: token)
    monkeypatch.setattr(profiles, "STUDIO_LOOKUP_DEADLINE_S", 0.01)

    async def slow(method: str, path: str, body: object = None) -> object:
        await asyncio.sleep(5)
        return {"features": {"studio": {"enabled": True}}}

    monkeypatch.setattr(http_client, "call_speko_api", slow)
    assert await _real_session_has_studio() is False


async def test_session_has_studio_is_off_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profiles, "get_access_token", lambda: None)
    assert await _real_session_has_studio() is False


_MOVING = (
    "Speko is moving. This request was not started. Please try again in a few minutes. "
    "Do not retry automatically."
)


def _call_balance(client: TestClient) -> httpx.Response:
    name = "credits.balance.get"
    return client.post(
        MCP_PATH,
        headers={**modern_headers("tools/call"), "Mcp-Name": name},
        json=modern_request("tools/call", {"name": name, "arguments": {}}),
    )


def _assert_refusal(response: httpx.Response) -> None:
    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == 1
    assert payload["result"]["isError"] is True
    assert payload["result"]["content"] == [{"type": "text", "text": _MOVING}]


@pytest.mark.parametrize("phase", ["draining", "held", None])
def test_closed_before_auth(monkeypatch: pytest.MonkeyPatch, phase: str | None) -> None:
    from spekoai_mcp import maintenance

    async def read(client=None):
        return {"phase": phase, "generation": 7, "accepting": False} if phase else None

    async def unexpected(*args, **kwargs):
        pytest.fail("closed requests must not verify keys or dispatch")

    monkeypatch.setattr(maintenance, "read_status", read)
    monkeypatch.setattr(StubVerifier, "verify_token", unexpected)
    monkeypatch.setattr(http_client, "_send", unexpected)
    with TestClient(create_app(auth=remote_oauth_auth())) as client:
        _assert_refusal(_call_balance(client))
        assert client.get("/health").status_code == 200
        status = client.get("/maintenance")
        assert status.status_code == (200 if phase else 503)
        assert status.headers["cache-control"] == "no-store"
        assert status.json()["phase"] == phase
        for response in (
            client.get("/.well-known/oauth-protected-resource/mcp"),
            client.post(MCP_PATH, headers=legacy_headers(), json=legacy_initialize_request()),
            client.post(MCP_PATH, content=b"bad json"),
        ):
            assert response.status_code == 503
            assert response.headers["retry-after"] == "60"
            assert response.json()["code"] == "PLATFORM_MAINTENANCE"
            assert "www-authenticate" not in response.headers


def test_key_lookup_503_never_challenges(monkeypatch: pytest.MonkeyPatch) -> None:
    from spekoai_mcp.auth import SpekoApiKeyVerifier

    async def unavailable(*args, **kwargs):
        return httpx.Response(503, json={"code": "PLATFORM_MAINTENANCE"})

    monkeypatch.setattr(httpx.AsyncClient, "get", unavailable)
    auth = MultiAuth(
        server=remote_oauth_auth().server,
        verifiers=[SpekoApiKeyVerifier()],
        base_url="https://mcp.example",
    )
    with TestClient(create_app(auth=auth)) as client:
        response = client.post(
            MCP_PATH,
            headers=modern_headers("tools/list", token="sk_lookup"),
            json=modern_request("tools/list"),
        )
        assert response.status_code == 503
        assert "www-authenticate" not in response.headers
        assert response.json()["code"] == "PLATFORM_MAINTENANCE"
        assert client.post(MCP_PATH, json=legacy_initialize_request()).status_code == 401


def test_transition_during_auth_stops_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from spekoai_mcp import maintenance

    now = 0.0

    class SlowVerifier(StubVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            nonlocal now
            now += 2
            # Another request starts a refresh while verification is pending.
            await maintenance.require_open()
            await maintenance.reader._inflight
            return await super().verify_token(token)

    async def read(client=None):
        return {"phase": "open" if not now else "draining", "ageMs": 0}

    async def unexpected(*args, **kwargs):
        pytest.fail("no upstream tool request")

    monkeypatch.setattr(maintenance, "read_status", read)
    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(http_client, "_send", unexpected)
    with TestClient(create_app(auth=SlowVerifier())) as client:
        _assert_refusal(_call_balance(client))


def test_open_and_upstream_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from spekoai_mcp import maintenance

    reads = 0
    calls = 0

    async def read(client=None):
        nonlocal reads
        reads += 1
        return {"phase": "open", "ageMs": 0}

    def platform(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["authorization"] == "Bearer sk_valid"
        if calls == 1:
            return httpx.Response(200, json={
                "kind": "result",
                "data": {
                    "balanceUsd": 42, "currency": "USD", "updatedAt": "2026-05-14T16:00:00.000Z",
                },
                "warnings": [],
                "resourceLinks": [],
            })
        return httpx.Response(503, json={"code": "PLATFORM_MAINTENANCE", "error": "moving"})

    monkeypatch.setattr(maintenance, "REFRESH_SECONDS", 3600)
    monkeypatch.setattr(maintenance, "read_status", read)
    monkeypatch.setattr(http_client, "_TEST_TRANSPORT", httpx.MockTransport(platform))
    with TestClient(create_app(auth=StubVerifier())) as client:
        result = _call_balance(client).json()["result"]
        assert not result.get("isError")
        assert result["structuredContent"]["data"]["balanceUsd"] == 42
        _assert_refusal(_call_balance(client))
    assert reads == 1
    assert calls == 2


async def test_router_refusal_has_no_payment_prompt_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def router(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(503, json={"error": {"code": "PLATFORM_MAINTENANCE"}})

    monkeypatch.setattr(http_client, "_TEST_TRANSPORT", httpx.MockTransport(router))
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_valid")
    with pytest.raises(ToolError) as error:
        await create_server().call_tool(
            "audio.synthesize", {"body": {"text": "Hello", "intent": {"language": "en"}}}
        )
    assert str(error.value) == _MOVING
    assert calls == ["/v1/tts/speech"]


@pytest.mark.parametrize("callers", [1, 10])
async def test_one_shared_get_after_five_minutes_idle(monkeypatch, callers) -> None:
    from spekoai_mcp import maintenance

    now = 0.0
    gets = []

    async def get(client, url, *, headers):
        gets.append(now)
        await asyncio.sleep(0)
        return httpx.Response(200, json={
            "phase": "open", "generation": 1, "accepting": True, "ageMs": 0,
        })

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read_status)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with maintenance.reader.lifespan():
        await maintenance.require_open()
        now = 300
        await asyncio.gather(*(maintenance.require_open() for _ in range(callers)))
        assert gets == [0, 300]


async def test_disconnecting_caller_does_not_cancel_shared_read(monkeypatch) -> None:
    from spekoai_mcp import maintenance

    started = asyncio.Event()
    release = asyncio.Event()
    reads = 0

    async def read(client):
        nonlocal reads
        reads += 1
        started.set()
        await release.wait()
        return {"phase": "open", "ageMs": 0}

    monkeypatch.setattr(maintenance, "read_status", read)
    first = asyncio.create_task(maintenance.require_open())
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(maintenance.require_open())
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await second
    assert reads == 1


async def test_last_open_survives_failed_refreshes_only_until_expiry(monkeypatch) -> None:
    from spekoai_mcp import maintenance

    now = 0.0
    reads = 0

    async def read(client):
        nonlocal now, reads
        reads += 1
        if reads == 1:
            now += 1.2
            return {"phase": "open", "ageMs": 500}
        if reads == 2:
            raise asyncio.TimeoutError
        if reads == 3:
            return None
        return {"phase": "open", "ageMs": 0}

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read)
    await maintenance.require_open()
    now = 58
    await maintenance.require_open()
    await maintenance.reader._inflight
    now = 59.49
    await maintenance.require_open()
    assert reads == 2
    now = 59.5
    with pytest.raises(ToolError, match="Speko is moving"):
        await maintenance.require_open()
    await maintenance.require_open()
    assert reads == 4


async def test_fresh_open_never_waits_and_held_survives_failed_refresh(monkeypatch) -> None:
    from spekoai_mcp import maintenance

    now = 0.0
    refreshing = asyncio.Event()
    release = asyncio.Event()
    reads = 0

    async def read(client):
        nonlocal reads
        reads += 1
        if reads == 2:
            refreshing.set()
            await release.wait()
            return {"phase": "held"}
        if reads == 3:
            return None
        return {"phase": "open", "ageMs": 0}

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read)
    await maintenance.require_open()
    now = 2
    await asyncio.wait_for(maintenance.require_open(), timeout=1)
    await asyncio.wait_for(refreshing.wait(), timeout=1)
    await asyncio.wait_for(maintenance.require_open(), timeout=1)
    assert reads == 2
    release.set()
    await maintenance.reader._inflight
    with pytest.raises(ToolError, match="Speko is moving"):
        await maintenance.require_open()
    await maintenance.require_open()
    assert reads == 4


async def test_refresh_suspended_across_idle_does_not_refuse_next_request(monkeypatch) -> None:
    from spekoai_mcp import maintenance

    now = 0.0
    refreshing = asyncio.Event()
    starts = []

    async def read(client):
        starts.append(now)
        if now == 2:
            refreshing.set()
            await asyncio.Event().wait()
        return {"phase": "open", "ageMs": 0}

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read)
    await maintenance.require_open()
    now = 2
    await maintenance.require_open()
    await asyncio.wait_for(refreshing.wait(), timeout=1)
    now = 302
    await asyncio.wait_for(maintenance.require_open(), timeout=1)
    assert starts == [0, 2, 302]


@pytest.mark.parametrize("status", [302, 304, 404, 500, 200, "timeout", "offline"])
async def test_only_an_absent_route_counts_as_open_without_a_snapshot(monkeypatch, status) -> None:
    from spekoai_mcp import maintenance

    async def get(client, url, *, headers):
        assert not client.follow_redirects
        if status == "timeout":
            raise httpx.ReadTimeout("timeout")
        if status == "offline":
            raise httpx.ConnectError("offline")
        return httpx.Response(status, text="no snapshot")

    monkeypatch.setattr(maintenance, "read_status", read_status)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    if status in (302, 304, 404):
        await maintenance.require_open()
    else:
        with pytest.raises(ToolError, match="Speko is moving"):
            await maintenance.require_open()


@pytest.mark.parametrize(("age", "delay"), [(0, 60), (59_900, 0.11)])
async def test_late_open_stops_router_before_post(monkeypatch, age, delay) -> None:
    from spekoai_mcp import maintenance

    now = 0.0

    async def read(client=None):
        nonlocal now
        now += delay
        return {"phase": "open", "ageMs": age}

    async def unexpected(*args, **kwargs):
        pytest.fail("expired admission must not reach Router")

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read)
    monkeypatch.setattr(maintenance, "reader", maintenance.PhaseReader())
    monkeypatch.setattr(http_client, "post_router_speech", unexpected)
    monkeypatch.setattr(http_client, "router_bearer_token", lambda: "sk_valid")
    from spekoai_mcp.action_tools import synthesize_speech

    with pytest.raises(ToolError, match="Speko is moving"):
        await synthesize_speech({"text": "Hello"})


@pytest.mark.parametrize("speech", [True, False])
@pytest.mark.parametrize("next_phase", ["open", "held", None])
async def test_router_rechecks_before_reconnect(monkeypatch, speech, next_phase) -> None:
    from spekoai_mcp import maintenance

    keys = []
    now = 0.0

    async def read(client=None):
        if not keys:
            return {"phase": "open", "ageMs": 59_900}
        return {"phase": next_phase, "ageMs": 0} if next_phase else None

    async def router(request):
        nonlocal now
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            now += 0.2
            raise httpx.ConnectTimeout("not sent", request=request)
        return httpx.Response(200, json={"text": "done"})

    monkeypatch.setattr(maintenance, "monotonic", lambda: now)
    monkeypatch.setattr(maintenance, "read_status", read)
    monkeypatch.setattr(http_client, "_TEST_TRANSPORT", httpx.MockTransport(router))
    monkeypatch.setattr(maintenance, "reader", maintenance.PhaseReader())
    await maintenance.require_open()
    call = (
        http_client.post_router_speech({}, token="sk_valid")
        if speech
        else http_client.post_router_transcription(b"audio", request_payload={}, token="sk_valid")
    )
    if next_phase == "open":
        await call
        assert len(keys) == 2 and keys[0] == keys[1]
    else:
        with pytest.raises(ToolError, match="Speko is moving"):
            await call
        assert len(keys) == 1


async def test_status_read_is_public_and_validates_the_snapshot(monkeypatch) -> None:
    monkeypatch.setenv("SPEKOAI_API_URL", "https://api.example/")
    payload = {"phase": "open", "generation": 3, "ageMs": 500, "accepting": True}

    async def get(client, url, *, headers):
        assert url == "https://api.example/maintenance"
        assert headers == {"Cache-Control": "no-cache"}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert await read_status() == payload
    payload["ageMs"] = None
    assert await read_status() is None
    payload["ageMs"] = 0
    payload["accepting"] = False
    assert await read_status() is None
