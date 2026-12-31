"""Refusals that repeat for every later request say so.

Simulations on 2026-12-20 (Sonnet and Haiku through this MCP): agents sent the
remaining parts of a long script after INSUFFICIENT_CREDITS, and placed a
refused call 4 to 5 times after OUTBOUND_RATE_LIMITED, whose next step said
"Retry the Speko MCP request".
"""

from __future__ import annotations

import pytest

from spekoai_mcp import action_tools, http_client
from spekoai_mcp.profiles import DEFAULT_PROFILE_ENV_VAR


@pytest.mark.parametrize("profile", ["customer", "chatgpt"])
def test_out_of_credit_says_every_paid_request_fails(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)
    exc = http_client.SpekoApiError(
        402, "Insufficient credit balance.", code="INSUFFICIENT_CREDITS", balance_usd=0.0
    )
    text = http_client.credit_exhausted_message(exc)
    assert "including the remaining parts of a longer job, gets this refusal until" in text
    if profile == "chatgpt":
        assert "credit is added" not in text


def test_calls_at_once_next_step_does_not_say_retry() -> None:
    exc = http_client.SpekoApiError(
        429,
        "This workspace has reached its limit of 1 phone call at once on the Free tier.",
        code="OUTBOUND_RATE_LIMITED",
    )
    step = action_tools.next_step_for_error(exc, path="/v1/sessions/phone")
    assert step == action_tools.OUTBOUND_RATE_LIMITED_NEXT_STEP
    assert "until a call in progress ends" in step
    assert "Retry the Speko MCP request" not in step
