"""Authenticated Speko API relay for hosted MCP action tools."""

from __future__ import annotations

import json
import os
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import Any, NoReturn
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

import httpx
from fastmcp.server.dependencies import get_access_token

from spekoai_mcp.attribution import invocation_headers, mark_receiver
from spekoai_mcp.delegation import DelegationError, platform_bearer_token

DEFAULT_API_BASE = "https://api.speko.dev"
DEFAULT_ROUTER_BASE = "https://router.speko.dev"

_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None
_CURRENT_ACTION_ID: ContextVar[str | None] = ContextVar("speko_mcp_action_id", default=None)

# The inbound MCP client's User-Agent, forwarded to Platform so analytics can
# name the HARNESS (Claude Code, Cursor, …) rather than only the auth identity.
#
# A ContextVar rather than a parameter for the same reason _CURRENT_ACTION_ID is
# one: the value is set once per request by the ASGI middleware and has to reach
# _platform_headers through every tool handler in between, generated and
# handwritten alike, without threading an argument through all of them. The
# server runs stateless_http=True, so there is no session to hang it on.
_CURRENT_CLIENT_UA: ContextVar[str | None] = ContextVar("speko_mcp_client_ua", default=None)

# What the harness says about itself beyond the User-Agent: Anthropic's
# `x-anthropic-client` surface header (ClaudeCode, ClaudeAI, Cowork), bound at
# the ASGI edge beside the UA, and the MCP `clientInfo` from a tool call's
# `_meta`, bound per call. Forwarded raw so Platform can learn the real values
# before anything classifies on them. Each maps Platform header -> value, with
# empty values already dropped.
_CURRENT_ANTHROPIC_CLIENT: ContextVar[str | None] = ContextVar(
    "speko_mcp_anthropic_client", default=None
)
_CURRENT_CLIENT_INFO: ContextVar[dict[str, str] | None] = ContextVar(
    "speko_mcp_client_info", default=None
)

ANTHROPIC_CLIENT_MAX_LENGTH = 64
CLIENT_INFO_NAME_MAX_LENGTH = 128
CLIENT_INFO_VERSION_MAX_LENGTH = 64


class SpekoAuthError(RuntimeError):
    """Raised when a private MCP tool is called without MCP auth."""


INSUFFICIENT_CREDITS_CODE = "INSUFFICIENT_CREDITS"

# Where a workspace owner adds credit or picks a plan. The hosted dashboard, not
# the API host: every out-of-credit message points here so the model has one
# concrete next step to hand the user instead of "inspect the response details".
# `from=mcp` opens the page on the plans tab meant for MCP users; MCP-issued
# top-up links redirect to the same address.
BILLING_URL = "https://platform.speko.ai/settings/billing?from=mcp"
# Allow-list so an error body can never put an arbitrary link in front of the user.
_TOP_UP_URL_HOSTS = frozenset({urlsplit(BILLING_URL).hostname, "platform-staging.speko.dev"})
# A whole-string match, not urlsplit: urlsplit reads `https://evil\@host/...`
# as `host` while browsers open `evil`.
_TOP_UP_URL = re.compile(
    r"https://([A-Za-z0-9.-]+)/v1/public/top-up/[A-Za-z0-9._-]+(?:\?amount=[0-9]+)?"
)

# The direct Stripe Checkout tool, for an amount the user names. Payment
# refusals used to name it when the session had no top-up link tool: when an
# agent gave a checkout link, 84% of workspaces paid within a day (prod
# 2026-10-12..25), but only 18% of workspaces blocked by a 402 were ever given
# one. Refusals now send the user to the billing page instead, where the plans
# are (`payment.how_to_pay`); the tool itself is unchanged, and
# `payment.PRICING_TOOLS` still counts it. The wording of every payment refusal
# lives in `payment.py`.
CHECKOUT_ACTION_ID = "billing.checkout.create"


class SpekoApiError(RuntimeError):
    """Clean exception for upstream API failures."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        trace_id: str | None = None,
        code: str | None = None,
        balance_usd: float | None = None,
        resource_status: str | None = None,
        retryable: bool | None = None,
        top_up_url: str | None = None,
        starter_url: str | None = None,
        starter_path: str = "",
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(f"Speko API returned {status_code}: {message}")
        self.status_code = status_code
        self.message = message
        self.trace_id = trace_id
        # The upstream's machine-readable error code when it published one, so
        # a caller can branch on WHY a request was refused rather than parsing
        # the human message. None when the body carried no code.
        self.code = code
        # Platform's credit gates include the (non-positive) balance that
        # tripped them; None for every other failure.
        self.balance_usd = balance_usd
        # The refused RESOURCE's lifecycle state from the body's `status` field -
        # not the HTTP status, which is `status_code`. The recording 404s carry
        # the egress state here (`pending`/`uploading`/`ready`/`failed`/
        # `suppressed`/`discarded`/null), which is the only thing that separates
        # "not finalized yet, wait" from "this will never exist, stop".
        self.resource_status = resource_status
        # Platform's own verdict on whether retrying can ever succeed:
        # `middleware/enrich-errors.ts` stamps it onto every body whose code is
        # in the `packages/core` registry. Dropping it was how a `retryable:
        # false` answer still reached the model as "Retry the request".
        self.retryable = retryable
        self.top_up_url = top_up_url
        self.starter_url = starter_url
        self.starter_path = starter_path
        # The `Retry-After` header of a 429, when it is a number of seconds.
        self.retry_after_seconds = retry_after_seconds
        # Set by the tool that made the refused request: how to repeat it
        # unchanged once the user has paid. Appended to every rendering.
        self.retry_step: str | None = None

    @property
    def credit_exhausted(self) -> bool:
        """True when Platform refused the request because the workspace is out of credit.

        Every pre-flight credit gate answers 402 with ``code: INSUFFICIENT_CREDITS``.
        A bare 402 without a code is treated the same way; a 402 that names a
        different code (a proxied provider billing failure) is not.
        """
        if self.code is not None:
            return self.code == INSUFFICIENT_CREDITS_CODE
        return self.status_code == 402


@dataclass(frozen=True)
class SpekoRawResponse:
    content: bytes
    content_type: str


def _header_count(value: str | None) -> int | None:
    """A header that carries a plain non-negative count, or None."""
    text = (value or "").strip()
    return int(text) if text.isascii() and text.isdigit() else None


@dataclass(frozen=True)
class RouterAudioResponse:
    """Raw audio plus the route the Router reported serving it."""

    content: bytes
    content_type: str
    provider: str | None
    model: str | None
    # `Speko-Usage-Characters`: the characters the Router billed. It sends no cost.
    usage_characters: int | None = None


def get_api_base() -> str:
    return (
        os.environ.get("SPEKOAI_API_URL")
        or os.environ.get("SPEKO_API_BASE")
        or os.environ.get("SPEKOAI_BASE_URL")
        or DEFAULT_API_BASE
    ).rstrip("/")


def get_router_base() -> str:
    return (
        os.environ.get("SPEKOAI_ROUTER_URL")
        or os.environ.get("SPEKO_ROUTER_URL")
        or DEFAULT_ROUTER_BASE
    ).rstrip("/")


def router_bearer_token() -> str | None:
    """The caller's own Speko API key, or None when this session has none.

    The Router takes opaque Speko API keys and nothing else: its control plane
    resolves a `sk_live_` key through Platform's `/v1/auth/api-key-context`,
    which deliberately refuses dashboard sessions and OAuth-delegated users so
    they can never be used as service credentials. An MCP session authenticated
    with OAuth therefore holds no credential the Router will accept — it
    presents a short-lived delegation JWT minted for the Platform audience —
    and its work has to stay on the Platform endpoint.
    """
    token = getattr(get_access_token(), "token", None)
    return token if isinstance(token, str) and token.startswith("sk_") else None


def path_segment(value: str | int) -> str:
    return quote(str(value), safe="")


def with_query(path: str, query: dict[str, Any | None]) -> str:
    clean = {key: value for key, value in query.items() if value not in (None, "") and value != []}
    return f"{path}?{urlencode(clean, doseq=True)}" if clean else path


def _bearer_token() -> str:
    access_token = get_access_token()
    if access_token is None:
        raise SpekoAuthError(
            "This tool requires the authenticated Speko MCP endpoint. "
            "Connect /mcp with OAuth or Authorization: Bearer <Speko API key>."
        )
    try:
        return platform_bearer_token(access_token)
    except DelegationError as exc:
        raise SpekoAuthError(str(exc)) from exc


def set_current_action_id(action_id: str) -> Token[str | None]:
    """Bind a handwritten MCP tool name to its downstream Platform calls."""
    return _CURRENT_ACTION_ID.set(action_id)


def reset_current_action_id(token: Token[str | None]) -> None:
    _CURRENT_ACTION_ID.reset(token)


def set_current_client_ua(user_agent: str) -> Token[str | None]:
    """Bind the inbound User-Agent for the duration of one request."""
    return _CURRENT_CLIENT_UA.set(user_agent)


def reset_current_client_ua(token: Token[str | None]) -> None:
    _CURRENT_CLIENT_UA.reset(token)


def current_client_ua() -> str | None:
    return _CURRENT_CLIENT_UA.get()


def bounded_printable(value: object, limit: int) -> str:
    """A client-supplied value as printable ASCII, cut to `limit`; "" when not a string.

    These become outbound header values, so anything a header cannot carry
    verbatim is replaced rather than passed through. Stripped after the cut:
    a cut landing on a space would leave trailing whitespace, which httpx
    refuses to send, failing the tool call the header rides on.
    """
    if not isinstance(value, str):
        return ""
    printable = "".join(
        character if character.isascii() and character.isprintable() else "?" for character in value
    )
    return printable[:limit].strip()


def set_current_anthropic_client(value: str) -> Token[str | None]:
    """Bind the inbound `x-anthropic-client` header for the duration of one request."""
    return _CURRENT_ANTHROPIC_CLIENT.set(value)


def reset_current_anthropic_client(token: Token[str | None]) -> None:
    _CURRENT_ANTHROPIC_CLIENT.reset(token)


def current_anthropic_client() -> str | None:
    return _CURRENT_ANTHROPIC_CLIENT.get()


def set_current_client_info(client_info: object) -> Token[dict[str, str] | None]:
    """Bind an MCP `clientInfo` object for the duration of one tool call."""
    headers: dict[str, str] = {}
    if isinstance(client_info, dict):
        for header, key, limit in (
            ("X-Speko-Client-Info-Name", "name", CLIENT_INFO_NAME_MAX_LENGTH),
            ("X-Speko-Client-Info-Version", "version", CLIENT_INFO_VERSION_MAX_LENGTH),
            ("X-Speko-Client-Info-Title", "title", CLIENT_INFO_NAME_MAX_LENGTH),
        ):
            value = bounded_printable(client_info.get(key), limit)
            if value:
                headers[header] = value
    return _CURRENT_CLIENT_INFO.set(headers or None)


def reset_current_client_info(token: Token[dict[str, str] | None]) -> None:
    _CURRENT_CLIENT_INFO.reset(token)


def current_client_info_name() -> str | None:
    return (_CURRENT_CLIENT_INFO.get() or {}).get("X-Speko-Client-Info-Name")


def _platform_headers(
    *,
    action_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build the common provenance envelope for every Platform relay."""
    from spekoai_mcp.profiles import current_profile

    access_token = get_access_token()
    client_id = getattr(access_token, "client_id", None)
    resolved_action_id = action_id or _CURRENT_ACTION_ID.get()
    headers = {
        "Authorization": f"Bearer {_bearer_token()}",
        "X-Speko-Source": "mcp",
        "X-Speko-MCP-Profile": current_profile() or "default",
        "X-Speko-Client": client_id if isinstance(client_id, str) else "unknown-mcp-client",
        # NEW, and deliberately NOT a redefinition of X-Speko-Client above.
        # That header is an auth identity by construction (an OAuth client_id or
        # "unknown-mcp-client") and is already persisted as
        # actionExecution.clientName, so repurposing it would silently change the
        # meaning of a live column. This one carries the harness instead; the
        # platform maps it to a readable bucket.
    }
    client_ua = _CURRENT_CLIENT_UA.get()
    if client_ua:
        headers["X-Speko-Client-UA"] = client_ua
    # Same absent-not-empty rule as the UA: a missing self-report stays
    # distinguishable from one that was sent blank.
    anthropic_client = _CURRENT_ANTHROPIC_CLIENT.get()
    if anthropic_client:
        headers["X-Speko-Anthropic-Client"] = anthropic_client
    headers.update(_CURRENT_CLIENT_INFO.get() or {})
    if resolved_action_id:
        headers["X-Speko-Action-Id"] = resolved_action_id
    if extra_headers:
        headers.update(extra_headers)
    headers.update(invocation_headers())
    return headers


@dataclass(frozen=True)
class _ApiErrorDetails:
    message: str
    trace_id: str | None
    code: str | None = None
    balance_usd: float | None = None
    resource_status: str | None = None
    retryable: bool | None = None
    top_up_url: str | None = None
    starter_url: str | None = None


def _error_details(resp: httpx.Response) -> tuple[str, str | None]:
    details = _parse_api_error(resp)
    return details.message, details.trace_id


def _error_code(payload: dict[str, Any]) -> str | None:
    # REST routes: {error: "...", code: "INSUFFICIENT_CREDITS"}.
    code = payload.get("code")
    if isinstance(code, str) and code:
        return code
    # /v1/actions/*: {error: {code, message}}.
    detail = payload.get("error")
    if isinstance(detail, dict):
        nested = detail.get("code")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _balance_usd(payload: dict[str, Any]) -> float | None:
    balance = payload.get("balanceUsd")
    if isinstance(balance, (int, float)) and not isinstance(balance, bool):
        return float(balance)
    return None


def _resource_status(payload: dict[str, Any]) -> str | None:
    """The refused resource's lifecycle state, when the route published one.

    `GET /v1/calls/:id/recording` answers `404 {code:
    'RECORDING_NOT_AVAILABLE', status: 'pending' | 'uploading' | 'ready' |
    'failed' | 'suppressed' | 'discarded' | 'expired' | null}` - the egress state of the
    recording, which decides whether waiting can help. Read as a string only:
    a route that puts an HTTP status number here means something else entirely.
    """
    status = payload.get("status")
    return status if isinstance(status, str) and status else None


def _retryable(payload: dict[str, Any]) -> bool | None:
    """Platform's `retryable` verdict for this error, when the code is registered."""
    retryable = payload.get("retryable")
    if isinstance(retryable, bool):
        return retryable
    # /v1/actions/*: {error: {code, message, retryable}}.
    detail = payload.get("error")
    if isinstance(detail, dict):
        nested = detail.get("retryable")
        if isinstance(nested, bool):
            return nested
    return None


def _top_up_url(payload: dict[str, Any]) -> str | None:
    return safe_top_up_url(payload.get("topUpUrl"))


def safe_top_up_url(url: object) -> str | None:
    """``url`` when it is a one-tap top-up link on a Speko dashboard host, else None."""
    if not isinstance(url, str):
        return None
    match = _TOP_UP_URL.fullmatch(url)
    return url if match and match.group(1).lower() in _TOP_UP_URL_HOSTS else None


def _raise_api_error(resp: httpx.Response) -> NoReturn:
    """Raise the ``SpekoApiError`` for a Platform ``>= 400`` response."""
    details = _parse_api_error(resp)
    starter_path = ""
    if details.starter_url:
        try:
            starter_path = resp.request.url.path
        except RuntimeError:
            # Synthetic responses can omit their request.
            pass
    raise SpekoApiError(
        resp.status_code,
        details.message,
        starter_path=starter_path,
        trace_id=details.trace_id,
        code=details.code,
        balance_usd=details.balance_usd,
        resource_status=details.resource_status,
        retryable=details.retryable,
        top_up_url=details.top_up_url,
        starter_url=details.starter_url,
        retry_after_seconds=_header_count(resp.headers.get("retry-after")),
    )


def _error_hint(payload: dict[str, Any]) -> str | None:
    """Platform's remediation sentence for this error code, when it published one.

    Every coded error response carries one: `middleware/enrich-errors.ts` adds
    `hint` from the curated registry in `packages/core`. It was being dropped
    here - the parser read only `error`/`message`/`detail`/`code` - so the one
    field written specifically to tell a caller what to DO never reached an MCP
    user, on any error, while reaching SDK and REST callers normally.
    """
    hint = payload.get("hint")
    return hint if isinstance(hint, str) and hint else None


def _with_hint(details: _ApiErrorDetails, hint: str | None) -> _ApiErrorDetails:
    """Append `hint` to the message unless the message already says it.

    A route that wrote the remedy into its own prose (the phone-authorization
    403s name their URL inline) would otherwise read it twice.
    """
    if hint is None or hint in details.message:
        return details
    return replace(details, message=f"{details.message} {hint}"[:1000])


def _parse_api_error(resp: httpx.Response) -> _ApiErrorDetails:
    trace_id = resp.headers.get("x-request-id") or resp.headers.get("x-trace-id")
    try:
        payload = resp.json()
    except ValueError:
        return _ApiErrorDetails((resp.text.strip() or resp.reason_phrase)[:500], trace_id)
    if isinstance(payload, dict):
        fields = _ApiErrorDetails(
            "",
            None,
            code=_error_code(payload),
            balance_usd=_balance_usd(payload),
            resource_status=_resource_status(payload),
            retryable=_retryable(payload),
            top_up_url=_top_up_url(payload),
            starter_url=safe_top_up_url(payload.get("starterUrl")),
        )
        hint = _error_hint(payload)
        trace = payload.get("trace_id") or payload.get("traceId")
        if isinstance(trace, str) and trace:
            trace_id = trace
        detail = payload.get("error") or payload.get("message") or payload.get("detail")
        if isinstance(detail, dict):
            request_id = detail.get("requestId")
            if isinstance(request_id, str) and request_id:
                trace_id = request_id
            nested_message = detail.get("message")
            nested_code = detail.get("code")
            if isinstance(nested_message, str) and nested_message:
                prefix = f"{nested_code}: " if isinstance(nested_code, str) else ""
                nested = f"{prefix}{nested_message}"[:500]
                nested = _with_field_issues(nested, detail)
                nested = _appended(nested, _next_action(detail))
                return _with_hint(replace(fields, message=nested, trace_id=trace_id), hint)
        issues = _validation_issue_summary(payload.get("issues"))
        if isinstance(detail, str) and detail:
            message = f"{detail}: {issues}" if issues else detail
            return _with_hint(replace(fields, message=message[:500], trace_id=trace_id), hint)
        # Only validated billing links may reach the model, even on this fallback.
        unlinked = {
            key: value for key, value in payload.items() if key not in ("topUpUrl", "starterUrl")
        }
        return _with_hint(
            replace(fields, message=json.dumps(unlinked)[:500], trace_id=trace_id), hint
        )
    return _ApiErrorDetails(json.dumps(payload)[:500], trace_id)


def _next_action(detail: dict[str, Any]) -> str | None:
    """The action layer's own remediation line.

    `/v1/actions/*` errors carry `nextAction` where REST errors carry `hint`
    (`middleware/enrich-errors.ts`). Both say what to do next and both were
    being dropped on this branch.
    """
    value = detail.get("nextAction")
    return value if isinstance(value, str) and value else None


def _with_field_issues(message: str, detail: dict[str, Any]) -> str:
    """Append the per-field reasons an action error published.

    `/v1/actions/*` nests them under `error.fieldIssues`, and this branch
    returned as soon as it had `error.message` -- so an MCP caller was told
    `INVALID_GRAPH: The graph failed structural validation.` and never which
    node or edge failed, while the reasons sat one key away in the same
    response. Reported 2026-09-18 after three blind retries against
    `agents.graph.replace`.
    """
    issues = _validation_issue_summary(detail.get("fieldIssues"))
    return _appended(message, issues)


def _appended(message: str, addition: str | None) -> str:
    """Join a remediation/detail clause on, unless the message already says it."""
    if addition is None or addition in message:
        return message
    return f"{message} {addition}"[:1000]


def _validation_issue_summary(value: Any) -> str | None:
    if not isinstance(value, list) or not value:
        return None
    parts: list[str] = []
    for item in value[:5]:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        message = item.get("message")
        if not isinstance(message, str) or not message:
            continue
        if isinstance(path, str) and path:
            parts.append(f"{path}: {message}")
        else:
            parts.append(message)
    if not parts:
        return None
    suffix = "" if len(value) <= 5 else f"; and {len(value) - 5} more"
    return "; ".join(parts) + suffix


def _timeout(read: float) -> httpx.Timeout:
    """Separate limits per phase: a dead host fails in seconds, not after `read`."""
    return httpx.Timeout(connect=10.0, read=read, write=30.0, pool=10.0)


READ_TIMEOUT_CODE = "READ_TIMEOUT"


def _transport_error(target: str, exc: httpx.HTTPError) -> SpekoApiError:
    """The error for a transport failure. httpx timeouts stringify to "", so the
    exception's class says whether the connect or the read failed.

    A read timeout is not "unreachable": the server took the request and may
    still be working on it (and billing it), so it carries its own code.
    """
    detail = str(exc).strip()
    name = type(exc).__name__ + (f": {detail}" if detail else "")
    if isinstance(exc, httpx.ReadTimeout):
        return SpekoApiError(0, f"{target} did not answer in time ({name})", code=READ_TIMEOUT_CODE)
    return SpekoApiError(0, f"Unable to reach {target}: {name}")


async def _send(
    client: httpx.AsyncClient, method: str, url: str, *, router: bool = False, **kwargs: Any
) -> httpx.Response:
    """Send once, and once more when the connection never opened.

    A connect failure means no byte of the request was sent, so repeating it is
    safe even for a POST. A read timeout is not retried: the server may have
    acted on the request.
    """
    try:
        return await client.request(method, url, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        # Only when the first hop failed: with follow_redirects, a connect
        # failure on a redirect target comes after the server acted on the
        # request, and repeating it would repeat the action.
        try:
            failed_url = exc.request.url
        except RuntimeError:  # raised before a request was attached
            failed_url = httpx.URL(url)
        if failed_url != httpx.URL(url):
            raise
        if router:
            # Connecting can take longer than the phase cache lifetime.
            from spekoai_mcp.maintenance import require_open

            await require_open()
        return await client.request(method, url, **kwargs)


async def _call_speko_api(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    api_base = get_api_base()
    url = f"{api_base}/{path.lstrip('/')}"
    headers = _platform_headers()
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(60.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("platform")
            resp = await _send(
                client,
                method.upper(),
                url,
                headers=headers,
                json=body,
            )
    except httpx.HTTPError as exc:
        raise _transport_error(f"Speko API at {api_base}", exc) from exc
    if resp.status_code >= 400:
        _raise_api_error(resp)
    if not resp.content:
        return {}
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SpekoApiError(resp.status_code, "Speko API returned a non-JSON response.") from exc
    if not isinstance(payload, dict):
        raise SpekoApiError(resp.status_code, "Speko API returned an unexpected JSON response.")
    return payload


async def call_speko_api(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return await _call_speko_api(method, path, body)


async def call_action(
    action_id: str,
    body: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Invoke the generic Platform action endpoint with MCP provenance."""
    headers = _platform_headers(action_id=action_id)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    api_base = get_api_base()
    url = f"{api_base}/v1/actions/{path_segment(action_id)}"
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(60.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("platform")
            response = await _send(client, "POST", url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise _transport_error(f"Speko API at {api_base}", exc) from exc
    if response.status_code >= 400:
        _raise_api_error(response)
    payload = response.json()
    if not isinstance(payload, dict):
        raise SpekoApiError(response.status_code, "Speko action returned an unexpected response.")
    return payload


async def call_speko_api_any(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> Any:
    api_base = get_api_base()
    url = f"{api_base}/{path.lstrip('/')}"
    headers = _platform_headers()
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(60.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("platform")
            resp = await _send(
                client,
                method.upper(),
                url,
                headers=headers,
                json=body,
            )
    except httpx.HTTPError as exc:
        raise _transport_error(f"Speko API at {api_base}", exc) from exc
    if resp.status_code >= 400:
        _raise_api_error(resp)
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError as exc:
        raise SpekoApiError(resp.status_code, "Speko API returned a non-JSON response.") from exc


async def _call_speko_api_raw(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> SpekoRawResponse:
    api_base = get_api_base()
    url = f"{api_base}/{path.lstrip('/')}"
    headers = _platform_headers()
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(timeout),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("platform")
            resp = await _send(
                client,
                method.upper(),
                url,
                headers=headers,
                json=body,
            )
    except httpx.HTTPError as exc:
        raise _transport_error(f"Speko API at {api_base}", exc) from exc
    if resp.status_code >= 400:
        _raise_api_error(resp)
    return SpekoRawResponse(
        content=resp.content,
        content_type=resp.headers.get("content-type", "application/octet-stream"),
    )


async def call_speko_api_raw(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> SpekoRawResponse:
    """`timeout` is per read: a response that streams is never cut off by it,
    but one that answers only when finished (a linked synthesis) needs room."""
    return await _call_speko_api_raw(method, path, body, timeout=timeout)


async def post_speko_api_bytes(
    path: str,
    payload: bytes,
    *,
    content_type: str,
    extra_headers: dict[str, str] | None = None,
) -> SpekoRawResponse:
    """POST a raw body (audio) and return the raw response.

    `/v1/transcribe` takes the audio in the request body rather than JSON, and
    carries its routing intent in an `X-Speko-Intent` header, so neither
    `_call_speko_api` (JSON in, JSON out) nor `_call_speko_api_raw` (JSON in,
    bytes out) fits.
    """
    api_base = get_api_base()
    url = f"{api_base}/{path.lstrip('/')}"
    headers = _platform_headers(
        extra_headers={"Content-Type": content_type, **(extra_headers or {})}
    )
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(120.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("platform")
            resp = await _send(client, "POST", url, headers=headers, content=payload)
    except httpx.HTTPError as exc:
        raise _transport_error(f"Speko API at {api_base}", exc) from exc
    if resp.status_code >= 400:
        _raise_api_error(resp)
    return SpekoRawResponse(
        content=resp.content,
        content_type=resp.headers.get("content-type", "application/octet-stream"),
    )


def _router_user_agent() -> str:
    """A non-empty User-Agent. The Router answers a request without one 403."""
    client_ua = _CURRENT_CLIENT_UA.get()
    return f"spekoai-mcp ({client_ua})" if client_ua else "spekoai-mcp"


def _router_error_code(resp: httpx.Response) -> str | None:
    """The Router's `error.code`, or Platform's `code` / bare string `error`.

    Platform's credit gates answer `{error: "...", code: "INSUFFICIENT_CREDITS"}`
    when the Router relays them; that code has to win over the human string so
    `credit_exhausted` recognises it.
    """
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    top_level = payload.get("code")
    if isinstance(top_level, str) and top_level:
        return top_level
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        return code if isinstance(code, str) and code else None
    return error if isinstance(error, str) and error else None


# The Router mints a request id (`rreq_` + 24 base64url characters) for each
# request and returns it in the `Speko-Request-ID` header and in the error body
# as `error.request_id` (runtime relay/edge/errors.go). It is the id the Router's
# own logs carry, so it is the trace id of a Router failure.
_ROUTER_REQUEST_ID = re.compile(r"rreq_[A-Za-z0-9_-]{1,64}")


def _router_request_id(resp: httpx.Response) -> str | None:
    """The Router's request id for ``resp``, from the header or the error body."""
    candidates: list[Any] = [resp.headers.get("speko-request-id")]
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        candidates.append(payload["error"].get("request_id"))
    for value in candidates:
        if isinstance(value, str) and _ROUTER_REQUEST_ID.fullmatch(value.strip()):
            return value.strip()
    return None


async def post_router_transcription(
    audio: bytes,
    *,
    request_payload: dict[str, Any],
    token: str,
    content_type: str = "audio/wav",
) -> dict[str, Any]:
    """POST one batch transcription to the Router and return its JSON.

    Three parts of this envelope are load-bearing and each fails in a way that
    names something else: `Idempotency-Key` is mandatory on every Router path
    (a missing one is a 400 raised before the body is read), a `User-Agent` must
    be present (a missing one is a bare 403 that explains nothing), and the two
    multipart parts have to be named `request` and `audio`.
    """
    base = get_router_base()
    url = f"{base}/v1/stt/transcriptions"
    headers = {
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": uuid4().hex,
        "User-Agent": _router_user_agent(),
        "Accept": "application/json",
        **invocation_headers(),
    }
    files = {
        "request": (None, json.dumps(request_payload), "application/json"),
        "audio": ("audio.wav", audio, content_type),
    }
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(120.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("router_direct")
            response = await _send(client, "POST", url, router=True, headers=headers, files=files)
    except httpx.HTTPError as exc:
        raise _transport_error(f"the Speko Router at {base}", exc) from exc
    if response.status_code >= 400:
        details = _parse_api_error(response)
        raise SpekoApiError(
            response.status_code,
            details.message,
            trace_id=_router_request_id(response) or details.trace_id,
            code=_router_error_code(response),
            balance_usd=details.balance_usd,
        )
    payload = response.json()
    if not isinstance(payload, dict):
        raise SpekoApiError(
            response.status_code, "The Speko Router returned an unexpected response."
        )
    return payload


async def post_router_speech(
    request_payload: dict[str, Any],
    *,
    token: str,
) -> RouterAudioResponse:
    """POST one synthesis to the Router and return the audio it streams back.

    The response is a bare audio stream, so the route comes back in headers
    rather than a JSON envelope. `Idempotency-Key` and a non-empty `User-Agent`
    are as mandatory here as on every other Router path.
    """
    base = get_router_base()
    url = f"{base}/v1/tts/speech"
    headers = {
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": uuid4().hex,
        "User-Agent": _router_user_agent(),
        "Content-Type": "application/json",
        **invocation_headers(),
    }
    try:
        async with httpx.AsyncClient(
            timeout=_timeout(120.0),
            follow_redirects=True,
            transport=_TEST_TRANSPORT,
        ) as client:
            mark_receiver("router_direct")
            response = await _send(
                client, "POST", url, router=True, headers=headers, json=request_payload
            )
    except httpx.HTTPError as exc:
        raise _transport_error(f"the Speko Router at {base}", exc) from exc
    if response.status_code >= 400:
        details = _parse_api_error(response)
        raise SpekoApiError(
            response.status_code,
            details.message,
            trace_id=_router_request_id(response) or details.trace_id,
            code=_router_error_code(response),
            balance_usd=details.balance_usd,
        )
    return RouterAudioResponse(
        content=response.content,
        content_type=response.headers.get("content-type", "application/octet-stream"),
        provider=response.headers.get("speko-provider"),
        model=response.headers.get("speko-model"),
        usage_characters=_header_count(response.headers.get("speko-usage-characters")),
    )


# The server's refusal text is relayed for a positive-balance refusal; bound it.
_SERVER_REASON_MAX_CHARS = 400


# Agents that split a long script kept sending the remaining parts after this
# refusal (simulations 2026-12-20: 3 of 6 runs sent all 8 parts). "This request
# returns the same refusal" read as if other parts might pass.
_EVERY_PAID_REQUEST = (
    "Every request that needs credit, including the remaining parts of a longer job, gets this "
    "refusal until credit is added."
)
_EVERY_PAID_REQUEST_PLAN = (
    "Every request that needs credit, including the remaining parts of a longer job, gets this "
    "refusal until the balance changes."
)


def credit_exhausted_message(exc: SpekoApiError) -> str:
    message = _credit_exhausted_message(exc)
    return f"{message} {exc.retry_step}" if exc.retry_step else message


def _credit_exhausted_message(exc: SpekoApiError) -> str:
    """The one out-of-credit message every tool surface renders.

    Written for the model to relay: it names the cause, the concrete remedy
    (the refusal's top-up link or the link tool where this session may use
    them, else the billing page and who can act on it), and says plainly that
    retrying without a top-up fails the same way, so the model does not loop.
    """
    from spekoai_mcp.payment import cause as plan_cause
    from spekoai_mcp.payment import hides_pricing, remedy

    trace_id = exc.trace_id or "unavailable"
    if hides_pricing():
        # No balance in dollars and no way to pay: see payment.NO_PRICING_PROFILES.
        return (
            f"The Speko API refused the request with 402 {INSUFFICIENT_CREDITS_CODE}. "
            f"{plan_cause(exc)} {_EVERY_PAID_REQUEST_PLAN} trace_id={trace_id}"
        )
    if exc.balance_usd is not None and exc.balance_usd > 0:
        # A positive balance can still be refused: a call needs enough credit
        # left after the holds of calls in progress for a minimum length. The
        # server's message says how much is left and what is held; "out of
        # credit" next to a positive balance reads as a contradiction.
        cause = (
            f"This Speko workspace has a balance of ${exc.balance_usd:.2f}, but it does not "
            f"cover this request, so the Speko API refused it with 402 "
            f"{INSUFFICIENT_CREDITS_CODE}."
        )
        reason = exc.message.strip()[:_SERVER_REASON_MAX_CHARS]
        if reason:
            cause = f"{cause} The API said: {reason}"
        return f"{cause} {remedy(exc)} trace_id={trace_id}"
    balance = ""
    if exc.balance_usd is not None:
        balance = f" (balance ${exc.balance_usd:.2f})"
    cause = (
        f"This Speko workspace is out of credit{balance}, so the Speko API refused the request "
        f"with 402 {INSUFFICIENT_CREDITS_CODE}. {_EVERY_PAID_REQUEST}"
    )
    return f"{cause} {remedy(exc)} trace_id={trace_id}"


def tool_error_message(exc: Exception, *, next_step: str) -> str:
    if isinstance(exc, SpekoApiError) and exc.credit_exhausted:
        return credit_exhausted_message(exc)
    trace_id = getattr(exc, "trace_id", None) or "unavailable"
    return f"{error_summary(exc)}; trace_id={trace_id}; next_step={next_step}"


def error_summary(exc: Exception) -> str:
    """The error as the model reads it.

    Platform's message and `hint` for a payment refusal name amounts and top-up
    links. On a surface that names no price (payment.NO_PRICING_PROFILES) only
    the status and code are kept; the next step says what is not available.
    """
    from spekoai_mcp.payment import hides_pricing, is_payment_refusal

    if (
        isinstance(exc, SpekoApiError)
        and (
            is_payment_refusal(exc)
            or exc.code == "SPENDING_CAP_REACHED"
            # Names the plans and the upgrade (BILLING_POLICY.md §6.3).
            or exc.code
            in (
                "PHONE_NUMBER_PLAN_REQUIRED",
                "PHONE_NUMBER_PLAN_LIMIT_REACHED",
                "PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD",
            )
        )
        and hides_pricing()
    ):
        return f"Speko API returned {exc.status_code} {exc.code or ''}".rstrip()
    return str(exc)


async def get_balance() -> dict[str, Any]:
    return await _call_speko_api("GET", "/v1/credits/balance")


async def create_agent(payload: dict[str, Any]) -> dict[str, Any]:
    return await _call_speko_api("POST", "/v1/agents", payload)


async def build_session_config(body: dict[str, Any]) -> dict[str, Any]:
    return await _call_speko_api("POST", "/v1/inference/sessionconfig", body)


async def parse_config(format_: str, raw: str) -> dict[str, Any]:
    return await _call_speko_api(
        "POST", "/v1/inference/parse-config", {"format": format_, "raw": raw}
    )


async def inspect_workspace(body: dict[str, Any]) -> dict[str, Any]:
    return await _call_speko_api("POST", "/v1/inference/inspect", body)


async def deploy_agent(
    agent_id: str,
    session_config: dict[str, Any],
    *,
    briefing_markdown: str | None = None,
) -> dict[str, Any]:
    return await _call_speko_api(
        "POST",
        f"/v1/agents/{path_segment(agent_id)}/deploy",
        {"session_config": session_config, "briefing_markdown": briefing_markdown},
    )


async def rollback_agent(agent_id: str, target_version_number: int) -> dict[str, Any]:
    return await _call_speko_api(
        "POST",
        f"/v1/agents/{path_segment(agent_id)}/rollback",
        {"target_version_number": target_version_number},
    )


async def create_test_session(
    *,
    agent_id: str | None,
    session_config: dict[str, Any] | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"mode": "cascade", "metadata": {"source": "mcp"}}
    if agent_id:
        body["agentId"] = agent_id
    if session_config:
        intent = session_config.get("intent")
        if isinstance(intent, dict):
            body["intent"] = intent
        for source_key, target_key in [
            ("voice", "voice"),
            ("systemPrompt", "systemPrompt"),
            ("firstMessage", "firstMessage"),
            ("sttOptions", "sttOptions"),
        ]:
            if source_key in session_config and session_config[source_key] is not None:
                body[target_key] = session_config[source_key]
        llm = session_config.get("llmOptions")
        if isinstance(llm, dict):
            body["llm"] = llm
        stack = session_config.get("stackPreferences")
        if isinstance(stack, dict):
            body["constraints"] = stack
    return await _call_speko_api("POST", "/v1/sessions", body)


async def list_agent_calls(agent_id: str, *, since: str | None, limit: int) -> dict[str, Any]:
    path = with_query(
        f"/v1/agents/{path_segment(agent_id)}/calls",
        {"since": since, "limit": limit},
    )
    return await _call_speko_api("GET", path)


async def get_call(call_id: str) -> dict[str, Any]:
    return await _call_speko_api("GET", f"/v1/calls/{path_segment(call_id)}")


async def list_agent_evals(agent_id: str) -> dict[str, Any]:
    return await _call_speko_api("GET", f"/v1/agents/{path_segment(agent_id)}/evals")


async def add_agent_eval(agent_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return await _call_speko_api("POST", f"/v1/agents/{path_segment(agent_id)}/evals", body)


async def run_agent_eval(agent_id: str, eval_id: str) -> dict[str, Any]:
    return await _call_speko_api(
        "POST",
        f"/v1/agents/{path_segment(agent_id)}/evals/{path_segment(eval_id)}/run",
        {},
    )


async def render_agent_briefing(
    *,
    agent_id: str,
    template_id: str,
    version_id: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"agent_id": agent_id, "template_id": template_id}
    if version_id:
        body["version_id"] = version_id
    return await _call_speko_api("POST", "/v1/inference/briefing", body)


async def create_share_card(build_id: str, *, title: str | None = None) -> SpekoRawResponse:
    body = {"title": title} if title else {}
    return await _call_speko_api_raw(
        "POST", f"/v1/share/build/{path_segment(build_id)}/card.png", body
    )
