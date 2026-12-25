"""AI disclosure is enforced by the relay, not by caller configuration."""

from spekoai_mcp import action_tools
from spekoai_mcp.action_tools import (
    DISCLOSURE_OPENER,
    DISCLOSURE_RULE,
    PREVIOUS_DISCLOSURE_RULE,
    RECORDING_DISCLOSURE_OPENER,
    apply_ai_disclosure,
)
from spekoai_mcp.profiles import (
    CONNECTOR_EXCLUDED_PREFIXES,
    CONNECTOR_PROFILE,
    DIRECTORY_WITHHELD_TOOL_NAMES,
    _is_connector_excluded,
)


def test_disclosure_added_to_bare_body() -> None:
    body = apply_ai_disclosure({"to": "+12015551234"})
    assert body["firstMessage"] == DISCLOSURE_OPENER
    assert body["systemPrompt"] == DISCLOSURE_RULE


def test_disclosure_prepends_and_keeps_caller_text() -> None:
    body = apply_ai_disclosure(
        {"systemPrompt": "You are Ava from Northside Clinic.", "firstMessage": "Hi, this is Ava."}
    )
    assert body["firstMessage"].startswith(DISCLOSURE_OPENER)
    assert "Hi, this is Ava." in body["firstMessage"]
    assert "You are Ava from Northside Clinic." in body["systemPrompt"]
    assert DISCLOSURE_RULE in body["systemPrompt"]


def test_disclosure_is_idempotent() -> None:
    once = apply_ai_disclosure({"firstMessage": "Hello.", "systemPrompt": "Be brief."})
    twice = apply_ai_disclosure(dict(once))
    assert twice == once
    assert twice["firstMessage"].count(DISCLOSURE_OPENER) == 1
    assert twice["systemPrompt"].count(DISCLOSURE_RULE) == 1


def test_blank_first_message_still_discloses() -> None:
    assert apply_ai_disclosure({"firstMessage": "   "})["firstMessage"] == DISCLOSURE_OPENER


def test_opener_discloses_the_ai_and_claims_no_recording() -> None:
    """Recording is the server's call (workspace setting, per-call record), so
    the opener the MCP writes never says the call is recorded."""
    assert DISCLOSURE_OPENER == "Before we start, I should say I am an AI assistant."
    assert "record" not in DISCLOSURE_OPENER.lower()


def test_an_agent_saved_with_the_recording_opener_loses_the_recording_claim() -> None:
    """Agents saved with the always-recorded opener keep the AI disclosure and
    the greeting, without the recording clause; the server adds the notice
    back only on a call that records."""
    first = f"{RECORDING_DISCLOSURE_OPENER} Hi, this is Ava."
    body = apply_ai_disclosure({"firstMessage": first, "systemPrompt": "Be brief."})
    assert body["firstMessage"] == f"{DISCLOSURE_OPENER} Hi, this is Ava."
    assert "recorded" not in body["firstMessage"]
    assert apply_ai_disclosure(dict(body))["firstMessage"] == body["firstMessage"]


def test_rule_discloses_once_and_not_to_menus() -> None:
    rule = DISCLOSURE_RULE
    assert "ONCE" in rule
    assert "automated menu" in rule
    assert "do not disclose to it" in rule
    assert "After a transfer" in rule
    assert "disclose once to that person" in rule
    assert "Do not repeat it otherwise" in rule
    assert "Never claim or imply that you are human" in rule
    assert "Say so plainly at the start of the call, and confirm" not in rule


def test_a_prompt_with_the_previous_rule_gets_the_new_one_once() -> None:
    prompt = f"Be brief.\n\n{PREVIOUS_DISCLOSURE_RULE}"
    body = apply_ai_disclosure({"systemPrompt": prompt, "firstMessage": DISCLOSURE_OPENER})
    assert body["systemPrompt"] == f"Be brief.\n\n{DISCLOSURE_RULE}"
    assert PREVIOUS_DISCLOSURE_RULE not in body["systemPrompt"]
    assert apply_ai_disclosure(dict(body)) == body


def test_connector_profile_hides_bulk_and_scheduled_tools() -> None:
    for name in (
        "agents.evals.run",
        "agents.evals.create",
        "agents.evals.list",
        "agents.monitors.create",
        "agents.monitors.events.list",
    ):
        assert _is_connector_excluded(name), name


def test_connector_profile_excludes_speech_and_arming() -> None:
    """Was `test_connector_profile_keeps_outbound_calling` until 2026-08-27.

    It asserted the outbound-calling wedge survived the directory cut. The MCP
    Directory team refuted the premise — "configuring is arming" — so every
    name it protected had to be excluded instead. On 2026-09-04 exactly one
    came back: `sessions.phone.create`, the call itself, with disclosure
    injected server side. Everything else stays out.
    """
    for name in DIRECTORY_WITHHELD_TOOL_NAMES:
        assert _is_connector_excluded(name), name

    assert not _is_connector_excluded("sessions.phone.create"), (
        "the connector surface must be able to place a call"
    )

    # Same category, reached by the directory's own reasoning rather than by
    # their enumeration.
    for name in (
        "agents.rollback",
        "agents.tools.create",
        "agents.tools.update",
        "knowledge_bases.documents.finalize",
    ):
        assert _is_connector_excluded(name), name


def test_connector_profile_excludes_destructive_and_outward_facing_writes() -> None:
    """0.2.10: not "arming" tools, cut for describability.

    The 0.2.7 cut deliberately kept these because deleting removes capability
    rather than arming anything. They come off anyway so the directory surface
    can be described in one honest clause as a read surface — three irreversible
    deletes and a public-page creator made that claim false.
    """
    for name in (
        "agents.delete",
        "phone_numbers.delete",
        "knowledge_bases.delete",
        "share_cards.create",
    ):
        assert _is_connector_excluded(name), name


def test_connector_profile_keeps_reads_of_the_same_resources() -> None:
    """Cutting the deletes must not cost the corresponding reads."""
    for name in (
        "agents.get",
        "agents.list",
        "phone_numbers.get",
        "phone_numbers.list",
        "knowledge_bases.get",
        "knowledge_bases.list",
    ):
        assert not _is_connector_excluded(name), name


def test_connector_profile_keeps_reads_and_transcription() -> None:
    """The cut must not overshoot what the directory explicitly blessed."""
    for name in (
        "audio.transcribe",
        "sessions.transcript.get",
        "agents.list",
        "agents.tools.list",
        "agents.tools.get",
        "phone_numbers.list",
        "credits.balance.get",
    ):
        assert not _is_connector_excluded(name), name


def test_excluded_prefixes_are_call_free() -> None:
    assert CONNECTOR_EXCLUDED_PREFIXES == ("agents.evals.", "agents.monitors.", "studio.")


def test_gate_applies_on_connector_profile(monkeypatch) -> None:
    """The published directory surface always discloses."""
    monkeypatch.setattr(action_tools, "current_profile", lambda: CONNECTOR_PROFILE)
    body = action_tools.apply_directory_disclosure({"firstMessage": "Hi, this is Ava."})
    assert body["firstMessage"].startswith(DISCLOSURE_OPENER)
    assert DISCLOSURE_RULE in body["systemPrompt"]


def test_gate_leaves_direct_mcp_clients_alone(monkeypatch) -> None:
    """Claude Code, Codex and Cursor keep their existing behaviour."""
    for profile in (None, "builder"):
        monkeypatch.setattr(action_tools, "current_profile", lambda p=profile: p)
        body = action_tools.apply_directory_disclosure({"firstMessage": "Hi, this is Ava."})
        assert body == {"firstMessage": "Hi, this is Ava."}, profile


def test_gate_is_inert_without_an_http_request() -> None:
    """stdio and in-process callers resolve to no profile, so nothing is rewritten."""
    body = action_tools.apply_directory_disclosure({"firstMessage": "Hi."})
    assert body == {"firstMessage": "Hi."}
