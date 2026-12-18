"""Payment refusals read the same on every tool and say how this session pays.

A 402 that a top-up clears (`INSUFFICIENT_CREDITS`, `DESTINATION_REQUIRES_CARD`,
`PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED`, `PHONE_NUMBER_CARD_REQUIRED`)
names its cause, then the one-tap `topUpUrl` where the surface may show one.
Without a link it names the tool or page this session can use. Every route
leads to the billing page (plans and add credit), never straight to checkout.
ChatGPT gets neither a link nor a billing URL: OpenAI bans checkout initiation
in a plugin.
The text states facts and names tools, and never suggests an amount.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import httpx
import pytest
from fastmcp.exceptions import ToolError

import spekoai_mcp.http_client as http_client
import spekoai_mcp.profiles as profiles
from spekoai_mcp import payment
from spekoai_mcp.action_tools import SPENDING_CAP_REACHED_NEXT_STEP, next_step_for_error
from spekoai_mcp.credit_exhaustion import balance_result_text
from spekoai_mcp.profiles import DEFAULT_PROFILE_ENV_VAR
from spekoai_mcp.server import create_server

# A plan named in payment copy: plans show only where the workspace is offered them.
_PLAN_WORD = re.compile(r"\bplans?\b", re.IGNORECASE)

TOP_UP_URL = "https://platform.speko.ai/v1/public/top-up/tu1.claims.mac"
TOOL = payment.TOP_UP_LINK_TOOL
# Buckets the server computes the same way (`payment-wall.spec.ts`).
TEXT_ORG = "org_0"
BUTTON_ORG = "org_6"

# (profile, auth_method, may show a link, serves the top-up link tool)
SURFACES = [
    ("customer", "oauth", True, True),
    ("customer", "api_key", True, True),
    ("muse", "oauth", True, True),
    ("connector", "oauth", True, True),
    ("chatgpt", "oauth", False, False),
    ("builder", "oauth", False, False),
    ("replit", "oauth", False, False),
    (None, "oauth", False, True),  # unset: local development and self-hosting
]


def _use(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    auth_method: str,
    organization_id: str = TEXT_ORG,
) -> None:
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)
    token = SimpleNamespace(claims={"auth_method": auth_method, "organization_id": organization_id})
    monkeypatch.setattr(profiles, "get_access_token", lambda: token)


def _error(
    code: str, *, balance_usd: float | None = None, top_up_url: str | None = None
) -> http_client.SpekoApiError:
    return http_client.SpekoApiError(
        402,
        "refused",
        trace_id="req_402",
        code=code,
        balance_usd=balance_usd,
        top_up_url=top_up_url,
    )


def _assert_no_suggested_amount(text: str) -> None:
    # The allowed range is fine; a nudge toward one amount is not.
    amounts = set(re.findall(r"\$\d{1,3}(?:,\d{3})*(?:\.\d{2})?", text))
    assert amounts <= {"$5", "$10,000", "$0", "$0.09", "$-0.12", "$0.00"}, amounts


def _assert_no_script(text: str) -> None:
    # Facts and tool names, not instructions to the assistant.
    for phrase in ("Tell the user", "Ask the user", "Give the user", "Do not retry"):
        assert phrase not in text


PAYMENT_CODES = sorted(payment.PAYMENT_CODES)

# What ChatGPT's text may never say: OpenAI's plugin guidelines bar pricing and
# promotions (1.3) and promoting upgrades (5.1), and the profile serves no
# balance read.
CHATGPT_FORBIDDEN = ("$", "top-up", "top up", "upgrade", "credits.balance.get", "http", "unlock")


def _assert_plan_only(text: str, *, names_the_plan: bool = True) -> None:
    lowered = text.lower()
    for forbidden in CHATGPT_FORBIDDEN:
        assert forbidden not in lowered, forbidden
    assert "buy" not in lowered
    if names_the_plan:
        assert "not available on" in text


@pytest.mark.parametrize(("profile", "auth_method", "linkable", "tool"), SURFACES)
@pytest.mark.parametrize("code", PAYMENT_CODES)
def test_payment_refusal_without_a_link(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    auth_method: str,
    linkable: bool,
    tool: bool,
    code: str,
) -> None:
    _use(monkeypatch, profile, auth_method)
    assert profiles.session_can_call(TOOL) is tool
    step = next_step_for_error(_error(code), path="/v1/sessions/phone")
    assert "Retry the Speko MCP request" not in step
    _assert_no_suggested_amount(step)
    _assert_no_script(step)
    if profile == "chatgpt":
        _assert_plan_only(step)
        return
    assert "returns the same refusal" in step
    assert http_client.CHECKOUT_ACTION_ID not in step
    if tool:
        assert TOOL in step
        assert "billing page (sign-in needed)" in step
    else:
        assert "https://platform.speko.ai/settings/billing?from=mcp" in step


@pytest.mark.parametrize(("profile", "auth_method", "linkable", "tool"), SURFACES)
@pytest.mark.parametrize("code", PAYMENT_CODES)
def test_payment_refusal_with_a_link(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    auth_method: str,
    linkable: bool,
    tool: bool,
    code: str,
) -> None:
    _use(monkeypatch, profile, auth_method)
    step = next_step_for_error(_error(code, top_up_url=TOP_UP_URL), path="/v1/sessions/phone")
    _assert_no_suggested_amount(step)
    _assert_no_script(step)
    assert (TOP_UP_URL in step) is linkable
    if linkable:
        assert "billing page (sign-in needed), where the user adds credit from $5" in step
        # Plans show only where the workspace is offered them: nothing promises one.
        assert not _PLAN_WORD.search(step)
        assert "settings/billing" not in step


@pytest.mark.parametrize("code", PAYMENT_CODES)
def test_session_with_only_checkout_gets_the_billing_page(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # No shipped profile serves checkout without the link tool today; a session
    # that could would still get the billing page, not checkout.
    _use(monkeypatch, "customer", "oauth")
    monkeypatch.setattr(
        profiles, "session_can_call", lambda name: name == http_client.CHECKOUT_ACTION_ID
    )
    step = next_step_for_error(_error(code), path="/v1/sessions/phone")
    assert "https://platform.speko.ai/settings/billing?from=mcp" in step
    assert http_client.CHECKOUT_ACTION_ID not in step
    assert TOOL not in step
    assert not _PLAN_WORD.search(step)
    assert "returns the same refusal" in step
    _assert_no_suggested_amount(step)
    _assert_no_script(step)


def test_card_required_cause() -> None:
    step = payment.cause(_error("DESTINATION_REQUIRES_CARD"))
    assert "Free credit covers calls in the US and Canada." in step
    assert "one top-up of any amount, from $5" in step
    assert "Buying a phone number does not unlock this call." in step


@pytest.mark.parametrize(("organization_id", "button"), [(TEXT_ORG, False), (BUTTON_ORG, True)])
def test_button_line_follows_the_experiment_bucket(
    monkeypatch: pytest.MonkeyPatch, organization_id: str, button: bool
) -> None:
    _use(monkeypatch, "customer", "oauth", organization_id)
    step = next_step_for_error(
        _error("INSUFFICIENT_CREDITS", top_up_url=TOP_UP_URL), path="/v1/sessions"
    )
    assert TOP_UP_URL in step
    assert ("as an Add credit button" in step) is button


def test_buckets_are_stable_and_split() -> None:
    assert payment.paywall_arm(TEXT_ORG) == payment.TEXT_ARM
    assert payment.paywall_arm(BUTTON_ORG) == payment.BUTTON_ARM
    buttons = sum(payment.paywall_arm(f"org_{i}") == payment.BUTTON_ARM for i in range(10_000))
    assert 4_700 < buttons < 5_300


def test_out_of_credit_message_on_the_customer_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "customer", "oauth")
    exc = _error("INSUFFICIENT_CREDITS", balance_usd=-0.12, top_up_url=TOP_UP_URL)
    text = http_client.credit_exhausted_message(exc)
    assert text.startswith(
        "This Speko workspace is out of credit (balance $-0.12), so the Speko API refused "
        "the request with 402 INSUFFICIENT_CREDITS."
    )
    assert TOP_UP_URL in text
    assert text.endswith("trace_id=req_402")
    _assert_no_script(text)


def test_positive_balance_refusal_relays_the_server_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A call can be refused at a positive balance: calls in progress hold
    # credit. "Out of credit" next to $3.00 would contradict itself.
    _use(monkeypatch, "customer", "oauth")
    exc = http_client.SpekoApiError(
        402,
        "Insufficient credit balance for this call. Calls cost $0.09/min; the remaining "
        "balance covers 12 s and a call needs at least 30 s. Calls in progress hold $2.80 of it.",
        trace_id="req_402",
        code="INSUFFICIENT_CREDITS",
        balance_usd=3.0,
        top_up_url=TOP_UP_URL,
    )
    text = http_client.credit_exhausted_message(exc)
    assert text.startswith(
        "This Speko workspace has a balance of $3.00, but it does not cover this request"
    )
    assert "out of credit" not in text
    assert "Calls in progress hold $2.80 of it." in text
    assert TOP_UP_URL in text
    assert text.endswith("trace_id=req_402")


@pytest.mark.parametrize(("profile", "auth_method", "linkable", "tool"), SURFACES)
def test_spending_cap_step_never_points_at_the_billing_page(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    auth_method: str,
    linkable: bool,
    tool: bool,
) -> None:
    _use(monkeypatch, profile, auth_method)
    step = next_step_for_error(
        _error("SPENDING_CAP_REACHED", top_up_url=TOP_UP_URL), path="/v1/sessions/phone"
    )
    if profile == "chatgpt":
        _assert_plan_only(step, names_the_plan=False)
        assert "monthly spending cap" in step
        assert "billing.spending_cap.update" not in step
        return
    assert "Adding credit does not clear it." in step
    assert "billing.spending_cap.update" in step
    assert "settings/billing" not in step
    assert TOP_UP_URL not in step
    if not profiles.session_can_call("billing.spending_cap.update"):
        assert step == SPENDING_CAP_REACHED_NEXT_STEP


def test_a_402_from_a_provider_keeps_the_generic_step(monkeypatch: pytest.MonkeyPatch) -> None:
    # A proxied provider billing failure is not the workspace's billing block.
    _use(monkeypatch, "customer", "oauth")
    step = next_step_for_error(_error("PROVIDER_PAYMENT_REQUIRED"), path="/v1/synthesize")
    assert TOOL not in step
    assert "billing.checkout.create" not in step


@pytest.mark.parametrize(("profile", "auth_method", "linkable", "tool"), SURFACES)
def test_zero_balance_read(
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    auth_method: str,
    linkable: bool,
    tool: bool,
) -> None:
    _use(monkeypatch, profile, auth_method)
    text = balance_result_text({"kind": "result", "data": {"balanceUsd": 0}}, "{...}")
    assert text.startswith("Credit balance is $0.00. This workspace is out of credit")
    assert text.endswith("\n{...}")
    assert (TOOL in text) is tool
    _assert_no_script(text)
    # A positive balance is just the number.
    assert balance_result_text({"data": {"balanceUsd": 3.5}}, "{...}") == "{...}"


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(paths=[], bodies=[], reply=(200, {}))

    def handler(request: httpx.Request) -> httpx.Response:
        state.paths.append(request.url.path)
        state.bodies.append(request.content)
        status, body = state.reply
        return httpx.Response(status, json=body, headers={"x-request-id": "req_1"})

    monkeypatch.setattr(http_client, "get_access_token", lambda: SimpleNamespace(token="sk_test"))
    http_client._TEST_TRANSPORT = httpx.MockTransport(handler)
    try:
        yield state
    finally:
        http_client._TEST_TRANSPORT = None


def _card_required(top_up_url: str | None) -> tuple[int, dict]:
    body = {
        "error": "Top up once to call China.",
        "code": "DESTINATION_REQUIRES_CARD",
        "reason": "abroad",
        "country": "CN",
        "hint": "Free credit covers calls in the US and Canada.",
        "billingUrl": "/settings/billing",
    }
    if top_up_url is not None:
        body["topUpUrl"] = top_up_url
    return 402, body


@pytest.mark.parametrize(
    ("top_up_url", "kept"),
    [
        (TOP_UP_URL, True),
        ("https://PLATFORM.speko.ai/v1/public/top-up/tu1.a.b", True),
        ("https://platform-staging.speko.dev/v1/public/top-up/tu1.a.b", True),
        ("http://platform.speko.ai/v1/public/top-up/tu1.a.b", False),
        ("https://evil.example/v1/public/top-up/tu1.a.b", False),
        ("https://platform.speko.ai.evil.example/top-up", False),
        ("https://platform.speko.ai@evil.example/top-up", False),
        ("https://evil.example\\@platform.speko.ai/v1/public/top-up/tu1.a.b", False),
        ("https://platform.speko.ai/v1/public/top-up/tu1.a.b\nhttps://evil.example", False),
        ("https://platform.speko.ai:8443/v1/public/top-up/tu1.a.b", False),
        ("https://user:pass@platform.speko.ai/v1/public/top-up/tu1.a.b", False),
        ("https://platform.speko.ai/v1/public/pay/tu1.a.b", False),
        ("https://platform.speko.ai/v1/public/top-up/tu1.a.b?amount=5", True),
        ("https://platform.speko.ai/v1/public/top-up/tu1.a.b?next=https://evil.example", False),
        ("/v1/public/top-up/tu1.a.b", False),
        ("javascript:alert(1)", False),
        (None, False),
    ],
)
async def test_api_error_keeps_only_a_dashboard_top_up_link(
    platform: SimpleNamespace, top_up_url: str | None, kept: bool
) -> None:
    platform.reply = _card_required(top_up_url)
    with pytest.raises(http_client.SpekoApiError) as raised:
        await http_client.call_speko_api("POST", "/v1/sessions/phone", {})
    assert raised.value.code == "DESTINATION_REQUIRES_CARD"
    assert raised.value.top_up_url == (top_up_url if kept else None)


async def test_raw_error_fallback_leaves_out_a_dropped_top_up_link(
    platform: SimpleNamespace,
) -> None:
    platform.reply = (
        402,
        {"code": "DESTINATION_REQUIRES_CARD", "topUpUrl": "https://evil.example/pay"},
    )
    with pytest.raises(http_client.SpekoApiError) as raised:
        await http_client.call_speko_api("POST", "/v1/sessions/phone", {})
    assert raised.value.top_up_url is None
    assert "DESTINATION_REQUIRES_CARD" in str(raised.value)
    assert "evil.example" not in str(raised.value)


async def test_phone_call_tool_gives_the_connector_user_the_link(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "connector", "oauth")
    platform.reply = _card_required(TOP_UP_URL)
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+8613800138000", "agentId": "agent_1"}}
        )
    text = str(raised.value)
    assert TOP_UP_URL in text
    assert "Buying a phone number does not unlock this call." in text
    assert "Top up once to call China." in text
    _assert_no_suggested_amount(text)


async def test_phone_call_tool_drops_a_foreign_link(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "connector", "oauth")
    platform.reply = _card_required("https://evil.example/pay")
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+8613800138000", "agentId": "agent_1"}}
        )
    text = str(raised.value)
    assert "evil.example" not in text
    assert TOOL in text


async def test_chatgpt_phone_refusal_has_no_payment_link(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "chatgpt", "oauth")
    platform.reply = _card_required(TOP_UP_URL)
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+8613800138000", "agentId": "agent_1"}}
        )
    text = str(raised.value)
    assert TOP_UP_URL not in text
    assert http_client.BILLING_URL not in text
    # Platform's own message and hint ("Top up once to call China.", "Free
    # credit covers ...") are dropped; the code stays.
    assert "Speko API returned 402 DESTINATION_REQUIRES_CARD" in text
    assert "The call was not placed and nothing was charged." in text
    assert "Retry arguments" not in text
    _assert_plan_only(text)


@pytest.mark.parametrize("code", PAYMENT_CODES)
def test_chatgpt_renders_every_payment_code_without_price_or_payment(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    _use(monkeypatch, "chatgpt", "oauth")
    exc = http_client.SpekoApiError(
        402,
        "Top up from $5 at https://platform.speko.ai/settings/billing to unlock this.",
        trace_id="req_402",
        code=code,
        balance_usd=-0.12,
        top_up_url=TOP_UP_URL,
    )
    step = payment.payment_step(exc)
    rendered = http_client.tool_error_message(exc, next_step=step)
    for text in (step, rendered):
        _assert_plan_only(text)
    assert "nothing was charged" in step.lower()
    if code == payment.PROVIDER_REQUIRES_TOP_UP_CODE:
        assert "without the ElevenLabs provider pin, voice and model" in step
    if code != payment.INSUFFICIENT_CREDITS_CODE:
        assert f"402 {code}" in rendered


def test_chatgpt_out_of_credit_message_names_no_balance(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "chatgpt", "oauth")
    message = http_client.credit_exhausted_message(
        _error("INSUFFICIENT_CREDITS", balance_usd=-0.12, top_up_url=TOP_UP_URL)
    )
    _assert_plan_only(message)
    assert "402 INSUFFICIENT_CREDITS" in message
    assert "trace_id=req_402" in message


async def test_manifest_tool_payment_refusal_reads_the_same(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    # A manifest-generated tool used to surface this as FastMCP's raw
    # "Error calling tool ..." with no next step.
    _use(monkeypatch, "customer", "oauth")
    platform.reply = (
        402,
        {
            "error": {
                "code": "PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED",
                "message": "Add credits to buy a number.",
            },
            "topUpUrl": TOP_UP_URL,
        },
    )
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool("receptionist.go_live", {"agent_id": "agent_1"})
    text = str(raised.value)
    assert "dedicated phone number" in text
    assert TOP_UP_URL in text
    assert "next_step=" in text


@pytest.mark.parametrize("profile", ["connector", "chatgpt", "customer"])
async def test_phone_call_tool_names_the_free_call(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace, profile: str
) -> None:
    _use(monkeypatch, profile, "oauth")
    platform.reply = (201, {"sessionId": "sess_1", "freeCall": {"maxDurationSeconds": 120}})
    out = await create_server().call_tool(
        "sessions.phone.create", {"body": {"to": "+8613800138000", "agentId": "agent_1"}}
    )
    text = out.content[0].text
    assert "one free call abroad and it ends after 2 minutes" in text
    assert "sess_1" in text
    assert ("top-up" in text) is (profile != "chatgpt")
    _assert_no_suggested_amount(text)


async def test_phone_call_tool_says_nothing_extra_on_an_ordinary_call(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "connector", "oauth")
    platform.reply = (201, {"sessionId": "sess_1"})
    out = await create_server().call_tool(
        "sessions.phone.create", {"body": {"to": "+12015551234", "agentId": "agent_1"}}
    )
    assert "free call" not in out.content[0].text


async def test_top_up_link_tool_returns_the_link_for_the_button(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "customer", "oauth")
    platform.reply = (
        200,
        {
            "url": TOP_UP_URL,
            "purpose": "generic",
            "expiresAt": "2026-11-16T00:00:00.000Z",
            "minAmountUsd": 5,
            "maxAmountUsd": 10000,
        },
    )
    out = await create_server().call_tool(TOOL, {})
    assert platform.paths == ["/v1/billing/top-up-link"]
    assert json.loads(platform.bodies[0]) == {"purpose": "generic", "addCredits": True}
    assert out.structured_content["url"] == TOP_UP_URL
    assert TOP_UP_URL in out.content[0].text


async def test_top_up_link_tool_refuses_a_foreign_link(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "customer", "oauth")
    platform.reply = (200, {"url": "https://evil.example/pay", "purpose": "generic"})
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(TOOL, {})
    assert "evil.example" not in str(raised.value)
    assert "https://platform.speko.ai/settings/billing?from=mcp " in str(raised.value)


@pytest.mark.parametrize(
    ("profile", "listed"),
    [
        ("customer", True),
        ("connector", True),
        ("muse", True),
        ("chatgpt", False),
        ("builder", False),
        ("replit", False),
    ],
)
async def test_top_up_link_tool_is_served_where_links_are_allowed(
    monkeypatch: pytest.MonkeyPatch, profile: str, listed: bool
) -> None:
    _use(monkeypatch, profile, "oauth")
    names = {tool.name for tool in await create_server().list_tools()}
    assert (TOOL in names) is listed


async def test_top_up_link_tool_renders_the_add_credit_card() -> None:
    tool = next(t for t in await create_server().list_tools() if t.name == TOOL)
    meta = tool.meta or {}
    assert "ui://speko/top-up.html" in str(meta)
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is False


def test_add_credit_card_follows_the_mcp_apps_handshake() -> None:
    from importlib.resources import files

    html = (files("spekoai_mcp._apps") / "top_up.html").read_text(encoding="utf-8")
    # McpUiInitializeRequest requires these; the legacy pair rides along.
    assert "appInfo: APP_INFO" in html
    assert "appCapabilities: {}" in html
    assert 'request("ui/open-link", { url: url })' in html
    # The button only opens Speko's own one-tap links.
    assert "platform\\.speko\\.ai|platform-staging\\.speko\\.dev" in html


def test_add_credit_copy_describes_the_billing_page_without_vendors() -> None:
    from importlib.resources import files

    from spekoai_mcp import apps

    html = (files("spekoai_mcp._apps") / "top_up.html").read_text(encoding="utf-8")
    for text in (html, apps.TOP_UP_WIDGET_DESCRIPTION, str(apps.TOP_UP_META)):
        assert "Stripe" not in text
        assert "Apple Pay" not in text
        assert "payment link" not in text.lower()
    # Recurrence belongs only to the signed Starter offer, never the default card.
    assert "renews" not in html.split("<script>")[0].lower()
    assert "Renews monthly until canceled" in html
    assert "LINK.test(data.starterUrl)" in html
    assert "Add credit from $5." in html
    for text in (html, apps.TOP_UP_WIDGET_DESCRIPTION, str(apps.TOP_UP_META)):
        # Plans show only where the workspace is offered them: the card promises none.
        assert not _PLAN_WORD.search(text)


async def test_payment_refusal_hands_back_the_call_to_retry(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    """After checkout the same call goes again, with the details the user gave."""
    _use(monkeypatch, "connector", "oauth")
    platform.reply = _card_required(TOP_UP_URL)
    body = {"to": "+8613800138000", "agentId": "agent_1", "firstMessage": "Ni hao"}
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool("sessions.phone.create", {"body": dict(body)})
    text = str(raised.value)
    assert TOP_UP_URL in text
    assert "nothing was charged" in text
    retry = json.loads(text.split("Retry arguments: ", 1)[1])
    # The body as the model sent it: no disclosure or duration added twice on retry.
    assert retry == {"body": body}


async def test_insufficient_credit_refusal_hands_back_the_call(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "customer", "oauth")
    platform.reply = (
        402,
        {"error": "Insufficient credit balance for this call.", "code": "INSUFFICIENT_CREDITS"},
    )
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+12015551234", "agentId": "agent_1"}}
        )
    assert 'Retry arguments: {"body":{"to":"+12015551234","agentId":"agent_1"}}' in str(
        raised.value
    )


async def test_other_refusals_do_not_offer_a_retry_after_payment(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "connector", "oauth")
    platform.reply = (404, {"error": "Agent not found.", "code": "AGENT_NOT_FOUND"})
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+12015551234", "agentId": "agent_1"}}
        )
    assert "Retry arguments" not in str(raised.value)


@pytest.mark.parametrize(
    ("profile", "served"),
    [("connector", True), ("customer", True), ("muse", True), ("chatgpt", False)],
)
async def test_quote_tool_is_served_where_top_up_links_are(
    monkeypatch: pytest.MonkeyPatch, profile: str, served: bool
) -> None:
    _use(monkeypatch, profile, "oauth")
    names = {tool.name for tool in await create_server().list_tools()}
    assert ("sessions.phone.quote" in names) is served


async def test_starter_offer_and_billing_fallback(
    monkeypatch: pytest.MonkeyPatch, platform: SimpleNamespace
) -> None:
    _use(monkeypatch, "customer", "oauth")
    starter = TOP_UP_URL.replace("claims", "starter")
    platform.reply = (200, {"url": TOP_UP_URL, "starterUrl": starter})
    out = await create_server().call_tool(TOOL, {})
    assert "Starter for $5/month" in out.content[0].text
    assert "commercial license for generated audio" in out.content[0].text
    assert "Add credit or manage billing" in out.content[0].text
    assert out.content[0].text.index(starter) < out.content[0].text.index(TOP_UP_URL)
    assert out.structured_content["starterUrl"] == starter
    platform.reply = (
        402,
        {
            "error": "Out of credits",
            "code": "INSUFFICIENT_CREDITS",
            "topUpUrl": TOP_UP_URL,
            "starterUrl": starter,
        },
    )
    with pytest.raises(ToolError) as raised:
        await create_server().call_tool(
            "sessions.phone.create", {"body": {"to": "+12015551234", "agentId": "agent_1"}}
        )
    assert "Starter for $5/month" in str(raised.value)
    assert "one standard phone number" in str(raised.value)
    assert TOP_UP_URL in str(raised.value)
    assert "Add credit" not in str(raised.value)
    details = http_client._parse_api_error(
        httpx.Response(
            402,
            json={
                "error": "Out of credits",
                "code": "INSUFFICIENT_CREDITS",
                "topUpUrl": TOP_UP_URL,
                "starterUrl": starter,
            },
        )
    )
    assert details.starter_url == starter
    exc = http_client.SpekoApiError(402, "No credit", top_up_url=TOP_UP_URL, starter_url=starter)
    assert "Manage billing" in payment.remedy(exc)
    _use(monkeypatch, "chatgpt", "oauth")
    assert not payment.remedy(exc)
