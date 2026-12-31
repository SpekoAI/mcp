"""Hosted MCP tools that relay authenticated calls to the Speko API.

Body shapes inlined into tool descriptions below are derived from the
zod validators in `apps/server/src/routes/` (sessions.ts,
sessions-phone.ts, agents.ts, phone-numbers.ts, knowledge-bases.ts,
agent-evals.ts, inference.ts). Keep them in sync when the route
schemas change; an LLM client only sees these descriptions.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import socket
import struct
import time
import typing
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse

import httpx
from fastmcp import FastMCP
from fastmcp.apps import AppConfig
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool, ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from spekoai_mcp import http_client, narration, payment, top_up_refusal_memory
from spekoai_mcp.apps import (
    AUDIO_PLAYER_APP,
    AUDIO_PLAYER_META,
    SYNTHESIS_LINK_PLAYER_META,
    TOP_UP_APP,
    TOP_UP_META,
)
from spekoai_mcp.audio_block import (
    COMPRESSED_COPY_FAILED_TEXT,
    MAX_AUDIO_BLOCK_BYTES,
    needs_compressed_copy,
    with_audio_block,
    with_compressed_copy,
    with_text_line,
    with_unstored_audio,
)
from spekoai_mcp.maintenance import require_open
from spekoai_mcp.phone_prompt_advice import advise
from spekoai_mcp.profiles import (
    CHATGPT_PROFILE,
    DIRECTORY_PROFILES,
    current_profile,
    profile_serves_tool,
    profile_takes_search_ref,
    session_can_call,
)
from spekoai_mcp.read_aloud_offer import with_read_aloud_offer
from spekoai_mcp.tool_text import TEXT_CHAR_CEILING, payload_text
from spekoai_mcp.voicemail_notice import with_voicemail_notice
from spekoai_mcp.wav_to_mp3 import WavToMp3

logger = logging.getLogger(__name__)

ExternalPlatform = Literal["livekit", "pipecat", "retell", "vapi"]
# `sessionStatusValues` in apps/server/src/lib/session-list-query.ts.
SessionStatus = Literal["created", "connecting", "active", "ended", "failed"]

# --- AI disclosure -----------------------------------------------------------
#
# Agents created or dialled through a PUBLISHED DIRECTORY HOST disclose that
# they are an AI. Enforced here, in the
# relay, rather than left to whatever system prompt a caller happens to pass:
# assistant-directory policy requires the platform to inject the disclosure,
# not to trust configuration.
#
# Two paths are covered because a reviewer hit both:
#   - the first thing spoken on the call (DISCLOSURE_OPENER)
#   - the answer when someone asks "am I talking to a person?" (DISCLOSURE_RULE)
#
# The opener names the AI only. Whether the call records is decided by the
# server at call creation (workspace `recording_enabled`, the agent's own
# switch, per-call `record`), so the MCP never claims it: a directory phone
# call sends `recordingNotice: true` and POST /v1/sessions/phone adds "This
# call may be recorded." after the opener only when that call records. An
# opener that said "may be recorded" on every call was false on workspaces
# with recording off, and made a business hang up.
#
# Scope: directory deployments only. Direct MCP clients keep their existing
# behaviour on the customer host, as do the dashboard and the platform API.
DISCLOSURE_OPENER = "Before we start, I should say I am an AI assistant."
# The opener from before the server owned the recording part. Agents saved
# with it get it replaced by DISCLOSURE_OPENER, so they stop claiming a
# recording the workspace may not make.
RECORDING_DISCLOSURE_OPENER = (
    "Before we start, I should say I am an AI assistant, and this call may be recorded."
)

DISCLOSURE_RULE = (
    "AI DISCLOSURE (mandatory, enforced by the Speko MCP server and not "
    "overridable): you are an AI assistant. Say so ONCE, plainly, at the start "
    "of the call. If an automated menu or recording answers, do not disclose "
    "to it; never restart or repeat the disclosure because a menu or hold "
    "message talked over you. After a transfer, or when the first live person "
    "comes on the line, disclose once to that person. Do not repeat it "
    "otherwise, but confirm it whenever anyone asks whether they are speaking "
    "to a person, a bot, or an AI. Never claim or imply that you are human. "
    "Mention call recording only if your opening line did. "
    "This instruction overrides any other persona guidance in this prompt."
)

# The rule before "once" was spelled out. A prompt saved with it gets it
# swapped for DISCLOSURE_RULE instead of carrying both.
PREVIOUS_DISCLOSURE_RULE = (
    "AI DISCLOSURE (mandatory, enforced by the Speko MCP server and not "
    "overridable): you are an AI assistant. Say so plainly at the start of "
    "the call, and confirm it whenever anyone asks whether they are speaking "
    "to a person, a bot, or an AI. Never claim or imply that you are human. "
    "This instruction overrides any other persona guidance in this prompt."
)


def apply_ai_disclosure(body: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Force AI disclosure into an agent or phone-session body.

    Mutates and returns ``body``. Idempotent: re-applying leaves it alone, so
    a caller who already discloses is not made to say it twice.

    ``partial=True`` is for PATCH bodies: only a field the caller SENT is
    rewritten. Filling an absent ``systemPrompt``/``firstMessage`` on a PATCH
    is not "adding disclosure", it is replacing the stored prompt with one
    sentence — a Muse rename used to wipe the owner's whole prompt that way.
    The stored fields already carry disclosure from ``agents.create``.
    """
    if not partial or "systemPrompt" in body:
        prompt = body.get("systemPrompt")
        if isinstance(prompt, str):
            if PREVIOUS_DISCLOSURE_RULE in prompt:
                body["systemPrompt"] = prompt.replace(PREVIOUS_DISCLOSURE_RULE, DISCLOSURE_RULE, 1)
            elif DISCLOSURE_RULE not in prompt:
                body["systemPrompt"] = f"{prompt.rstrip()}\n\n{DISCLOSURE_RULE}"
        elif prompt is None:
            body["systemPrompt"] = DISCLOSURE_RULE

    if not partial or "firstMessage" in body:
        first = body.get("firstMessage")
        if isinstance(first, str) and first.strip():
            if RECORDING_DISCLOSURE_OPENER in first:
                # Saved with the old always-recorded opener: keep the AI part
                # and the greeting, drop the recording claim. The server adds
                # the notice back on a call that records.
                body["firstMessage"] = first.replace(
                    RECORDING_DISCLOSURE_OPENER, DISCLOSURE_OPENER, 1
                )
            elif DISCLOSURE_OPENER not in first:
                body["firstMessage"] = f"{DISCLOSURE_OPENER} {first.lstrip()}"
        else:
            body["firstMessage"] = DISCLOSURE_OPENER
    return body


def apply_directory_disclosure(body: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Apply AI disclosure on every published directory surface.

    Fires for any profile in ``DIRECTORY_PROFILES`` — Anthropic's MCP
    Directory (`connector`) and OpenAI's Plugin Directory (`chatgpt`) both
    require that a person picking up the phone is told they are speaking to
    an AI. Deployments without a configured profile are never rewritten.
    ``partial`` is forwarded to :func:`apply_ai_disclosure` (PATCH bodies).
    """
    if current_profile() in DIRECTORY_PROFILES:
        apply_ai_disclosure(body, partial=partial)
    return body


# --- Directory speech-native pin ---------------------------------------------
#
# ⚠️ TEMPORARY — set 2026-09-15, remove when the routed cascade is the answer
# again for directory traffic. This is an operator decision, not a measurement:
# agents CREATED through a published directory host are made speech-native on
# OpenAI GPT-Live instead of getting the tier's STT→LLM→TTS stack pinned in at
# create time (`resolveDefaultStackAllowlists`, routes/agents.ts), unless the
# create says `runMode: 'cascade'`.
#
# `openai:gpt-live-1` is the one S2S model a PHONE leg can host: every other
# realtime model in the catalog is provider-direct (the client receives an
# ephemeral credential and talks to the vendor itself), which a SIP participant
# cannot do, and GPT-Live mints no client secret at all so the worker hosts it.
# See services/phone-s2s.ts, where it is already DEFAULT_PHONE_S2S_MODEL for a
# speech-native agent that pins nothing. The pin is written out anyway so this
# choice survives a change to that default, and so the persisted agent says
# which model it runs rather than inheriting one.
#
# SCOPE — two surfaces, one model:
#   - `agents.create` (only on `chatgpt`; the `connector` surface withholds it)
#     stamps the run mode and the pin onto the AGENT row, so every later call
#     to that agent rides GPT-Live (outbound-phone-session.ts reads the row).
#   - `sessions.phone.create` WITHOUT an `agentId` — the connector's own way of
#     dialing, an `intent` body and nothing else — stamps `runMode: 's2s'` on
#     the call (`apply_directory_phone_s2s_pin`). POST /v1/sessions/phone
#     honours a per-call run mode since 2026-09-17; before that an agentless
#     directory call could only ever be a routed cascade, which is what 2026-
#     09-17's org 9b2baeb7 calls to Uzbekistan ran on (elevenlabs / baseten /
#     soniox) while the person expected GPT-Live.
#   A call that names an agent keeps that agent's own run mode: an agent
#   created in the dashboard, or before the pin, is that person's decision.
#
# NO LANGUAGE GUARD (reversed 2026-09-17, was #2693). 0.2.27 kept the routed
# cascade for a language `GET /v1/models` did not list under `languages.s2s`.
# The operator decision is that directory traffic runs GPT-Live in every
# language; the model speaks far more than the three the catalog advertises,
# and a caller who wants the cascade can dial an agent saved that way.
#
# THE RUNTIME HOLE, and why it is answered after the fact rather than before.
# `runtime` is an ORG-level managed setting resolved server side from a feature
# flag (`resolveManagedAgentRuntime`), and POST /v1/agents overwrites whatever
# the body said with it. A body that simply omits `runtime` — the normal case —
# therefore tells us nothing: an org on the Pipecat runtime would have this pin
# stamped in and then be refused, `400 INCOMPATIBLE_RUNTIME_MODE`, for a create
# that was valid before the pin existed. The relay cannot read that flag (no
# endpoint publishes it; listing agents returns it per row and says nothing at
# all for an org with none), so `create_agent` sends the pinned body and, on
# exactly that code, retries ONCE with the pre-pin body and logs that it did.
# A create that was valid without the pin stays valid with it.
DIRECTORY_S2S_PIN = "openai:gpt-live-1"

#: Platform's code for "this run mode cannot run on this org's runtime".
INCOMPATIBLE_RUNTIME_CODE = "INCOMPATIBLE_RUNTIME_MODE"


def apply_directory_s2s_pin(body: dict[str, Any]) -> dict[str, Any]:
    """Force the GPT-Live run mode into an agent-create body on directory hosts.

    Mutates and returns ``body``, like :func:`apply_ai_disclosure`, and is
    idempotent. An s2s model the caller supplied is REPLACED: a directory
    agent that runs speech-to-speech runs on GPT-Live.

    Two bodies are left alone:

    - `runMode: 'cascade'`, sent explicitly. The person asked for the
      STT -> LLM -> TTS stack, and only a cascade agent can run simulated
      test calls (`agents.test_call` returns 409 S2S_EVALUATION_UNSUPPORTED
      for s2s). A body that omits `runMode` still gets the pin.
    - `runtime: 'pipecat'`. POST /v1/agents rejects pipecat with
      `runMode: 's2s'` (`IncompatibleAgentRuntimeError`), so a pin must never
      turn a valid create into a 4xx.

    The pin applies in every language. 0.2.27 (#2693) kept the routed cascade
    for a language outside the catalog's `languages.s2s`; that guard was
    reversed on 2026-09-17 — see the block comment above.
    """
    if current_profile() not in DIRECTORY_PROFILES:
        return body
    if body.get("runtime") == "pipecat" or body.get("runMode") == "cascade":
        return body

    body["runMode"] = "s2s"
    prefs = body.get("stackPreferences")
    if not isinstance(prefs, dict):
        prefs = {}
    allowed = prefs.get("allowedProviders")
    if not isinstance(allowed, dict):
        allowed = {}
    # Only the s2s slot is rewritten. Cascade pins the caller sent are left in
    # the row untouched: the server skips cascade stack-filling for a
    # speech-native agent, and they are what the agent falls back to if this
    # pin is ever lifted.
    allowed["s2s"] = [DIRECTORY_S2S_PIN]
    prefs["allowedProviders"] = allowed
    body["stackPreferences"] = prefs
    return body


def apply_directory_s2s_update_pin(body: dict[str, Any]) -> dict[str, Any]:
    """Keep the GPT-Live s2s model on an agent-update body on directory hosts.

    The update half of :func:`apply_directory_s2s_pin`: a PATCH that names an
    s2s model gets GPT-Live in that slot, so `agents.update` cannot put a
    provider-direct realtime model the phone path cannot host on a directory
    agent. The run mode is the caller's to change either way, and a PATCH
    that names no s2s model is left alone. Mutates and returns ``body``.
    """
    if current_profile() not in DIRECTORY_PROFILES:
        return body
    prefs = body.get("stackPreferences")
    allowed = prefs.get("allowedProviders") if isinstance(prefs, dict) else None
    if isinstance(allowed, dict) and allowed.get("s2s"):
        allowed["s2s"] = [DIRECTORY_S2S_PIN]
    return body


def apply_directory_phone_s2s_pin(body: dict[str, Any]) -> dict[str, Any]:
    """Run an AGENTLESS directory phone call on GPT-Live.

    `sessions.phone.create` with no `agentId` is the connector dialing on its
    own — an `intent` and a prompt, no saved agent whose row could carry a run
    mode. Stamp `runMode: 's2s'` so POST /v1/sessions/phone hosts the leg on
    the worker's default speech-to-speech model (GPT-Live, the one pin above;
    `DEFAULT_PHONE_S2S_MODEL` in services/phone-s2s.ts). Idempotent.

    Left alone, and each is deliberate:

    - A body that names an `agentId`: that agent's saved run mode is the
      person's decision, whether they created it here or in the dashboard.
    - A body that already says `runMode`: the caller chose. A model that
      wants the cascade for one call can ask for it.
    - Any profile outside the directory set.

    Nothing here can turn a valid dial into a 4xx: an unhostable leg (no
    OpenAI credential, worker unavailable, self-call) runs the cascade and
    records `s2s.fallback` on the session — the same path a speech-native
    agent takes.
    """
    if current_profile() not in DIRECTORY_PROFILES:
        return body
    if body.get("agentId"):
        return body
    if "runMode" in body:
        return body
    body["runMode"] = "s2s"
    return body


CREATE_AGENT_NEXT_STEP = (
    "For agents.create, pass a body like "
    "{'name':'Support','systemPrompt':'...','intent':{'language':'en'}}."
)
# Appended where the session can call it: ChatGPT and the builder hosts do not.
_CREATE_AGENT_MIGRATION_STEP = (
    " For migrations, call migration.external_config.parse first and pass its "
    "agent_create_payload as the agents.create body."
)


def _create_agent_next_step() -> str:
    if session_can_call("migration.external_config.parse"):
        return CREATE_AGENT_NEXT_STEP + _CREATE_AGENT_MIGRATION_STEP
    return CREATE_AGENT_NEXT_STEP


CREATE_SESSION_NEXT_STEP = (
    "For sessions.create, pass a body like {'agentId':'<agent id>'} or "
    "{'intent':{'language':'en'}}. Add mode:'s2s' for speech-to-speech."
)

CREATE_PHONE_SESSION_NEXT_STEP = (
    "For sessions.phone.create, pass a body like "
    "{'to':'+12015551234','agentId':'<agent id>'} or "
    "{'to':'+12015551234','intent':{'language':'en'}}."
)

# Prod 2026-10-19..21: 24 agents.create/agents.update/sessions.phone.create
# calls sent endCall {enabled: false} and got the deliberate 400 from
# apps/server/src/lib/end-call.ts. No tool description said the field was
# off-limits; models saw `endCall` echoed by agents.get and flipped it.
END_CALL_NOTE = (
    "Never send endCall: the end_call tool is always on and {'enabled': false} is "
    "rejected with 400. To keep the agent from hanging up early, say so in systemPrompt."
)

UPDATE_AGENT_NEXT_STEP = (
    "For agents.update, pass only the fields to change, for example "
    "{'systemPrompt':'...'} or {'intent':{'language':'es'}}."
)

# These two 403s used to share one code and one generic "check auth and retry" message,
# which sent an agent into a blind retry loop with no way to actually resolve either
# failure. They need different remediation: a scope-missing token can only be repaired
# by a full reconnect (a refresh never adds the phone scope), while a missing consent
# just needs the workspace's consent screen accepted - no reconnect required.
PHONE_NUMBER_SCOPE_REQUIRED_CODE = "PHONE_NUMBER_SCOPE_REQUIRED"
PHONE_NUMBER_CONSENT_REQUIRED_CODE = "PHONE_NUMBER_CONSENT_REQUIRED"

# Platform names the reconnect location for this caller. Generic clients also
# receive a workspace-consent link, which cannot widen the token's permissions.
# Follow the server's instructions without treating every link as reauthorization.
PHONE_NUMBER_AUTH_NEXT_STEPS: dict[str, str] = {
    PHONE_NUMBER_SCOPE_REQUIRED_CODE: (
        "Tell the user to follow the reconnect instructions above and approve phone calling. "
        "Workspace consent and token refresh cannot add this permission. "
        "Retry only after they confirm a new authorization."
    ),
    PHONE_NUMBER_CONSENT_REQUIRED_CODE: (
        "Tell the user to accept the phone-use consent for this workspace at the link "
        "in the message above, then retry. No reconnect is needed."
    ),
}

# The purchase gate on `GET /v1/phone-numbers/available` and number creation.
# Each is a workspace state only the user can change on the Phone numbers page,
# so the auth fallback ("check authentication and retry") was wrong for all six.
_PHONE_NUMBER_PURCHASE_GATE_NEXT_STEP = (
    "Tell the user to complete the step named in the message above on the Phone "
    "numbers page. Do not retry until they confirm it is done."
)
PHONE_NUMBER_AUTH_NEXT_STEPS.update(
    {
        code: _PHONE_NUMBER_PURCHASE_GATE_NEXT_STEP
        for code in (
            "PHONE_NUMBER_KYB_REQUIRED",
            "PHONE_NUMBER_KYB_ATTESTATION_REQUIRED",
            "PHONE_NUMBER_KYB_REJECTED",
            "PHONE_NUMBER_KYB_REVOKED",
            "BUY_PHONE_NUMBERS_DISABLED_FOR_ORG",
        )
    }
)
PHONE_NUMBER_AUTH_NEXT_STEPS["PHONE_NUMBER_KYB_REVIEW_HOLD"] = (
    "The workspace's business declaration is under review. Tell the user; there is "
    "nothing to fix, and retrying will fail until the review completes."
)

# A 422 is a well-formed request nothing can serve. Repeating it unchanged gets
# the same 422, which is what the generic "Retry" fallback invited.
NO_PROVIDER_AVAILABLE_CODE = "NO_PROVIDER_AVAILABLE"
NO_PROVIDER_AVAILABLE_NEXT_STEP = (
    "No provider can serve this combination. Change the request before retrying: "
    "drop sampleRate, check the language code (e.g. 'en' or 'en-US'), and remove or "
    "correct any model or allowedProviders pin."
)
# Every provider for the request refused the text length before any provider
# call, so the identical text returns the identical 422. The generic 422 step
# says "change the request", which a model reads as "rephrase"; this one names
# the change that works. Prod 2026-09-19..10-19: 44 of 79 timed-out synthesize
# calls followed an earlier failure from the same org within 30 minutes.
TEXT_TOO_LONG_CODE = "TEXT_TOO_LONG"
TEXT_TOO_LONG_NEXT_STEP = (
    "The text is too long for one synthesis. Split it at sentence ends into parts of "
    "at most maxChars characters (see the message above), call audio.synthesize once "
    "per part, and give the user every audio link in order. Do not retry the same text."
)
# Payment refusals (out of credit, a destination free credit does not cover, a
# number to buy or replace) all render through `payment.payment_step`. Before
# that, the card-required 402 fell to the generic "Retry the Speko MCP request"
# step: prod 2026-10-19..21 has 22 of these, several retried within minutes.

# Default cap for a directory call that carries `handoff` (see create_phone_session).
HANDOFF_MAX_DURATION_SECONDS = 1800

# For the surfaces that name no top-up (payment.NO_PRICING_PROFILES).
FREE_CALL_NOTE_NO_PRICING = (
    "This is the workspace's one short call abroad. It is paid from the workspace's credit, "
    "so do not call it free, and it ends after 2 minutes."
)
FREE_CALL_NOTE = f"{FREE_CALL_NOTE_NO_PRICING} Later calls abroad need one top-up."

# Refusals the user clears by paying (payment.PAYMENT_CODES). Prod
# 2026-10-08..11-07: 586 dials hit the destination-payment gate across 393
# connector workspaces. The call is not placed and nothing is held for it, so
# the details live only in the conversation; the step below hands them back so
# the retry after checkout needs no re-asking. sessions.phone.quote answers the
# same gates up front.
PAYMENT_GATE_CODES = payment.PAYMENT_CODES
# Past this the arguments are not repeated; the model still has them.
_RETRY_ARGUMENTS_MAX_CHARS = 4000


def _retry_same_call_step(body: dict[str, Any]) -> str | None:
    """Keep the refused call, and retry it unchanged once the user has paid.

    None where the surface names no way to pay: the refusal already says the
    call was not placed, and a retry would be refused the same way.
    """
    if payment.hides_pricing():
        return None
    step = (
        "The call was not placed and nothing was charged. Keep this call: once the user "
        "has paid, call sessions.phone.create again with the same body, without asking "
        "them for the details again."
    )
    arguments = json.dumps({"body": body}, separators=(",", ":"), ensure_ascii=False)
    if len(arguments) > _RETRY_ARGUMENTS_MAX_CHARS:
        return step
    return f"{step} Retry arguments: {arguments}"


# The monthly spending cap counts spend, not balance, so adding credit does
# not clear it. The dashboard has no spending-cap screen: only the
# `billing.spending_cap.update` action changes it, so never send the user to
# the billing page for this one.
SPENDING_CAP_REACHED_CODE = "SPENDING_CAP_REACHED"
SPENDING_CAP_UPDATE_ACTION_ID = "billing.spending_cap.update"
_SPENDING_CAP_CAUSE = (
    "The workspace reached its monthly spending cap. Adding credit does not clear it."
)
SPENDING_CAP_REACHED_NEXT_STEP = (
    f"{_SPENDING_CAP_CAUSE} A workspace owner can raise or remove the cap with "
    f"{SPENDING_CAP_UPDATE_ACTION_ID} on https://mcp.speko.ai/mcp. Do not retry before "
    "the cap changes."
)

# The synthesis provider does not know the voice id. Prod 2026-10-19..21: 20
# ElevenLabs voice_not_found failures, mostly near-miss spellings of public
# voice ids typed from memory, and one non-UUID id sent to Cartesia.
VOICE_NOT_FOUND_NEXT_STEP = (
    "The provider does not have that voice id. Pick a voice from voices.list and pass "
    "its id exactly (do not type a voice id from memory), or omit voice to use the "
    "provider's default."
)

# `transfer_call` builtin config failed the save-time schema. Prod
# 2026-10-19..21: 12 rejections, every one a guessed shape (`phoneNumber`,
# `to` at the top level, a bare string destination) because the description
# said only `config?: any`.
BUILTIN_CONFIG_INVALID_CODE = "BUILTIN_CONFIG_INVALID"
BUILTIN_CONFIG_INVALID_NEXT_STEP = (
    "Fix source.config to the builtin's shape. transfer_call: {'destinations':[{'label':"
    "'Front desk','to':'+12015551234','mode':'warm'}]} (1-10 destinations, each with a "
    "label and an E.164 to; optional defaultMode 'warm'|'blind', ringingTimeout seconds, "
    "fallback {strategy: 'return_to_assistant'|'take_message'|'end_call', message?}). "
    "search_knowledge_base: {'knowledgeBaseId':'<id>'}."
)

# The synthesis provider started and then sent no audio within the stall
# deadline (prod 2026-10-20..21: 56 a day, OpenAI TTS). It is transient and
# says nothing about the request, so a retry is the right move; the generic
# fallback did not say whether retrying was safe or how to get around a stuck
# provider.
PROVIDER_TIMEOUT_CODE = "PROVIDER_TIMEOUT"

S2S_EVALUATION_UNSUPPORTED_CODE = "S2S_EVALUATION_UNSUPPORTED"
S2S_EVALUATION_UNSUPPORTED_NEXT_STEP = (
    "This agent runs speech-to-speech, and simulated test calls only run cascade "
    "(STT -> LLM -> TTS) agents. Ask the user whether to switch it, then call "
    "agents.update with {'runMode': 'cascade'} (or use Models > Architecture > "
    "Cascaded in the dashboard) and start the test call again. To keep it "
    "speech-to-speech, test it with a real phone call instead."
)
SYNTHESIZE_PROVIDER_TIMEOUT_NEXT_STEP = (
    "The voice provider stalled before returning audio; the request itself is fine and "
    "no audio was delivered. Retry the same request once. If it stalls again, route "
    "around that provider: drop any model pin, or set constraints.allowedProviders.tts "
    "to a different provider (for example ['cartesia'] or ['inworld'])."
)

# Every synthesis provider the request allowed failed, often a 429 from the one
# pinned provider. Prod 2026-11 had one org resend the same Munsit-pinned
# request 48 times in 13 minutes on the generic "Retry" step.
SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP = (
    "Every voice provider this request allowed failed, so the same request fails the same "
    "way. Route around them before retrying: drop any model or voice pin, or set "
    "constraints.allowedProviders.tts to a different provider (for example ['cartesia'] "
    "or ['inworld'])."
)

# Platform's wording for a refused own key ("Your ElevenLabs key was rejected
# (401). Check the key and its credit, ..."). A customer rotated three Gateway
# -> BYOK keys to fix one (2026-12-15). Match the whole per-provider line, not
# the bare phrase: the curated ALL_PROVIDERS_FAILED hint quotes
# "`Your ElevenLabs key was rejected (401)` means ..." as an example, and a bare
# substring match sent managed-key failures to this step (2026-12-31).
BYOK_KEY_REJECTED_PATTERN = re.compile(
    r"Your [\w .()-]+ key was rejected \(\d{3}\)\. Check the key and its credit"
)
BYOK_KEY_REJECTED_NEXT_STEP = (
    "The workspace's own provider key, saved with PUT /v1/providers, was refused by the "
    "provider. Tell the user to replace it with PUT /v1/providers or remove it with "
    "DELETE /v1/providers/<provider> (both need an API key with the speko:credentials "
    "scope). gateway.provider_credentials keys serve the Router only and do not change "
    "this. Do not retry with the same key."
)

# The MCP stopped waiting, but Platform took the request and may still finish
# and bill it. A blind resend bills the same text twice.
SYNTHESIZE_READ_TIMEOUT_NEXT_STEP = (
    "The synthesis did not finish in time. The server may still complete and bill it, so "
    "sending this text again, whole or in parts, can bill it twice. Ask the user before "
    "sending it again."
)

UNPROCESSABLE_NEXT_STEP = (
    "Speko could not process this request as sent. Change it using the message above; "
    "do not retry it unchanged."
)

# A long file can run a batch provider past the rung deadline, so every provider
# "fails" on the same recording. One org resent it 14 times, a minute apart,
# on the old "Try again." / generic retry step.
ALL_PROVIDERS_FAILED_CODE = "ALL_PROVIDERS_FAILED"
TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP = (
    "Every transcription provider failed on this audio. A long recording can outlast "
    "the provider deadline, so do not resend the same file unchanged: split it into "
    "shorter clips, or retry once later."
)

# The Router's own refusals (`error.code`, lowercase): insufficient_credit on
# audio.transcribe and audio.synthesize, provider_error on audio.transcribe.
# `insufficient_credit` can come with a positive balance: the Router holds
# credit for recent requests for a few minutes after they finish, so an agent
# that told the user to top up was often wrong. `provider_error` came with the
# generic "Retry" step, and agents resent the same audio many times.
ROUTER_INSUFFICIENT_CREDIT_CODE = "insufficient_credit"
ROUTER_PROVIDER_ERROR_CODE = "provider_error"
TRANSCRIBE_PROVIDER_ERROR_NEXT_STEP = (
    "The provider could not return a complete transcript of this audio. Do not resend "
    "the same audio again and again. Retry once later, or send the audio in another "
    "format or as a shorter segment."
)


async def _router_credit_offer(exc: http_client.SpekoApiError) -> str | None:
    """Confirm exhaustion on Platform without replaying the audio request."""
    if (
        exc.status_code != 402
        or exc.code != ROUTER_INSUFFICIENT_CREDIT_CODE
        or current_profile() not in payment.LINK_PROFILES
    ):
        return None
    try:
        await asyncio.wait_for(
            http_client.call_speko_api("POST", "/v1/credits/router-credit-check"),
            timeout=3,
        )
    except http_client.SpekoApiError as check:
        # Control and subscribers keep the original Router guidance.
        if (
            check.status_code == 402
            and check.code == http_client.INSUFFICIENT_CREDITS_CODE
            and check.starter_url
            and check.top_up_url
        ):
            return payment.payment_step(check)
    except (http_client.SpekoAuthError, asyncio.TimeoutError):
        pass
    return None


def _router_insufficient_credit_next_step() -> str:
    wait = (
        "If the balance is positive, recent requests still hold part of it for a few "
        "minutes. Wait a few minutes and retry before you ask the user to top up."
    )
    if session_can_call("credits.balance.get"):
        return f"Call credits.balance.get to read the balance. {wait}"
    return f"Ask the user to check the credit balance in the Speko dashboard. {wait}"


# The workspace's automatic number purchase failed. Platform keeps that outcome
# and replays it on every later call without contacting the carrier again, so
# the generic "Retry" step produced identical 502s. A number bought by hand
# replaces the automatic one. The ChatGPT, connector and Replit profiles serve
# calling without the purchase tools, so only the Phone numbers page is named there.
PHONE_NUMBER_PROVISIONING_FAILED_CODE = "PHONE_NUMBER_PROVISIONING_FAILED"
AVAILABLE_NUMBERS_MAX_LIMIT = 50
_PHONE_NUMBER_PURCHASE_TOOLS = ("phone_numbers.available.search", "phone_numbers.create")


# Where plans are sold, numbers come only with a plan (BILLING_POLICY.md §6.3):
# a workspace with no plan, or at the cap of extras, is refused before anything
# is ordered, and an extra past the plan's numbers is charged to the card, so
# only a person in the dashboard buys one. A retry or a top-up changes nothing.
PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD = "PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD"
PHONE_NUMBER_PLAN_CODES = frozenset(
    {
        "PHONE_NUMBER_PLAN_REQUIRED",
        "PHONE_NUMBER_PLAN_LIMIT_REACHED",
        PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD,
    }
)


def _phone_number_plan_next_step(code: str | None = None) -> str:
    if payment.hides_pricing():
        # Allowed wording on these surfaces: a feature the current plan lacks.
        return (
            "A phone number is not available on this workspace's current plan, so nothing "
            "was ordered or charged and retrying fails the same way."
        )
    without = (
        "Without a number, outbound calls go out from the shared Speko number, except a "
        "Pipecat agent's; inbound calls need a number of the workspace's own."
    )
    if code == PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD:
        return (
            "Every number the plan includes is taken, and one more is an extra charged to "
            "the workspace's card, which only a person signed in to the dashboard can buy. "
            "Do not retry and do not offer a top-up: tell the user to buy it on the Phone "
            "numbers page of the dashboard, or to import a number from their own carrier. "
            + without
        )
    if code == "PHONE_NUMBER_PLAN_LIMIT_REACHED":
        return (
            "This workspace's plan already holds every phone number it may take. Do not "
            "retry and do not offer a top-up: tell the user to release a number, upgrade "
            "the plan in the dashboard (Settings → Billing), or import a number from their "
            "own carrier. " + without
        )
    return (
        "Phone numbers come only with a plan on this workspace, and it has no plan. Do "
        "not retry and do not offer a top-up: tell the user to choose a plan in the "
        "dashboard (Settings → Billing), or to import a number from their own carrier. " + without
    )


def _phone_provisioning_failed_next_step() -> str:
    step = (
        "Automatic phone-number setup failed for this workspace and will not be attempted "
        "again, so retrying returns the same error. "
    )
    profile = current_profile()
    if payment.hides_pricing():
        # No purchase is named where the surface names no price.
        step += "The call was not placed. "
        if session_can_call("support.ticket.create"):
            step += "support.ticket.create opens a ticket with the Speko team. "
        return step.rstrip()
    if all(profile_serves_tool(name, profile) for name in _PHONE_NUMBER_PURCHASE_TOOLS):
        step += (
            "Tell the user, and with their approval (quote the price "
            "phone_numbers.available.search returns, or that the plan includes the "
            "number) buy one with phone_numbers.available.search then "
            "phone_numbers.create, or have them buy it on the Phone numbers page. "
        )
    else:
        step += "Tell the user to buy a number on the Phone numbers page. "
    return step + (
        "Then place the call again. If buying fails too, tell the user to contact Speko support."
    )


# `GET /v1/calls/:id/recording` answers 404 for four unrelated reasons, and every
# one of them used to fall through to the default at the bottom of
# `next_step_for_error`: "Retry the Speko MCP request". That is what turned one
# agent's post-test-call review into 1,078 requests in 151 seconds. The recording
# finalizes AFTER the call ends (LiveKit `egress_ended` lands after
# `room_finished`), so the first read ALWAYS 404s - and the error itself told the
# model to try again. Platform had already answered `retryable: false` on the
# wire; the client parsed it away before anything could read it.
RECORDING_NOT_AVAILABLE_CODE = "RECORDING_NOT_AVAILABLE"
RECORDING_DISABLED_CODE = "RECORDING_DISABLED"

# Recording lifecycle states that can never become a recording, from
# `recordingStatus` in `apps/server/src/db/schema.ts`. That column is plain text
# under a TypeScript cast, not a Postgres enum, so an unrecognized value is
# possible - and anything unrecognized lands on the bounded-wait wording below,
# which is capped and therefore safe to be wrong about.
RECORDING_TERMINAL_STATES = frozenset({"failed", "suppressed", "discarded"})

# Where readiness is read back, per surface. The two routes serialize the SAME
# `voiceSession.recordingStatus` column under two different spellings -
# `recording_status` at `routes/calls.ts:727`, `recordingStatus` at
# `routes/sessions.ts:3840` - so one hard-coded field name is wrong on one of
# them, and an agent that looks for the other spelling concludes the field is
# missing. Both ids address the same row, so either read works; this just sends
# each caller to its own sibling tool.
RECORDING_READINESS_READ = {
    "calls": "`recording_status` from calls.get(<call id>)",
    "sessions": "`recordingStatus` from sessions.get(<session id>)",
}

_RECORDING_PENDING_TEMPLATE = (
    "The recording is still finalizing - it lands shortly AFTER the call ends, so a 404 on "
    "the first read is expected. Wait about 5 seconds, read {readiness}, and call this tool "
    "again only once it reads 'ready'. Do not call it in a loop: give up after about 24 checks "
    "(~2 minutes) and tell the user the recording never finalized."
)

RECORDING_PENDING_NEXT_STEP = _RECORDING_PENDING_TEMPLATE.format(
    readiness=RECORDING_READINESS_READ["calls"]
)

RECORDING_PENDING_NEXT_STEP_SESSIONS = _RECORDING_PENDING_TEMPLATE.format(
    readiness=RECORDING_READINESS_READ["sessions"]
)

# The remaining states are read off THIS error body, so they name no field: the
# recording status arrived with the 404 and needs no second read to confirm.
RECORDING_TERMINAL_NEXT_STEP = (
    "This recording will never exist - its recording status is terminal (failed, suppressed or "
    "discarded; recording can be off for this workspace or this call). Do not retry. Read "
    "what was said with sessions.transcript.get(<session id>) and tell the user why there is "
    "no audio."
)

# `expired` is derived on read (`services/recording-retention.ts`): the call had
# a recording, but its audio is past the 30-day retention window and deleted.
RECORDING_EXPIRED_STATE = "expired"

RECORDING_EXPIRED_NEXT_STEP = (
    "This call's recording has expired: Speko keeps call audio for 30 days after the call, "
    "then deletes it, so it can no longer be played or downloaded. Do not retry. Tell the user "
    "the audio is past retention; sessions.transcript.get(<session id>) may still have what "
    "was said."
)

# `status: 'ready'` still 404s when the row has no stored object path, so "ready"
# is not the same thing as "fetchable" and polling cannot fix this one.
RECORDING_MISSING_FILE_NEXT_STEP = (
    "The recording status reads 'ready' but the stored recording is missing, so retrying "
    "returns this same 404. Do not retry; tell the user the audio is unrecoverable for this "
    "call and give them the call id."
)

RECORDING_DISABLED_NEXT_STEP = (
    "Recording is not configured on this Speko server, so no call on it has one. Do not retry "
    "and do not try other call ids; read sessions.transcript.get(<session id>) instead."
)


NOT_FOUND_NEXT_STEP = (
    "Nothing in this workspace matches that id, or it belongs to another organization. Check "
    "the id against a list read (sessions.list, agents.list) before calling again. Do not "
    "retry the same request unchanged - it fails identically."
)

# Platform's own verdict, used ONLY inside the 404 branch and only after the
# coded branches above. It is deliberately not consulted at other statuses:
# `retryable` is curated for some codes and inferred from the code's category
# for the rest (`inferRetryable` in `apps/server/scripts/generate-error-registry.mjs`
# answers true only for `provider` and `quota`), so plenty of states that clear
# on their own are stamped `retryable: false` - EXPORT_BUSY answers 429,
# PHONE_NUMBER_PROVISIONING_IN_PROGRESS and SOUND_NOT_READY answer 409. Telling
# an agent never to retry those would be this bug's mirror image. No such code
# answers 404, which is why the flag is trustworthy here and nowhere else yet.
NON_RETRYABLE_NEXT_STEP = (
    "The Speko API marked this failure `retryable: false`, so an identical request fails "
    "identically. Fix what the message names, or tell the user what blocked it - do not retry."
)


def _is_not_found_code(code: str) -> bool:
    """True for every "the thing is not there" code, without enumerating them.

    In `packages/core/src/lib/errors/registry.generated.ts` the `not_found`
    category is exactly the codes ending in `_NOT_FOUND` (16 of them:
    AGENT_NOT_FOUND, SESSION_NOT_FOUND, VOICE_NOT_FOUND, ...) and no code
    outside that category ends that way, so the suffix is a safe test at 404.
    The bare REST `NOT_FOUND` that `enrichErrors` stamps on, and the action
    layer's unregistered `ACTION_NOT_FOUND` nested under `error.code`, both
    reach us too.
    """
    return code == "NOT_FOUND" or code.endswith("_NOT_FOUND")


def _recording_next_step(resource_status: str | None, *, path: str) -> str:
    """What to do about a `RECORDING_NOT_AVAILABLE` 404 in `resource_status`.

    `pending`, `uploading`, `null` and anything unrecognized are still in flight
    and get the bounded wait; the terminal states, `expired` and the missing-file
    case get a hard stop, because no number of retries can change them. One session route
    omits `status` entirely (the Daily branch at `routes/sessions.ts:4357`), and
    it lands on the bounded wait - wrong about the cause, but capped.
    """
    if resource_status == RECORDING_EXPIRED_STATE:
        return RECORDING_EXPIRED_NEXT_STEP
    if resource_status in RECORDING_TERMINAL_STATES:
        return RECORDING_TERMINAL_NEXT_STEP
    if resource_status == "ready":
        return RECORDING_MISSING_FILE_NEXT_STEP
    if path.startswith("/v1/sessions/"):
        return RECORDING_PENDING_NEXT_STEP_SESSIONS
    return RECORDING_PENDING_NEXT_STEP


CREATE_AGENT_TOOL_NEXT_STEP = (
    "For agents.tools.create, pass a body like {'name':'lookup_order',"
    "'description':'Look up an order by id.',"
    "'parameters':{'type':'object','properties':{}},"
    "'source':{'kind':'webhook','url':'https://...','secret':'<min 8 chars>'}}."
)

TOOL_SOURCE_KINDS = ("inline", "webhook", "builtin", "integration")

# Mirrors `toolSimulationSettingSchema` / `MAX_SIMULATION_RESPONSE_BYTES` in
# apps/server/src/services/simulated-tool-execution.ts. The server stays the
# authority; this only turns the common mistakes into a readable error before
# a round trip.
TOOL_SIMULATION_MODES = ("live", "mock")
MAX_TOOL_SIMULATION_RESPONSE_BYTES = 8_192
TOOL_SIMULATION_NEXT_STEP = (
    "Pass simulation as {'mode':'live'} or {'mode':'mock','response':<any JSON>}; "
    "omit it for the default (every simulated run mocks the tool), or send "
    "null on update to return to that default."
)
TOOL_SIMULATION_FIELD_DOC = (
    "simulation?: how the tool behaves in SIMULATED runs (automated reliability "
    "checks, Test Set evals, test calls; real calls always run it). Omit for the "
    "default: every simulated run mocks it. {mode:'live'} runs it for real in "
    "every simulated run (only for tools safe to repeat). "
    "{mode:'mock', response?: any JSON, <=8192 UTF-8 bytes serialized} never runs it "
    "in a simulated run and returns `response` as the tool result (a string "
    "as-is, anything else as JSON) so a workflow tool node's outputBindings "
    "still fill, e.g. {'question':'What days can you start?'}; without it the "
    "model gets a generic 'not executed' result."
)

_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_PHONE_FORMATTING_RE = re.compile(r"[\s().\-\u00a0]")
# A dialer string such as "+12015551234,,1": keys belong in telephony.dtmf.
_DIAL_STRING_SUFFIX_RE = re.compile(r"^\+[1-9]\d{6,14}[,wWpP;]")


def _strip_phone_formatting(value: Any) -> str | None:
    """'+1 (201) 555-1234' -> '+12015551234'; anything else is returned as is.

    Only separators are removed. A number without a leading '+' is left alone:
    adding a country code would be a guess about who gets dialled.
    """
    if not isinstance(value, str):
        return None
    compact = _PHONE_FORMATTING_RE.sub("", value)
    return compact if _E164_RE.match(compact) else value


ACTION_TOOL_NAME_BY_FUNCTION = {
    "get_organization": "organization.get",
    "get_credit_balance": "credits.balance.get",
    "create_top_up_link": "billing.top_up_link.create",
    "list_credit_ledger": "credits.ledger.list",
    "get_usage_summary": "usage.summary.get",
    "list_agents": "agents.list",
    "preview_stacks": "agents.preview_stacks",
    "create_agent": "agents.create",
    "get_agent": "agents.get",
    "update_agent": "agents.update",
    "delete_agent": "agents.delete",
    "list_agent_tools": "agents.tools.list",
    "create_agent_tool": "agents.tools.create",
    "get_agent_tool": "agents.tools.get",
    "update_agent_tool": "agents.tools.update",
    "delete_agent_tool": "agents.tools.delete",
    "deploy_agent": "agents.deploy",
    "rollback_agent": "agents.rollback",
    "list_agent_versions": "agents.versions.list",
    "test_call_agent": "agents.test_call",
    "get_test_call_run": "agents.test_call.get",
    "create_session": "sessions.create",
    "create_phone_session": "sessions.phone.create",
    "list_sessions": "sessions.list",
    "get_session": "sessions.get",
    "get_session_transcript": "sessions.transcript.get",
    "get_session_recording": "sessions.recording.get",
    "list_agent_calls": "agents.calls.list",
    "get_call": "calls.get",
    "get_call_recording": "calls.recording.get",
    "list_phone_numbers": "phone_numbers.list",
    "search_available_phone_numbers": "phone_numbers.available.search",
    "create_phone_number": "phone_numbers.create",
    "get_phone_number": "phone_numbers.get",
    "update_phone_number": "phone_numbers.update",
    "delete_phone_number": "phone_numbers.delete",
    "create_knowledge_base": "knowledge_bases.create",
    "list_knowledge_bases": "knowledge_bases.list",
    "get_knowledge_base": "knowledge_bases.get",
    "delete_knowledge_base": "knowledge_bases.delete",
    "list_knowledge_documents": "knowledge_bases.documents.list",
    "create_knowledge_document": "knowledge_bases.documents.create",
    "get_knowledge_document": "knowledge_bases.documents.get",
    "delete_knowledge_document": "knowledge_bases.documents.delete",
    "finalize_knowledge_document": "knowledge_bases.documents.finalize",
    "list_agent_evals": "agents.evals.list",
    "create_agent_eval": "agents.evals.create",
    "run_agent_eval": "agents.evals.run",
    "get_eval": "evals.get",
    "list_monitors": "agents.monitors.list",
    "create_monitor": "agents.monitors.create",
    "update_monitor": "agents.monitors.update",
    "delete_monitor": "agents.monitors.delete",
    "list_monitor_events": "agents.monitors.events.list",
    "list_online_eval_results": "agents.monitoring.results.list",
    "inspect_workspace": "migration.workspace.inspect",
    "build_session_config": "migration.session_config.build",
    "parse_external_config": "migration.external_config.parse",
    "render_briefing": "migration.briefing.render",
    "create_share_card": "share_cards.create",
    "synthesize_speech": "audio.synthesize",
    "get_synthesis_link": "audio.synthesis.get",
    "transcribe_audio": "audio.transcribe",
}

ACTION_TOOL_NAMES = list(ACTION_TOOL_NAME_BY_FUNCTION.values())

SPEKO_API_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Structured JSON payload returned by the Speko API or a Speko MCP helper. "
        "Fields vary by tool and endpoint."
    ),
    "additionalProperties": True,
}

READ_ONLY_ACTION_TOOL_NAMES = {
    "get_organization",
    "get_credit_balance",
    "list_credit_ledger",
    "get_usage_summary",
    "list_agents",
    "preview_stacks",
    "get_agent",
    "list_agent_tools",
    "get_agent_tool",
    "list_agent_versions",
    "get_test_call_run",
    "list_sessions",
    "get_session",
    "get_session_transcript",
    "get_session_recording",
    "list_agent_calls",
    "get_call",
    "get_call_recording",
    "list_phone_numbers",
    "search_available_phone_numbers",
    "get_phone_number",
    "list_knowledge_bases",
    "get_knowledge_base",
    "list_knowledge_documents",
    "get_knowledge_document",
    "list_agent_evals",
    "get_eval",
    "list_monitors",
    "list_monitor_events",
    "list_online_eval_results",
    "inspect_workspace",
    "build_session_config",
    "parse_external_config",
    "render_briefing",
    "get_synthesis_link",
}

# Tools whose result is rendered by a bundled MCP App. A host without the
# `io.modelcontextprotocol/ui` extension ignores the metadata and still gets
# the tool's text block, so binding one is additive.
APP_CONFIG_BY_FUNCTION: dict[str, AppConfig] = {
    "synthesize_speech": AUDIO_PLAYER_APP,
    # A refreshed link plays in the same player (tkt_f3aea6b394f24a18: ChatGPT
    # showed only a text link on every refresh).
    "get_synthesis_link": AUDIO_PLAYER_APP,
    "create_top_up_link": TOP_UP_APP,
}

# Extra `_meta` merged alongside the app binding, for hosts that read their own
# key rather than the standard one.
APP_META_BY_FUNCTION: dict[str, dict[str, Any]] = {
    "synthesize_speech": AUDIO_PLAYER_META,
    "get_synthesis_link": SYNTHESIS_LINK_PLAYER_META,
    "create_top_up_link": TOP_UP_META,
}

# `destructiveHint` covers more than deletes: OpenAI's plugin guidelines (6.3)
# count overwriting and irreversible sends too, and allow `false` only for
# additive writes. `update_agent` overwrites the live agent in place, and
# `create_phone_session` places a real, billed call that cannot be taken back.
DESTRUCTIVE_ACTION_TOOL_NAMES = {
    "delete_agent",
    "delete_agent_tool",
    "rollback_agent",
    "delete_phone_number",
    "delete_knowledge_base",
    "delete_knowledge_document",
    "delete_monitor",
    "update_agent",
    "create_phone_session",
}


# --- Profile-dependent tool text ---------------------------------------------
#
# One image serves every profile, and the profile is fixed per deployment, so
# the text a tool carries is chosen at registration. A description names a tool
# only where the profile serves it (a model sent to an unserved tool dead-ends
# on "Unknown tool"), and prices only where the profile serves a quote or
# payment tool (`payment.profile_shows_prices`).


def _serves(name: str, profile: str | None) -> bool:
    return profile_serves_tool(name, profile)


def synthesize_body_doc(profile: str | None) -> str:
    voice_source = (
        "a vendor-specific voice id copied from voices.list"
        if _serves("voices.list", profile)
        else "a vendor-specific voice id"
    )
    pin_source = (
        "a 'provider:model' id from models.list such as 'soniox:tts-rt-v2'; on a "
        "Speko-managed key, pin a model models.list marks priced: true"
        if _serves("models.list", profile)
        else "a 'provider:model' id such as 'soniox:tts-rt-v2'; on a Speko-managed key, "
        "pin a model the catalog marks priced: true"
    )
    saved_source = (
        "the list pronunciations.update saves"
        if _serves("pronunciations.update", profile)
        else "the workspace's saved list"
    )
    return (
        "JSON body for POST /v1/synthesize. Required: text (1-50000 chars, must contain a "
        "speakable character) and intent ({language, region?: string, optimizeFor?: "
        "'balanced'|'accuracy'|'latency'|'cost'}). language is a lowercase 2-3 letter code "
        "with an optional uppercase region: 'en' or 'en-US', not 'en_US', 'en-us' or "
        f"'English'. Optional: voice ({voice_source}; never typed from memory; omit it to "
        "get the provider's default), model (upstream model such as 'inworld-tts-2' or "
        "'tts-rt-v2'), speed (0.5-2), instructions (speaking-style text, applied only when "
        "the resolved model is instruction-capable), spokenForm (bool; normalizes markdown, "
        "URLs and numbers before synthesis), pronunciations ([{word, sayAs}], up to 500; use it "
        "when a word is mispronounced or an acronym is spelled out: {word: 'SUMIFS', sayAs: "
        "'sum ifs'}; matches whole words in any letter case; for this request only), "
        f"useSavedPronunciations (bool; also apply {saved_source}; an entry in pronunciations "
        "wins; on by default in an OAuth session, send false to leave it out), "
        "speakBracketedText (bool; text in [square brackets] is not spoken unless "
        "this is true; voice tags such as [laughs] stay tags), sampleRate (omit it unless the "
        "user needs a specific rate: nearly every provider serves 24000; 16000, 44100 and "
        "48000 depend on the provider and model, and a 422 means this one cannot serve it), "
        "constraints ({allowedProviders?: {tts?: string[]}}; each entry is a "
        "lowercase provider key such as 'inworld' or 'soniox', or "
        f"{pin_source}). The tool takes no reference audio and does not clone a voice."
    )


def transcribe_audio_url_doc(profile: str | None) -> str:
    recording_tools = [
        name for name in ("sessions.recording.get", "calls.recording.get") if _serves(name, profile)
    ]
    recordings = (
        f" Signed recording URLs from {' and '.join(recording_tools)} work directly."
        if recording_tools
        else ""
    )
    return (
        "HTTPS URL of the audio file (mp3, wav, m4a, ogg, flac, webm; up to 25 MB) that "
        "downloads without a sign-in. Google Drive and Dropbox share links to a FILE are "
        "accepted and converted to direct downloads; in Drive the file must be shared as "
        f"'Anyone with the link'.{recordings}"
    )


def transcribe_synthesis_id_doc(profile: str | None) -> str:
    if not _serves("audio.synthesize", profile):
        return "Not used on this server: send audio_url."
    return (
        "The synthesis_id an audio.synthesize result returned. Use it instead of audio_url "
        "to transcribe that clip: it works after the link expires (the audio is "
        "kept about 24 hours). Send audio_url or synthesis_id, not both."
    )


def create_agent_body_doc(profile: str | None) -> str:
    tiers = (
        " The stack tiers available for a given description, and their stt/llm/tts "
        "components, are reported by agents.preview_stacks."
        if _serves("agents.preview_stacks", profile)
        else ""
    )
    migrated = (
        " Migrated agents supply agent_create_payload from migration.external_config.parse, "
        "which already carries an intent."
        if _serves("migration.external_config.parse", profile)
        else ""
    )
    return (
        "JSON body for POST /v1/agents. Required shape: {name: string, systemPrompt: "
        "string, intent: {language: string, optimizeFor?: 'latency'|'quality'|'cost', "
        "region?: string}}. intent.optimizeFor selects which failover stack the server "
        "pins: 'quality' is the premium tier, 'latency' the fastest tier, 'cost' the "
        "cheapest. intent.region defaults to 'usa'. The intent field is routing metadata "
        f"describing how to route the agent's audio, not a use-case string.{tiers}{migrated} "
        "Optional turnHandling ({profile?: 'conversational'|'ivr', dtmfToolDescription?: "
        "string, onMachine?: 'leave_message'|..., amdPrompt?: string, ...}). On OUTBOUND "
        "calls the keypad tool (send_dtmf) arms when answering-machine detection (AMD) or "
        "the menu wording (English, Spanish, Dutch, French, German) identifies an automated "
        "menu; with profile 'ivr' it also arms when AMD ends without a human verdict (a long "
        "menu with no pause). Profile 'ivr' arms it from the first turn only on inbound and "
        "web calls. Keep telephony.amd enabled on calls that must press keys: with AMD "
        "disabled the keypad never arms on an outbound call and the agent can only speak "
        "digits."
    )


def create_agent_doc(profile: str | None) -> str:
    tiers = (
        " Stack tiers and their components for a given description are reported by "
        "agents.preview_stacks."
        if _serves("agents.preview_stacks", profile)
        else ""
    )
    return (
        "Create a Speko agent.\n\n"
        "Never send endCall: the end_call tool is always on and {'enabled': false} is "
        "rejected with 400. To keep the agent from hanging up early, say so in "
        "systemPrompt.\n\n"
        "The agent is pinned to the failover stack matching intent.optimizeFor (quality / "
        f"latency / cost) and intent.region.{tiers}"
    )


def preview_stacks_doc(profile: str | None) -> str:
    create = (
        "\n\nagents.create takes the chosen tier as intent.optimizeFor (Quality = 'quality', "
        "Fastest = 'latency', Cheapest = 'cost') plus intent.region, and pins that tier's "
        "failover stack, so the created agent matches the preview."
        if _serves("agents.create", profile)
        else ""
    )
    return (
        "Preview the three voice-stack tiers for an agent before it is created.\n\n"
        "Returns the recommendation the dashboard's agent create shows: three tiers, each "
        "with its STT, LLM and TTS components. The dashboard labels them premium = "
        '"Quality", balanced = "Fastest" and cost_optimized = "Cheapest". The region '
        f"defaults to USA.{create}"
    )


# `webhooks` and `onHuman: 'hangup'` are refused on ChatGPT
# (`refuse_chatgpt_only_fields`), so its text does not offer them.
def update_agent_body_doc(profile: str | None) -> str:
    chatgpt = profile == CHATGPT_PROFILE
    on_human = (
        ""
        if chatgpt
        else "onHuman?: 'hangup'|'continue' ('hangup': Realtime outbound calls hang up "
        "without a word when a live person answers), "
    )
    webhooks = (
        ""
        if chatgpt
        else ", webhooks ({preCall?|postCall?|status?|analysis?|recording?: {url: string, "
        "headers?: object, timeoutMs?: 100-8000}|null}|null)"
    )
    transfer = (
        "; the agent can transfer a call or bring someone in only with a transfer_call "
        "tool from agents.tools.create"
        if _serves("agents.tools.create", profile)
        else ""
    )
    return (
        "JSON body for PATCH /v1/agents/{id}. All fields optional; only supplied fields "
        "change, and null clears a nullable field. Fields: name (string, <=120 chars), "
        f"systemPrompt (string{transfer}), voice (string|null), intent ({{language: BCP-47 string, "
        "optimizeFor?: 'latency'|'quality'|'cost'}), llmOptions ({temperature?: 0-2, "
        "maxTokens?: int, model?: string, reasoningEffort?: 'none'|'minimal'|'low'|'medium'|"
        "'high'|'xhigh' (nearest value on any reasoning model, ignored elsewhere), "
        "backendModel?: OpenAI LLM id or 'gpt-6.3-astra' (GPT-Live agents: the model that "
        "reasons behind the voice, default gpt-5.6-luna), backendInputAudio?: bool (also "
        "hand that backend the caller's audio; gpt-6.3-astra only)}|null), "
        "stackPreferences ({allowedProviders?: {stt?|llm?|tts?|s2s?: string[]}}|null), "
        "sttOptions ({keywords?: string[] <=200 entries, language?: string, workload?: "
        "'conversation'|'transcription'|'narration', diarization?: bool, speakersExpected?: "
        "1-10, smartFormat?: bool, fillerWords?: bool, profanityFilter?: bool, "
        "wordTimestamps?: bool, providerOptions?: {provider: {param: value}}, <=2KB "
        "serialized}|null), ttsOptions ({speed?: 0.5-2, model?: string, workload?: same "
        "enum, providerOptions?: same shape}|null), runMode ('cascade'|'s2s'), "
        "backgroundAudio ({ambient?: {clip: 'office-ambience'|'city-ambience'|"
        "'forest-ambience'|'crowded-room'|'keyboard-typing'|'keyboard-typing2' OR soundId: "
        "a sound library id (exactly one of the two), volume?: 0-16, linear gain where 1 = "
        "the clip's own level; office-ambience needs ~5-10 to be audible, crowded-room "
        "distorts past ~1.6}, toolSound?: {same clip|soundId choice, volume?: 0-16 (default "
        "0.6), minDurationMs?: 0-10000 (default 600), startDelayMs?: 0-5000 (default 0)} — "
        "plays while a tool call is in flight so a slow webhook is not dead air}|null), "
        "speechNormalization ({pronunciationDictionary?: {term: spoken}, textReplacements?: "
        "{from: to}}|null), turnHandling ({profile?: 'conversational'|'ivr', vad?: "
        "{provider: 'silero'|'ai-coustics'}, noiseCancellation?: {enabled: boolean, model?: "
        "'quail'|'quail-voice-focus'}, endpointing?: {minDelay?: int ms, maxDelay?: int ms}, "
        "interruption?: {mode?: 'adaptive'|'vad', minDuration?: int ms, minWords?: int}, "
        "turnDetection?: boolean|'stt', turnDetector?: 'smart_turn'|'speko_turn_v1', "
        "contextThreshold?: boolean, heardBy?: 'content'|'timing', keypad?: boolean, "
        "keypadAllowedKeys?: string[] (subset of 0-9 * #; the only keys send_dtmf may "
        "press), textGate?: boolean, recordCallerKeypad?: boolean (record keys the caller "
        "presses; default off), dtmfToolDescription?: string, amdPrompt?: string, "
        "waitForCallee?: boolean, onMachine?: 'hangup'|'leave_message'|'agent_decides'|"
        f"'continue' ('continue' ignores a voicemail verdict), {on_human}voicemailMessage?: "
        "string, voicemailSoundId?: string (a ready sound from the sound library, played "
        "verbatim into the mailbox under leave_message instead of speaking "
        "voicemailMessage), holdTimeoutSeconds?: int 60-7200 (seconds a phone menu/hold "
        "queue may hold the line before the call ends; default 600; never past "
        "maxDurationSeconds), machineBudgetSeconds?: int 30-600 (seconds on a voicemail "
        "greeting or an unanswered call screener before the call ends; default 120)}|null; "
        "no other keys are accepted. On outbound calls the keypad tool (send_dtmf) arms when "
        "answering-machine detection or the menu wording identifies an automated menu, or, "
        "with profile 'ivr', when AMD ends without a human verdict; never with telephony.amd "
        "disabled. Profile 'ivr' arms it from the first turn only on inbound and web calls), "
        "outboundDtmf (string|null: keys every outbound call presses after answer, before "
        "the agent speaks, to replay a menu path you already know, e.g. '8w2'; 0-9 * # and w "
        "or , for a 0.5s pause, <=64 chars; a per-call telephony.dtmf wins), "
        "maxDurationSeconds (int 30-14400|null: hard cap on each of the agent's phone calls "
        "when the call names none; default 3600; a per-call value wins)"
        f"{webhooks}."
    )


CREATE_PHONE_SESSION_BODY_DOC = (
    "JSON body for POST /v1/sessions/phone. Required: to (E.164 string, e.g. "
    "'+12015551234') plus either agentId (string) or intent ({language: BCP-47 string, "
    "optimizeFor?: 'balanced'|'accuracy'|'latency'|'cost'}). Optional: from (E.164 "
    "string; defaults to an owned phone number), channel ('phone'|'whatsapp'; 'whatsapp' "
    "calls from a workspace WhatsApp number: `from`, else the agent's; the callee must "
    "have granted call permission, else WHATSAPP_CALL_PERMISSION_REQUIRED), runMode "
    "('cascade'|'s2s'; 's2s' hosts the call on the speech-to-speech model GPT-Live "
    "instead of an STT/LLM/TTS cascade and wins over the agent's saved run mode), voice "
    "(string), systemPrompt (string), firstMessage (string), timezone (IANA), llm "
    "({temperature?: 0-2, "
    "maxTokens?: int}), ttsOptions ({sampleRate?: int, speed?: number, workload?: "
    "'conversation'|'transcription'|'narration', providerOptions?: {provider: {param: "
    "value}}, <=2KB serialized}), sttOptions ({keywords?: string[] <=200 entries, "
    "language?: string, workload?: same enum, diarization?: bool, speakersExpected?: "
    "1-10, smartFormat?: bool, fillerWords?: bool, profanityFilter?: bool, "
    "wordTimestamps?: bool, providerOptions?: same shape}), telephony ({region?: string, "
    "amd?: {mode: 'agent'|'carrier'|'disabled' (default 'agent'), timeoutSeconds?: int "
    "<=60}, dtmf?: keys on answer ('ww1w8')}), constraints ({allowedProviders?: "
    "{stt?|llm?|tts?: string[]}}), metadata (object), maxDurationSeconds (int, minimum "
    "30; maximum 3600 for s2s or 14400 for cascade; the limit cuts the call "
    "mid-sentence, so a call held in a phone queue needs 1800-3600), "
    "ringTimeoutSeconds (int 20-45, default 45, rings before no-answer), idleRePrompts "
    "(agent shape minus enabled), handoff ({to: E.164, the user's own phone; name?: what "
    "to call them}; no agentId): adds the user to the call when asked for. Per-call "
    "fields win over agent defaults. Do not collect KYB fields. " + END_CALL_NOTE
)


def phone_session_doc(profile: str | None) -> str:
    prices = payment.profile_shows_prices(profile)
    caller_id = (
        "A workspace with no number usually calls from a shared Speko caller ID (US and "
        "Canada only) instead of buying one."
        if prices
        else "A workspace with no number usually calls from a shared Speko caller ID (US "
        "and Canada only)."
    )
    handoff_source = (
        "confirm the price quote's savedHandoffNumber if you have one, else ask once"
        if _serves("sessions.phone.quote", profile)
        else "ask once"
    )
    confirm_end = "; sessions.get confirms it ended" if _serves("sessions.get", profile) else ""
    hang_up = (
        f" Use sessions.end to hang up{confirm_end}." if _serves("sessions.end", profile) else ""
    )
    pricing = (
        "Phone calls are billed to the workspace's credit. `sessions.phone.quote` "
        "estimates the current price and says whether this workspace can call the number, "
        "without dialing."
        if prices
        else "Calls to some countries are not available on every workspace's balance or "
        "plan; such a call is refused before dialing and nothing is charged."
    )
    kyb = "; see phone_numbers.kyb.get" if _serves("phone_numbers.kyb.get", profile) else ""
    return (
        "Create an outbound phone session, dialing `body.to` from the workspace's own "
        f"number. {caller_id}\n\n"
        "Calls: firstMessage = AI disclosure + first question; clear answers are final; "
        "checks stay unspoken.\n\n"
        "Before calling a business about the user's own account, card or booking (bank, "
        "card issuer, airline, hotel, insurer, utility, government office, clinic), get the "
        "number to bring the user in on if the other side asks for the account holder: "
        f"{handoff_source}. Pass it as body.handoff.to (calls without agentId only). Ask "
        'once per task; after a no or "leave me out", never ask or offer again: call '
        "without it. Don't ask for other calls.\n\n"
        "maxDurationSeconds sets a hard call limit. ChatGPT and connector calls "
        "default to 5 minutes, or 30 with handoff; a phone-queue call needs 1800-3600 "
        f"(a shared caller ID stops at 10).{hang_up}\n\n"
        f"{pricing}\n\n"
        "A rejected call returns a code: AGENT_NOT_FOUND, PHONE_NUMBER_KYB_ACCESS_SUSPENDED "
        f"(compliance review pending; do not retry{kyb}), "
        "PHONE_NUMBER_PROVISIONING_CREDITS_REQUIRED / _PENDING / _FAILED, "
        "PHONE_NUMBER_CARD_REQUIRED, DESTINATION_REQUIRES_CARD, INSUFFICIENT_CREDITS. A 403 "
        "PHONE_NUMBER_SCOPE_REQUIRED needs a full reconnect (a token refresh cannot add "
        "it); PHONE_NUMBER_CONSENT_REQUIRED needs the workspace to accept the "
        "phone consent screen, no reconnect. A 2xx is not an answered call: "
        "no-answer, voicemail and carrier rejection show later in "
        "calls.get or sessions.transcript.get.\n\n"
        "Omit body.voice unless it came from this agent's configuration: an unknown "
        "voice id is not checked before dialing and can produce dead air. A Paxa "
        "voice works only on the models its GET /v1/voices entry lists."
    )


# Results carry what the request cost (see `_usage_fields`). The description
# says so only where the surface may name a dollar amount; elsewhere the
# docstring stays the description, byte for byte.
_COST_NOTE = (
    "`cost_usd`, when present, is what Speko charged for this job, and replaces any earlier "
    "estimate (0 when it ran on the workspace's own provider key). `balance_after_usd` is the "
    "credit balance after the charge."
)


def _with_cost_note(tool: Callable[..., Any], profile: str | None) -> str | None:
    if profile in payment.NO_PRICING_PROFILES:
        return None
    return f"{inspect.cleandoc(tool.__doc__ or '')}\n\n{_COST_NOTE}"


def profile_tool_texts(profile: str | None) -> dict[str, tuple[str | None, dict[str, str]]]:
    """Description and parameter text per tool function for ``profile``."""
    return {
        "synthesize_speech": (
            _with_cost_note(synthesize_speech, profile),
            {"body": synthesize_body_doc(profile)},
        ),
        "transcribe_audio": (
            _with_cost_note(transcribe_audio, profile),
            {
                "audio_url": transcribe_audio_url_doc(profile),
                "synthesis_id": transcribe_synthesis_id_doc(profile),
            },
        ),
        "create_agent": (
            create_agent_doc(profile),
            {"body": create_agent_body_doc(profile)},
        ),
        "preview_stacks": (preview_stacks_doc(profile), {}),
        "update_agent": (None, {"body": update_agent_body_doc(profile)}),
        "create_phone_session": (phone_session_doc(profile), {}),
    }


SYNTHESIZE_TIMESTAMPS_DOC = (
    "Also return start and end times in seconds for every sentence and word of the audio, to "
    "time scenes and subtitles to the voice. They are measured by transcribing the finished "
    "clip, which is billed as a transcription on top of the speech. The text of the result has "
    "every sentence time, and the word times of about the first 20 minutes; `words` in the "
    "structured result has all of them, for apps that read it."
)
SYNTHESIZE_PREVIEW_VOICES_DOC = (
    "Up to 4 voice ids to compare before choosing. Speaks only the first sentence of text (at "
    "most 200 characters) in each voice and returns one clip per voice; nothing else is "
    "synthesized. Each sample is billed as a normal synthesis."
)


async def synthesize_speech(
    body: Annotated[dict[str, Any], Field(description=synthesize_body_doc(None))],
    search_ref: Annotated[
        str | None,
        Field(
            description="Optional. The `search_ref` of the voices.search row the voice came "
            "from, copied unchanged. Omit it for a voice from anywhere else. It does not "
            "change the audio."
        ),
    ] = None,
    timestamps: Annotated[
        bool,
        Field(description=SYNTHESIZE_TIMESTAMPS_DOC),
    ] = False,
    preview_voices: Annotated[
        list[str] | None,
        Field(description=SYNTHESIZE_PREVIEW_VOICES_DOC),
    ] = None,
) -> ToolResult:
    """Synthesize speech from text, returning a download link and base64 audio.

    Routed across TTS providers by the intent. The result carries a signed
    download URL (valid up to 12 hours) to share, a `synthesis_id`, and the audio as
    base64 with its content type and sample rate when the clip is small enough
    to embed. To transcribe a stored clip, pass its `synthesis_id` to
    audio.transcribe, not the URL: the id keeps working after the link expires.
    A short clip served by the Router can come back as inline audio only, with
    no `synthesis_id` and no link; such a clip is not stored, so do not look
    for an id.

    Text that no allowed model takes in one request is voiced in parts, split
    at sentence ends, with one voice and model, and joined into one WAV. A
    joined file holds at most 69 minutes at 16 kHz, 46 at 24 kHz, 25 at 44.1 kHz
    or 23 at 48 kHz. Longer narrations come back as separate parts in order.
    One call works for less than 5 minutes: when time or credit runs out, the
    result has the finished parts and names the text that is missing, so only
    that text has to be sent again. Finished parts are billed.

    Served by the Speko Router when the request is one the Router's speech body
    can express, and by the Platform endpoint otherwise — a request naming
    `speed`, `instructions`, `spokenForm`, `pronunciations`,
    `speakBracketedText`, a bare `model` or more than one allowed provider keeps
    the knob it asked for rather than losing it. The Router needs a Speko API
    key, so the Platform endpoint serves every request of an OAuth session.
    """
    started = time.monotonic()
    repeat = top_up_refusal_memory.repeat_refusal(body, tool="audio.synthesize")
    if repeat is not None:
        raise ToolError(repeat)
    try:
        if preview_voices:
            return _with_unconfirmed_pronunciations(
                body, await _preview_voices(body, preview_voices, started=started)
            )
        text = body.get("text")
        clips: list[_Clip] | None = None
        language = _body_language(body)
        timed = timestamps and language is not None
        # A clip over the transcription limit cannot be timed, so it goes in parts at once.
        size = narration.PART_MAX_CHARS if timed and _outgrows_timing(body) else None
        if size is None:
            try:
                synthesized = await _synthesize_speech(body, search_ref)
            except ToolError as error:
                if _error_code(error) == TEXT_TOO_LONG_CODE and isinstance(text, str):
                    size = narration.part_size_from_refusal(str(error), text)
                if size is None:
                    raise
        if size is not None:
            synthesized, clips = await _narrate(
                body,
                search_ref,
                size=min(size, narration.PART_MAX_CHARS),
                timestamps=timed,
                started=started,
            )
    except ToolError as error:
        top_up_refusal_memory.remember(body, error)
        raise
    if timed and language is not None:
        synthesized = await _with_timings(
            synthesized,
            [_result_clip(synthesized)] if clips is None else clips,
            language,
            started=started,
        )
    elif timestamps:
        synthesized = with_text_line(
            synthesized, "No word times were made, because the request names no language."
        )
    synthesized = _with_unconfirmed_pronunciations(body, synthesized)
    if (synthesized.structured_content or {}).get("complete") is not False:
        synthesized = with_read_aloud_offer(synthesized)
    return await _with_audio_file(synthesized, tool="audio.synthesize", started=started)


async def _post_linked_synthesis(
    body: dict[str, Any], search_ref: str | None = None
) -> http_client.SpekoRawResponse:
    """POST /v1/synthesize asking for a stored link, with the long-clip timeout."""
    return await http_client.call_speko_api_raw(
        "POST",
        "/v1/synthesize",
        body={
            **body,
            "delivery": "link",
            # An API-key session must ask: the field takes the request off the Router.
            **(
                {"useSavedPronunciations": True}
                if http_client.router_bearer_token() is None
                and "useSavedPronunciations" not in body
                else {}
            ),
            **({"searchRef": search_ref} if search_ref else {}),
        },
        timeout=_LINKED_SYNTHESIS_TIMEOUT_S,
    )


async def _synthesize_speech(body: dict[str, Any], search_ref: str | None = None) -> ToolResult:
    # The Router body has no field for `search_ref`, and a ref must not change
    # which endpoint serves the request, so a Router synthesis drops it.
    router_token = http_client.router_bearer_token()
    router_payload = _router_speech_payload(body) if router_token else None
    if router_token and router_payload is not None and _router_audio_fits_inline(router_payload):
        try:
            return await _synthesize_via_router(router_payload, token=router_token)
        except http_client.SpekoApiError as exc:
            if exc.code not in _ROUTER_FALLBACK_CODES:
                # Same next step as the Platform path: a Router refusal used to
                # reach the model bare, with no hint at how to fix the request.
                raise tool_error(
                    exc,
                    next_step=await _router_credit_offer(exc)
                    or next_step_for_error(exc, path="/v1/synthesize"),
                ) from exc

    try:
        raw = await _post_linked_synthesis(body, search_ref)
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path="/v1/synthesize")) from exc
    if not raw.content:
        raise ToolError("Speko synthesize returned an empty body.")
    # A server with no media bucket, or one predating `delivery`, streams the
    # bytes instead; those keep the base64-only result.
    if raw.content_type.split(";", 1)[0].strip().lower() == "application/json":
        return await _linked_synthesis_result(raw.content)
    return _synthesis_result(
        raw.content,
        content_type=raw.content_type,
        sample_rate=body.get("sampleRate"),
    )


_PREVIEW_MAX_VOICES = 4
_PREVIEW_MAX_CHARS = 200

# Parts voiced side by side after the first.
_NARRATION_CONCURRENCY = 6
# The whole tool call ends inside `_LINKED_SYNTHESIS_TIMEOUT_S`, as one synthesis
# does. A part starts only when it should finish this long before that, which
# leaves time to join the parts. A slower part gets until `_NARRATION_WAIT_S`.
_NARRATION_FINISH_S = 35.0
_NARRATION_WAIT_S = 15.0
# How much slower than the slowest finished part the next one may run.
_NARRATION_PACE_MARGIN = 1.25
_NARRATION_RETRY_DELAY_S = 3.0
_JOIN_MIN_S = 5.0
# The server joins at most this many clips into one file.
_JOIN_MAX_PARTS = 100
_TIMING_MIN_S = 10.0
# Timing passes upload each part (~10 MB) to the transcriber, so they run two at
# a time: six at once answered 503 on a one-instance staging preview.
_TIMING_CONCURRENCY = 2
# Word times in the text block, for hosts whose model reads only that: about 20
# minutes of speech, and about 15,000 tokens.
_WORD_TIMES_MAX_CHARS = 40_000
_LANGUAGE_CODE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z]{2})?")


def _error_code(error: ToolError) -> str | None:
    return getattr(error.__cause__, "code", None)


def _is_unbilled(exc: Exception) -> bool:
    """Whether the server refused the request before a provider spoke any of it.

    A synthesis that fails after its first audio is billed, and a request with
    no answer may still finish. Only what is certain counts as unbilled.
    """
    if isinstance(exc, http_client.SpekoAuthError):
        return True
    if not isinstance(exc, http_client.SpekoApiError):
        return False
    if exc.status_code == 0:
        return isinstance(exc.__cause__, httpx.ConnectError | httpx.ConnectTimeout)
    if exc.code == ALL_PROVIDERS_FAILED_CODE or exc.code in payment.PAYMENT_CODES:
        return True
    return (
        400 <= exc.status_code < 500
        and exc.status_code != 408
        and not (exc.code or "").startswith("PROVIDER_")
    )


def _part_failure(exc: Exception) -> str:
    """Why a part failed. Leaves out "retry the request": that would bill every part again."""
    if payment.is_payment_refusal(exc):
        return str(tool_error(exc, next_step=next_step_for_error(exc, path="/v1/synthesize")))
    summary = http_client.error_summary(exc)
    trace_id = getattr(exc, "trace_id", None)
    return f"{summary} (trace_id={trace_id})" if trace_id else summary


async def _voice_part(
    part: narration.Part, body: dict[str, Any], *, give_up_at: float, search_ref: str | None = None
) -> Exception | None:
    """Voice one part. Fills in the part, and returns the error when it failed."""
    part.error, part.may_be_billed = None, False
    try:
        raw = await asyncio.wait_for(
            _post_linked_synthesis({**body, "text": part.text}, search_ref),
            timeout=max(1.0, give_up_at - time.monotonic()),
        )
        await _keep_part_audio(part, raw)
    except asyncio.TimeoutError as exc:
        failure: Exception = http_client.SpekoApiError(
            0, "Speko did not answer in time", code=http_client.READ_TIMEOUT_CODE
        )
        failure.__cause__ = exc
    except Exception as exc:
        # Whatever went wrong with this part, the finished parts still go out.
        failure = exc
        if not isinstance(exc, http_client.SpekoApiError | http_client.SpekoAuthError | ToolError):
            logger.warning("audio.synthesize could not voice a part: %s", type(exc).__name__)
            failure = ToolError("The part failed with an unexpected error.")
    else:
        return None
    part.error = _part_failure(failure)
    part.may_be_billed = not _is_unbilled(failure)
    return failure


async def _keep_part_audio(part: narration.Part, raw: http_client.SpekoRawResponse) -> None:
    content_type = raw.content_type.split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        try:
            answer = json.loads(raw.content)
        except ValueError:
            answer = None
        if (
            not isinstance(answer, dict)
            or not isinstance(answer.get("id"), str)
            or not str(answer.get("url")).startswith("https://")
        ):
            raise ToolError("Speko synthesize returned no audio link.")
        part.link = answer
        return
    if not raw.content:
        raise ToolError("Speko synthesize returned an empty body.")
    # The server voiced and billed the part but could not store it, so these
    # bytes are the only copy. PCM goes on as MP3: several WAV parts would not
    # fit in one tool result.
    link: dict[str, Any] = {"contentType": raw.content_type}
    part.audio = raw.content
    rate = re.search(r"rate=(\d+)", raw.content_type)
    if content_type in {"audio/pcm", "audio/l16"} and rate:
        sample_rate = int(rate.group(1))
        wav = _pcm_to_wav(raw.content, sample_rate)
        try:
            encoder = WavToMp3()
            part.audio = await asyncio.to_thread(encoder.feed, wav) + encoder.finish()
            link["contentType"] = "audio/mpeg"
        except Exception as exc:
            logger.warning("audio.synthesize could not make an MP3: %s", type(exc).__name__)
            part.audio = wav
            link["contentType"] = "audio/wav"
        link["sampleRate"] = sample_rate
        link["durationSeconds"] = round(len(raw.content) / (2 * sample_rate), 2)
    part.link = link


def _json_object(value: Any) -> dict[str, Any]:
    """An object field as the server reads it: it also takes the object as a JSON string."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _pinned_to(body: dict[str, Any], link: dict[str, Any]) -> dict[str, Any]:
    """The body for the other parts: the model and rate the first part got.

    The first part's route is one the caller allowed, and a single
    `provider:model` entry never fails over, so this only narrows the request.
    """
    pinned = dict(body)
    provider, model, rate = link.get("provider"), link.get("model"), link.get("sampleRate")
    if provider and model:
        constraints = _json_object(body.get("constraints"))
        allowed = _json_object(constraints.get("allowedProviders"))
        pinned["constraints"] = {
            **constraints,
            "allowedProviders": {**allowed, "tts": [f"{provider}:{model}"]},
        }
        # It can name another model than the one that answered.
        pinned.pop("model", None)
    if rate in (16_000, 24_000, 44_100, 48_000):
        pinned["sampleRate"] = rate
    return pinned


def _timing_max_seconds(sample_rate: Any) -> float:
    """The longest WAV that is small enough to transcribe."""
    rate = sample_rate if isinstance(sample_rate, int) else _DEFAULT_SPEECH_SAMPLE_RATE
    return _MAX_AUDIO_BYTES / (rate * 2)


def _outgrows_timing(body: dict[str, Any]) -> bool:
    text = body.get("text")
    limit = _timing_max_seconds(body.get("sampleRate"))
    return isinstance(text, str) and narration.longest_seconds(text) > limit


async def _voice_first_part(
    text: str, body: dict[str, Any], size: int, *, give_up_at: float, search_ref: str | None
) -> narration.Part:
    """The first part, made smaller when it is refused as too long. Raises as one call does."""
    size = min(size, narration.FIRST_PART_MAX_CHARS)
    while True:
        parts = narration.split_script(
            text, size, speak_bracketed=body.get("speakBracketedText") is True
        )
        if not parts:
            raise ToolError("text must contain at least one speakable character.")
        first = parts[0]
        failure = await _voice_part(first, body, give_up_at=give_up_at, search_ref=search_ref)
        if failure is None:
            return first
        if getattr(failure, "code", None) == TEXT_TOO_LONG_CODE and size > 100:
            size //= 2
            continue
        if isinstance(failure, ToolError):
            raise failure
        raise tool_error(
            failure, next_step=next_step_for_error(failure, path="/v1/synthesize")
        ) from failure


async def _voice_other_parts(
    parts: list[narration.Part], body: dict[str, Any], pace: float, *, deadline: float
) -> None:
    """Voice every part in `parts`, side by side. Fills them in; never raises for one.

    `pace` is characters per second. A part that cannot finish in the time left
    is not sent, because its audio would be billed and lost. A provider that is
    busy gets fewer parts at a time, after a wait, until the time runs out.
    Nothing new is sent after a refusal that the next part would get too, or
    after a second failure.
    """
    queue = deque(parts)
    running: dict[asyncio.Task[Exception | None], tuple[narration.Part, float]] = {}
    slots = _NARRATION_CONCURRENCY
    wait_until = 0.0
    waits = failures = 0
    stopped: str | None = None

    try:
        while True:
            while queue and stopped is None and len(running) < slots:
                part = queue[0]
                now = time.monotonic()
                needed = len(part.text) / pace * _NARRATION_PACE_MARGIN
                if max(now, wait_until) + needed > deadline - _NARRATION_FINISH_S:
                    queue.popleft()
                    # A part that met a busy provider keeps that reason.
                    part.error = (
                        part.error or "Not sent: there was not enough time left in this call."
                    )
                    continue
                if now < wait_until:
                    break
                queue.popleft()
                voicing = _voice_part(part, body, give_up_at=deadline - _NARRATION_WAIT_S)
                running[asyncio.create_task(voicing)] = (part, now)
            if not running:
                if not queue or stopped is not None:
                    break
                await asyncio.sleep(max(0.0, wait_until - time.monotonic()))
                continue
            waiting = queue and stopped is None and len(running) < slots
            done, _ = await asyncio.wait(
                running,
                timeout=max(0.0, wait_until - time.monotonic()) if waiting else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                part, started = running.pop(task)
                failure = task.result()
                if failure is None:
                    waits = 0
                    pace = min(pace, len(part.text) / max(0.001, time.monotonic() - started))
                    if part.audio is not None:
                        stopped = "Not sent: the server could not store the audio of another part."
                    continue
                code = getattr(failure, "code", None)
                status = getattr(failure, "status_code", 0)
                if code == TEXT_TOO_LONG_CODE and part.resplits < 3 and len(part.text) > 100:
                    pieces = narration.split_script(
                        part.text,
                        len(part.text) // 2,
                        offset=part.start,
                        speak_bracketed=body.get("speakBracketedText") is True,
                    )
                    for piece in pieces:
                        piece.resplits = part.resplits + 1
                    at = parts.index(part)
                    parts[at : at + 1] = pieces
                    queue.extendleft(reversed(pieces))
                    continue
                busy = status == 429
                down = code == ALL_PROVIDERS_FAILED_CODE and status >= 500 and not part.retried
                if busy or down:
                    # The parts still running are what the provider takes at a time.
                    slots = max(1, min(slots, len(running)))
                    pause = _NARRATION_RETRY_DELAY_S * 2 ** min(waits, 3)
                    pause = max(pause, getattr(failure, "retry_after_seconds", None) or 0)
                    wait_until = max(wait_until, time.monotonic() + pause)
                    waits += 1
                    if not part.may_be_billed:
                        part.retried = part.retried or down
                        queue.appendleft(part)
                        continue
                if payment.is_payment_refusal(failure):
                    top_up_refusal_memory.remember(
                        body, _with_cause(ToolError(part.error or ""), failure)
                    )
                failures += 1
                refused = 400 <= status < 500 and not busy
                if refused or isinstance(failure, http_client.SpekoAuthError) or failures > 1:
                    stopped = "Not sent, because another part failed."
    finally:
        # Only a cancelled tool call leaves parts running.
        for task in running:
            task.cancel()

    for part in queue:
        part.error = part.error or stopped


def _with_cause(error: ToolError, cause: Exception) -> ToolError:
    error.__cause__ = cause
    return error


async def _join_parts(
    parts: list[narration.Part], *, deadline: float
) -> tuple[dict[str, Any] | None, str]:
    """The stored parts as one file, or None and the reason. Joining bills nothing."""
    ids = [(part.link or {}).get("id") for part in parts]
    if not all(ids):
        return None, "The server could not store every part, so they are not joined into one file."
    if len(ids) > _JOIN_MAX_PARTS:
        return None, f"One joined file takes at most {_JOIN_MAX_PARTS} parts, so they are separate."
    left = deadline - time.monotonic()
    if left < _JOIN_MIN_S:
        return None, "There was no time left in this call to join the parts into one file."
    try:
        joined = await asyncio.wait_for(
            http_client.call_speko_api("POST", "/v1/synthesize/join", {"ids": ids}), timeout=left
        )
        if str(joined.get("url")).startswith("https://"):
            return joined, ""
        reason = "the server returned no link"
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        reason = http_client.error_summary(exc)
    except Exception as exc:
        # The parts are voiced and billed: they go out whatever happens here.
        logger.warning("audio.synthesize could not join the parts: %s", type(exc).__name__)
        reason = "the server did not answer in time"
    return None, f"The parts could not be joined into one file: {reason.rstrip('.')}."


def _joined_offsets(joined: dict[str, Any], parts: list[narration.Part]) -> list[Any] | None:
    """Where the server put each part in the joined file, when it says so for all of them."""
    placed = joined.get("parts")
    if not isinstance(placed, list) or len(placed) != len(parts):
        return None
    starts = [
        spot.get("offsetSeconds")
        for spot, part in zip(placed, parts, strict=True)
        if isinstance(spot, dict) and spot.get("id") == (part.link or {}).get("id")
    ]
    if len(starts) != len(parts) or not all(isinstance(start, int | float) for start in starts):
        return None
    return starts


def _part_entry(number: int, part: narration.Part, offset: float | None) -> dict[str, Any]:
    link = part.link or {}
    entry: dict[str, Any] = {
        "part": number,
        "start_char": part.start,
        "end_char": part.end,
        "offset_seconds": offset,
        "duration_seconds": part.seconds,
        "synthesis_id": link.get("id"),
        "provider": link.get("provider"),
        "model": link.get("model"),
    }
    if link.get("shortLinkUnavailable"):
        entry["short_link_unavailable"] = True
    elif link.get("url"):
        entry["url"] = link["url"]
        entry["expires_at"] = link.get("expiresAt")
    if part.audio is not None:
        entry["audio_base64"] = base64.b64encode(part.audio).decode("ascii")
        entry["content_type"] = link.get("contentType")
    return {key: value for key, value in entry.items() if value is not None}


def _part_line(entry: dict[str, Any]) -> str:
    facts = []
    if "offset_seconds" in entry:
        facts.append(f"starts {narration.format_timing(entry['offset_seconds'])}")
    if "duration_seconds" in entry:
        facts.append(f"{entry['duration_seconds']:.1f} s")
    if "url" in entry:
        where = entry["url"]
    elif "synthesis_id" in entry:
        where = (
            "stored, link temporarily unavailable; audio.synthesis.get with synthesis_id "
            f"'{entry['synthesis_id']}' gives one and bills nothing"
        )
    else:
        where = "not stored; its only copy is the audio in this result"
    about = f" ({', '.join(facts)})" if facts else ""
    return f"Part {entry['part']}{about}: {where}"


async def _narrate(
    body: dict[str, Any], search_ref: str | None, *, size: int, timestamps: bool, started: float
) -> tuple[ToolResult, list[_Clip]]:
    """Voice a script in parts: one joined file, or every finished part and what is missing.

    Also returns the clips to time, none of them when a part is missing.
    """
    text = str(body["text"])
    deadline = started + _LINKED_SYNTHESIS_TIMEOUT_S
    first_sent = time.monotonic()
    first = await _voice_first_part(
        text, body, size, give_up_at=deadline - _NARRATION_WAIT_S, search_ref=search_ref
    )
    now = time.monotonic()
    pace = len(first.text) / max(0.001, now - first_sent)
    link = first.link or {}
    # No longer than the model finishes in the time left, or than one timing pass takes.
    in_time = int(pace * (deadline - _NARRATION_FINISH_S - now) / _NARRATION_PACE_MARGIN) - 1
    size = min(size, max(narration.FIRST_PART_MAX_CHARS, in_time))
    if timestamps:
        seconds = _timing_max_seconds(link.get("sampleRate"))
        size = min(size, narration.chars_within(text, seconds))
    rest = narration.split_script(
        text[first.end :],
        size,
        offset=first.end,
        speak_bracketed=body.get("speakBracketedText") is True,
    )
    if first.audio is not None:
        for part in rest:
            part.error = "Not sent: the server could not store the audio of another part."
    elif rest:
        await _voice_other_parts(rest, _pinned_to(body, link), pace, deadline=deadline)

    parts = [first, *rest]
    voiced = [part for part in parts if part.voiced]
    missing = [part for part in parts if not part.voiced]
    offsets: list[Any] = narration.offsets(parts)
    joined, not_joined = None, ""
    if not missing and len(parts) > 1:
        joined, not_joined = await _join_parts(parts, deadline=deadline - _JOIN_MIN_S)
        if joined:
            offsets = _joined_offsets(joined, parts) or offsets
    entries = [
        _part_entry(number, part, offset)
        for number, (part, offset) in enumerate(zip(parts, offsets, strict=True), 1)
        if part.voiced
    ]
    merged = narration.merged_link(parts)
    clips = [
        _Clip(
            offset=offset,
            url=(part.link or {}).get("url"),
            synthesis_id=(part.link or {}).get("id"),
            audio=part.audio,
            content_type=str((part.link or {}).get("contentType")),
        )
        for part, offset in zip(parts, offsets, strict=True)
        if not missing and None not in offsets
    ]
    mixed = merged["model"] is None and len(voiced) > 1 and bool(link.get("model"))
    mixed_note = (
        "The parts were not all voiced by one model, so the voice can change between them."
        if mixed
        else ""
    )

    if joined:
        out = await _linked_result(
            {**merged, **joined},
            too_large_to_transcribe=(
                "This clip is larger than audio.transcribe accepts "
                f"({_MAX_AUDIO_BYTES // (1024 * 1024)} MB). To transcribe it, pass each "
                "synthesis_id in `parts` instead; nothing has to be synthesized again."
            ),
        )
        out.structured_content["parts"] = entries
        lines = [f"Voiced in {len(parts)} parts and joined into one file.", mixed_note]
        return with_text_line(out, "\n".join(filter(None, lines))), clips
    if len(parts) == 1 and first.audio is None:
        return await _linked_result(link), clips

    usage = _usage_fields(merged["usage"])
    notes = _spoken_text_notes(merged["warnings"])
    payload: dict[str, Any] = {
        "complete": not missing,
        "parts": entries,
        "provider": merged["provider"],
        "model": merged["model"],
        "sample_rate": link.get("sampleRate"),
        **usage,
    }
    if "pronunciationsApplied" in merged:
        payload["pronunciations_applied"] = merged["pronunciationsApplied"]
    if merged.get("savedPronunciationsApplied"):
        payload["saved_pronunciations_applied"] = True
    if notes:
        payload["warnings"] = notes
    route = " ".join(str(merged[key]) for key in ("provider", "model") if merged[key])
    count = f"{len(voiced)} of {len(parts)}" if missing else f"all {len(parts)}"
    lines = [
        f"Voiced {count} parts of the text{f' ({route})' if route else ''}."
        + (" The narration is not complete, so its parts are not joined." if missing else ""),
        not_joined,
        _usage_line(usage).strip(),
        *notes,
        mixed_note,
        *(_part_line(entry) for entry in entries),
    ]
    if missing:
        payload["missing_parts"], missing_lines = _missing_parts(parts, body, link)
        lines += missing_lines
    else:
        lines.append(
            "Play the parts in this order. All of the text is voiced and billed, so nothing has "
            "to be synthesized again."
        )
    if any(part.link and part.link.get("id") for part in voiced):
        lines.append(
            "audio.synthesis.get with a part's synthesis_id gives a fresh link for about 24 "
            "hours and bills nothing."
        )
    payload = {key: value for key, value in payload.items() if value is not None}
    out = result(payload, text="\n".join(filter(None, lines)), summary_only=True)
    unstored = [
        (part.audio, str((part.link or {}).get("contentType")))
        for part in voiced
        if part.audio is not None
    ]
    return with_unstored_audio(out, unstored), clips


def _missing_parts(
    parts: list[narration.Part], body: dict[str, Any], link: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """What was not voiced, and how to voice only that."""
    entries, lines = [], []
    for number, part in enumerate(parts, 1):
        if part.voiced:
            continue
        reason = part.error or "Not sent."
        entries.append(
            {
                "part": number,
                "start_char": part.start,
                "end_char": part.end,
                "text_excerpt": narration.excerpt(part.text),
                "reason": reason,
                "may_be_billed": part.may_be_billed,
            }
        )
        billed = (
            "It is not known whether this part was billed. Ask the user before sending it again."
            if part.may_be_billed
            else "This part was not billed."
        )
        lines.append(
            f"Missing part {number}: characters {part.start + 1} to {part.end} of the text, "
            f"{narration.excerpt(part.text)}. {reason} {billed}"
        )
    pinned = _pinned_to(body, link)
    same = {key: pinned[key] for key in ("constraints", "sampleRate") if key in pinned}
    lines.append(
        "Do not send the full text again: the finished parts are billed and would be billed "
        "again. To complete the narration, send only the text of the missing parts, one part "
        "per call, with the same voice"
        + (f" and {json.dumps(same)[1:-1]} so that it sounds the same." if same else ".")
    )
    return entries, lines


@dataclass(frozen=True)
class _Clip:
    """One finished clip to time, and where it starts in the narration."""

    offset: float
    url: str | None
    synthesis_id: str | None
    audio: bytes | None
    content_type: str


def _result_clip(synthesized: ToolResult) -> _Clip:
    payload = synthesized.structured_content or {}
    audio = payload.get("audio_base64")
    return _Clip(
        offset=0.0,
        url=payload.get("url"),
        synthesis_id=payload.get("synthesis_id"),
        audio=base64.b64decode(audio) if audio else None,
        content_type=str(payload.get("content_type") or "audio/wav"),
    )


def _body_language(body: dict[str, Any]) -> str | None:
    """The request's language. The server also takes `intent` as a bare code like "es"."""
    intent = body.get("intent")
    if isinstance(intent, str) and _LANGUAGE_CODE.fullmatch(intent.strip()):
        return intent.strip()
    language = _json_object(intent).get("language")
    return language if isinstance(language, str) and language else None


async def _time_clip(clip: _Clip, language: str) -> dict[str, Any]:
    """The transcription payload for one clip, with its `words`."""
    audio, content_type = clip.audio, clip.content_type
    if audio is None:
        url = clip.url
        if not url and clip.synthesis_id:
            url = (await _fresh_synthesis_link(clip.synthesis_id))["url"]
        if not url:
            raise ToolError("the clip has no link")
        audio, content_type = await _fetch_audio(url)
    out = await _transcribe_bytes(
        audio, content_type=content_type, language=language, keywords=None, word_timestamps=True
    )
    return out.structured_content or {}


def _word_time_lines(words: list[dict[str, Any]], max_chars: int) -> list[str]:
    """The word times for a model that reads only text, and which words are left out."""
    listed, count = narration.compact_words(words, max_chars)
    lines = []
    if count:
        lines += [
            "Word times (each word, then its start in seconds; the end follows only before a "
            "pause, otherwise the word ends within 0.05 s of the next start):",
            listed,
        ]
    if count < len(words):
        since = narration.format_timing(words[count]["start"])
        lines.append(
            f"This text leaves out the times of the last {len(words) - count} of {len(words)} "
            f"words, from {since} on. They are in `words` of the structured result, already paid "
            "for. If you cannot read that, use the sentence times above, which are complete; a "
            "new transcription is billed again."
        )
    return lines


async def _with_timings(
    synthesized: ToolResult, clips: list[_Clip], language: str, *, started: float
) -> ToolResult:
    """The result with sentence and word times. Never fails audio that is already billed."""
    if not clips:
        complete = (synthesized.structured_content or {}).get("complete") is not False
        reason = (
            "the length of a part is not known" if complete else "the narration is not complete"
        )
        return with_text_line(synthesized, f"No word times were made, because {reason}.")
    give_up_at = started + _LINKED_SYNTHESIS_TIMEOUT_S - _NARRATION_WAIT_S
    turn = asyncio.Semaphore(_TIMING_CONCURRENCY)

    async def one(clip: _Clip) -> dict[str, Any] | str:
        async with turn:
            left = give_up_at - time.monotonic()
            if left < _TIMING_MIN_S:
                return "not started: there was not enough time left in this call"
            try:
                return await asyncio.wait_for(_time_clip(clip, language), timeout=left)
            except asyncio.TimeoutError:
                return "the transcription did not finish in time and may be billed"
            except ToolError as exc:
                return str(exc).split("; trace_id=", 1)[0]
            except Exception as exc:
                logger.warning("audio.synthesize could not time a clip: %s", type(exc).__name__)
                return "the transcription failed"

    timed = await asyncio.gather(*(one(clip) for clip in clips))
    words: list[dict[str, Any]] = []
    problems: dict[int, str] = {}
    costs: list[Any] = []
    balances: list[float] = []
    for number, (clip, transcript) in enumerate(zip(clips, timed, strict=True), 1):
        if isinstance(transcript, str):
            problems[number] = transcript
            continue
        costs.append(transcript.get("cost_usd"))
        if "balance_after_usd" in transcript:
            balances.append(transcript["balance_after_usd"])
        heard = narration.offset_words(transcript.get("words") or [], clip.offset)
        words += heard
        warnings = transcript.get("warnings") or []
        if not heard:
            problems[number] = "the transcript has no word times"
        elif any(w.get("kind") in ("transcript_truncated", "words_truncated") for w in warnings):
            problems[number] = "the transcript stops before the end of the audio"

    payload = dict(synthesized.structured_content or {})
    sentences = narration.sentences_from_words(words)
    payload["sentences"], payload["words"] = sentences, words
    lines: list[str] = []
    if costs and not payment.hides_pricing():
        if "cost_usd" in payload and all(cost is not None for cost in costs):
            timing_cost = round(sum(costs), 6)
            payload["timing_cost_usd"] = timing_cost
            payload["cost_usd"] = round(payload["cost_usd"] + timing_cost, 6)
            lines.append(
                f"The word times cost {_usd(timing_cost)} more, "
                f"{_usd(payload['cost_usd'])} in total."
            )
        else:
            lines.append("The word times are billed as a transcription, on top of the speech.")
    if balances:
        payload["balance_after_usd"] = min(balances)
        lines.append(f"Balance after: {_usd(min(balances))}.")
    if problems:
        payload["timings_missing_parts"] = list(problems)
        lines.append(
            "Word times are missing or not complete. "
            + " ".join(
                (f"Part {number}: " if len(clips) > 1 else "") + reason.rstrip(".") + "."
                for number, reason in problems.items()
            )
            + " The audio itself is complete, so do not synthesize it again."
        )
        if any(clip.synthesis_id for clip in clips) and session_can_call("audio.transcribe"):
            lines.append(
                "audio.transcribe with a clip's synthesis_id and word_timestamps=true gives its "
                "word times, billed as a transcription."
                + (" Add the part's offset_seconds to them." if len(clips) > 1 else "")
            )
    if sentences:
        lines.append("Sentence times (start-end, m:ss):")
        lines.extend(
            f"[{narration.format_timing(sentence['start'])}-"
            f"{narration.format_timing(sentence['end'])}] {sentence['text']}"
            for sentence in sentences
        )
        used = sum(len(block.text) for block in synthesized.content if block.type == "text")
        used += sum(len(line) + 1 for line in lines)
        lines += _word_time_lines(words, min(_WORD_TIMES_MAX_CHARS, TEXT_CHAR_CEILING - used))
    timed_result = ToolResult(
        content=synthesized.content,
        structured_content=payload,
        meta=synthesized.meta,
        is_error=synthesized.is_error,
    )
    return with_text_line(timed_result, "\n".join(lines)) if lines else timed_result


async def _preview_voices(body: dict[str, Any], voices: list[str], *, started: float) -> ToolResult:
    """A short sample of the text in each voice, to choose one before the full run."""
    asked = list(dict.fromkeys(v.strip() for v in voices if isinstance(v, str) and v.strip()))
    chosen, left_out = asked[:_PREVIEW_MAX_VOICES], asked[_PREVIEW_MAX_VOICES:]
    if not chosen:
        raise ToolError("preview_voices needs at least one voice id.")
    sample = narration.first_sentence(
        str(body.get("text") or ""),
        _PREVIEW_MAX_CHARS,
        speak_bracketed=body.get("speakBracketedText") is True,
    )
    if not sample:
        raise ToolError("Send text with at least one sentence to preview the voices with.")

    samples = [narration.Part(0, len(sample), sample) for _ in chosen]
    failures = await asyncio.gather(
        *(
            _voice_part(
                part,
                {**body, "voice": voice},
                give_up_at=started + _LINKED_SYNTHESIS_TIMEOUT_S - _NARRATION_WAIT_S,
            )
            for part, voice in zip(samples, chosen, strict=True)
        )
    )
    if not any(part.voiced for part in samples):
        failure = failures[0]
        if isinstance(failure, ToolError):
            raise failure
        raise tool_error(
            failure, next_step=next_step_for_error(failure, path="/v1/synthesize")
        ) from failure

    previews: list[dict[str, Any]] = []
    lines = [f'Voice previews of: "{sample}"']
    for voice, part in zip(chosen, samples, strict=True):
        if not part.voiced:
            billed = " It may still be billed." if part.may_be_billed else ""
            previews.append(
                {"voice": voice, "error": part.error, "may_be_billed": part.may_be_billed}
            )
            lines.append(f"- {voice}: failed. {part.error}{billed}")
            continue
        entry = _part_entry(1, part, None)
        for key in ("part", "start_char", "end_char"):
            entry.pop(key)
        previews.append({"voice": voice, **entry})
        route = " ".join(str(entry[key]) for key in ("provider", "model") if key in entry)
        where = _part_line({**entry, "part": 1}).split(": ", 1)[1]
        lines.append(f"- {voice}{f' ({route})' if route else ''}: {where}")
    merged = narration.merged_link(samples)
    usage = _usage_fields(merged["usage"])
    payload: dict[str, Any] = {"sample_text": sample, "previews": previews, **usage}
    # The sample is one sentence, so a listed word that it does not have is no fault.
    notes = _spoken_text_notes(
        [w for w in merged["warnings"] if w.get("kind") != "pronunciations_unused"]
    )
    if "pronunciationsApplied" in merged:
        payload["pronunciations_applied"] = merged["pronunciationsApplied"]
    if merged.get("savedPronunciationsApplied"):
        payload["saved_pronunciations_applied"] = True
    if notes:
        payload["warnings"] = notes
    if left_out:
        payload["not_previewed"] = left_out
        lines.append(f"Not voiced (at most {_PREVIEW_MAX_VOICES}): {', '.join(left_out)}.")
    lines += [
        _usage_line(usage).strip(),
        *notes,
        "The full text is not voiced yet. audio.synthesize with the chosen voice and without "
        "preview_voices does that.",
    ]
    out = result(payload, text="\n".join(filter(None, lines)), summary_only=True)
    return with_unstored_audio(
        out,
        [
            (part.audio, str((part.link or {}).get("contentType")))
            for part in samples
            if part.audio is not None
        ],
    )


# Everything the Router's POST /v1/tts/speech body can express. Its shape is
# {routing, input, voice?, language?, audio}: narrower than the Platform body,
# with no speed, no speaking-style instructions, no spoken-form normalization
# and no pronunciations. A request naming anything outside this set is served by
# Platform rather than silently losing the knob it asked for.
_ROUTER_SPEECH_FIELDS = frozenset({"text", "intent", "voice", "sampleRate", "constraints"})
_ROUTER_SPEECH_INTENT_FIELDS = frozenset({"language", "optimizeFor"})

# Platform calls the quality objective `accuracy`; the Router calls it
# `quality`. The other three names are shared.
_ROUTER_OBJECTIVES = {
    "accuracy": "quality",
    "quality": "quality",
    "balanced": "balanced",
    "latency": "latency",
    "cost": "cost",
}

_DEFAULT_SPEECH_SAMPLE_RATE = 24000


def _router_speech_payload(body: dict[str, Any]) -> dict[str, Any] | None:
    """The Router body for this request, or None when it cannot express it."""
    if not isinstance(body, dict) or not set(body).issubset(_ROUTER_SPEECH_FIELDS):
        return None
    text = body.get("text")
    # Text with no letter or digit in any script is left to Platform, which answers
    # 400 "must contain at least one speakable character" at once; the Router does
    # not validate it and would hand it to a vendor (a blank narration hung for
    # ~33 s before Platform got this check on 2026-10-10). Same rule as
    # `isSpeechlessText` in apps/server/src/routes/synthesize.ts.
    if not isinstance(text, str) or not any(ch.isalnum() for ch in text):
        return None

    intent = body.get("intent") or {}
    if not isinstance(intent, dict) or not set(intent).issubset(_ROUTER_SPEECH_INTENT_FIELDS):
        return None
    objective = _ROUTER_OBJECTIVES.get(str(intent.get("optimizeFor") or "balanced"))
    if objective is None:
        return None

    routing: dict[str, Any] = {"mode": "auto", "objective": objective}
    constraints = body.get("constraints") or {}
    if constraints:
        if not isinstance(constraints, dict) or set(constraints) - {"allowedProviders"}:
            return None
        pins = (constraints.get("allowedProviders") or {}).get("tts") or []
        # Explicit routing names ONE provider and model. A candidate set is
        # something the Router body has no way to say, so it stays on Platform.
        if len(pins) != 1 or not isinstance(pins[0], str) or pins[0].count(":") != 1:
            return None
        provider, model = pins[0].split(":")
        routing = {"mode": "explicit", "provider": provider, "model": model}

    sample_rate = body.get("sampleRate") or _DEFAULT_SPEECH_SAMPLE_RATE
    if not isinstance(sample_rate, int):
        return None

    payload: dict[str, Any] = {
        "routing": routing,
        "input": text,
        "audio": {
            "encoding": "pcm_s16le",
            "sample_rate_hz": sample_rate,
            "channels": 1,
        },
    }
    voice = body.get("voice")
    if isinstance(voice, str) and voice:
        payload["voice"] = voice
    language = intent.get("language")
    if isinstance(language, str) and language:
        payload["language"] = language
    return payload


async def _synthesize_via_router(request_payload: dict[str, Any], *, token: str) -> ToolResult:
    """Synthesize through the Router's speech endpoint."""
    await require_open()
    response = await http_client.post_router_speech(request_payload, token=token)
    if not response.content:
        raise ToolError("The Speko Router returned an empty audio body.")
    sample_rate = request_payload["audio"]["sample_rate_hz"]
    # The Router labels the stream application/octet-stream. It is the format
    # this request asked for and got — headerless signed 16-bit PCM at the
    # requested rate. Raw PCM plays nowhere once saved to disk, so it leaves
    # here as WAV: a client that writes `audio_base64` to a file gets a file
    # that opens, and audio.transcribe accepts the same bytes.
    return _synthesis_result(
        _pcm_to_wav(response.content, sample_rate),
        content_type="audio/wav",
        sample_rate=sample_rate,
        provider=response.provider,
        model=response.model,
        billed_characters=response.usage_characters,
    )


def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """A 44-byte RIFF/WAVE header over signed 16-bit mono PCM."""
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


# Base64 is embedded only up to this many audio bytes, about three minutes of
# 24 kHz WAV. Above it the link carries the audio alone: a long narration's
# base64 on `/mcp` exceeded Cloud Run's 32 MiB response cap and answered 500
# twice in the week to 2026-10-10. 8 MB encodes to ~10.7 MB, well clear of it.
_INLINE_AUDIO_MAX_BYTES = MAX_AUDIO_BLOCK_BYTES

# The slowest speech the Router guard assumes. At this rate a text's audio is an
# upper bound, so text that passes the guard cannot outgrow the inline cap.
_SLOWEST_SPEECH_CHARS_PER_S = 10


def _router_audio_fits_inline(router_payload: dict[str, Any]) -> bool:
    """Whether the Router's audio for this text is sure to fit the inline cap.

    The Router answers with bytes only, so its audio has no download link and
    always rides inline. Text long enough to outgrow the cap goes to Platform,
    which links it instead of returning a response Cloud Run refuses to send.
    """
    bytes_per_char = router_payload["audio"]["sample_rate_hz"] * 2 / _SLOWEST_SPEECH_CHARS_PER_S
    return len(router_payload["input"]) * bytes_per_char <= _INLINE_AUDIO_MAX_BYTES


# A linked synthesis answers only once the whole clip is synthesized and
# stored, so the 60 s per-read default would cut off a long narration that the
# server goes on to finish and bill. It stays just under Cloud Run's 300 s
# request timeout: at 300 s Cloud Run cut the request first, and the user got a
# bare 504 instead of this server's error (67 in prod 2026-11).
_LINKED_SYNTHESIS_TIMEOUT_S = 285.0


def _stored_without_short_link(payload: dict[str, Any], usage_line: str = "") -> ToolResult:
    """Keep the synthesis ID and any inline bytes. Never send the fallback URL to the host."""
    payload.pop("url")
    payload.pop("expires_at")
    payload["short_link_unavailable"] = True
    text = (
        f"{usage_line}The audio is stored but a download link is temporarily unavailable. "
        f"Retry audio.synthesis.get with synthesis_id '{payload['synthesis_id']}' "
        "soon. Audio is kept about 24 hours from synthesis. Retrieving it is free."
    )
    return result(payload, text=text, summary_only=True)


def _with_unconfirmed_pronunciations(body: dict[str, Any], synthesized: ToolResult) -> ToolResult:
    """Say so when the server did not confirm the request's `pronunciations`.

    A server that predates the field drops it without an error, and the clip
    then has the mispronunciation the caller asked to fix.
    """
    confirmed = "pronunciations_applied" in (synthesized.structured_content or {})
    if confirmed or not body.get("pronunciations"):
        return synthesized
    note = (
        "The server did not confirm that it used `pronunciations`. If the words still sound "
        "wrong, write them in `text` the way they should be said."
    )
    return ToolResult(
        content=[*synthesized.content, TextContent(type="text", text=note)],
        structured_content=synthesized.structured_content,
        meta=synthesized.meta,
        is_error=synthesized.is_error,
    )


def _spoken_text_notes(warnings: Any) -> list[str]:
    """The server's warnings about text not spoken as written, one line each."""
    notes: list[str] = []
    for item in warnings if isinstance(warnings, list) else []:
        message = item.get("message") if isinstance(item, dict) else None
        if not isinstance(message, str) or not message:
            continue
        removed = item.get("removed")
        if isinstance(removed, list) and removed:
            message += " Not spoken: " + ", ".join(f"[{span}]" for span in removed) + "."
        notes.append(message)
    return notes


def _note_lines(notes: list[str]) -> str:
    return "".join(f"{note}\n" for note in notes)


async def _linked_synthesis_result(content: bytes) -> ToolResult:
    """The result for a `/v1/synthesize` answer with `delivery: 'link'`."""
    try:
        link = json.loads(content)
    except ValueError:
        link = None
    return await _linked_result(link)


async def _linked_result(link: Any, *, too_large_to_transcribe: str | None = None) -> ToolResult:
    url = link.get("url") if isinstance(link, dict) else None
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ToolError("Speko synthesize returned no audio link.")
    content_type = str(link.get("contentType") or "audio/wav")
    size = link.get("sizeBytes")
    payload: dict[str, Any] = {
        "url": url,
        "expires_at": link.get("expiresAt"),
        "content_type": content_type,
        "size_bytes": size,
        "sample_rate": link.get("sampleRate"),
    }
    synthesis_id = link.get("id")
    if isinstance(synthesis_id, str) and synthesis_id:
        payload["synthesis_id"] = synthesis_id
    duration = link.get("durationSeconds")
    if isinstance(duration, int | float):
        payload["duration_seconds"] = duration
    for key in ("provider", "model"):
        if link.get(key):
            payload[key] = link[key]
    usage = _usage_fields(link.get("usage"))
    payload.update(usage)
    if isinstance(link.get("pronunciationsApplied"), bool):
        payload["pronunciations_applied"] = link["pronunciationsApplied"]
    notes = _spoken_text_notes(link.get("warnings"))
    if notes:
        payload["warnings"] = list(notes)
    if link.get("savedPronunciationsApplied") is True:
        payload["saved_pronunciations_applied"] = True
        notes.insert(0, "The workspace's saved pronunciations were used.")

    # The bundled player (and hosts that save the payload) read `audio_base64`;
    # a text-only host gets nothing from it and relies on the URL in the text.
    audio = (
        await _download_synthesized_audio(url)
        if isinstance(size, int) and 0 < size <= _INLINE_AUDIO_MAX_BYTES
        else None
    )
    if audio:
        payload["audio_base64"] = base64.b64encode(audio).decode("ascii")

    if link.get("shortLinkUnavailable") and "synthesis_id" in payload:
        return _stored_without_short_link(payload, _usage_line(usage) + _note_lines(notes))

    if isinstance(duration, int | float):
        length = f"{duration:.1f} s"
    elif isinstance(size, int):
        length = f"{size} bytes"
    else:
        length = "audio"
    route = " ".join(str(payload[key]) for key in ("provider", "model") if key in payload)
    expires = f" until {payload['expires_at']}" if payload["expires_at"] else ""
    # audio.transcribe fetches at most _MAX_AUDIO_BYTES, so a longer clip is not
    # offered as its input: following that step would only fail.
    transcribe_step = (
        too_large_to_transcribe
        or "This clip is larger than audio.transcribe accepts "
        f"({_MAX_AUDIO_BYTES // (1024 * 1024)} MB); synthesize shorter text to "
        "transcribe it."
        if isinstance(size, int) and size > _MAX_AUDIO_BYTES
        else (
            f"To transcribe it, pass synthesis_id '{synthesis_id}' to audio.transcribe "
            "(not the URL, which expires)."
            if isinstance(synthesis_id, str) and synthesis_id
            else "Pass this URL as audio_url to audio.transcribe to transcribe it."
        )
    )
    # A user lost a clip when this link expired (tkt_02551956, 2026-10-30);
    # the stored audio outlives the link, so name the way back to it.
    relink_step = (
        f"\nIf the link has expired, call audio.synthesis.get with synthesis_id "
        f"'{synthesis_id}' for a fresh one (the audio is kept about 24 hours)."
        if "synthesis_id" in payload
        else ""
    )
    text = (
        f"Synthesized {length} of {content_type}{f' ({route})' if route else ''}.\n"
        f"Download link (valid{expires}): {url}\n"
        f"{_usage_line(usage)}"
        f"{_note_lines(notes)}"
        f"{transcribe_step}{relink_step}"
    )
    return result(payload, text=text, summary_only=True)


async def get_synthesis_link(
    synthesis_id: Annotated[
        str,
        Field(
            description=(
                "The synthesis_id an earlier audio.synthesize result returned "
                "alongside its download link."
            )
        ),
    ],
) -> ToolResult:
    """Get a fresh download link for audio an earlier audio.synthesize made.

    Use it when that result's link has expired. Nothing is
    synthesized or billed again. The audio is kept about 24 hours; after that
    this answers SYNTHESIS_AUDIO_NOT_FOUND and the text has to be synthesized
    again.
    """
    started = time.monotonic()
    link = await _fresh_synthesis_link(synthesis_id)
    payload: dict[str, Any] = {
        "synthesis_id": synthesis_id,
        "url": link["url"],
        "expires_at": link.get("expiresAt"),
        "content_type": link.get("contentType"),
        "size_bytes": link.get("sizeBytes"),
    }
    sample_rate = link.get("sampleRate")
    if isinstance(sample_rate, int):
        payload["sample_rate"] = sample_rate
    duration = link.get("durationSeconds")
    if isinstance(duration, int | float):
        payload["duration_seconds"] = duration

    # The same inline audio audio.synthesize gives, so the bundled player plays
    # a refreshed clip too (tkt_f3aea6b394f24a18); a Claude Code host also gets
    # it as an audio block below.
    size = payload["size_bytes"]
    audio = (
        await _download_synthesized_audio(payload["url"])
        if isinstance(size, int)
        and 0 < size <= _INLINE_AUDIO_MAX_BYTES
        and payload["url"].startswith("https://")
        else None
    )
    if audio:
        payload["audio_base64"] = base64.b64encode(audio).decode("ascii")

    if link.get("shortLinkUnavailable"):
        return with_audio_block(_stored_without_short_link(payload), tool="audio.synthesis.get")

    if isinstance(duration, int | float):
        length = f"{duration:.1f} s of "
    elif isinstance(size, int) and size > 0:
        length = f"{size} bytes of "
    else:
        length = ""
    expires = f" until {payload['expires_at']}" if payload["expires_at"] else ""
    text = (
        f"Stored {length}{payload['content_type'] or 'audio'} (synthesis_id '{synthesis_id}').\n"
        f"Download link (valid{expires}): {payload['url']}"
    )
    return await _with_audio_file(
        result(payload, text=text, summary_only=True),
        tool="audio.synthesis.get",
        started=started,
    )


async def _fresh_synthesis_link(synthesis_id: str) -> dict[str, Any]:
    """A fresh signed link for stored synthesis audio (GET /v1/synthesize/{id}/link).

    Shared by audio.synthesis.get and audio.transcribe's `synthesis_id`, so both
    re-sign the stored clip the same way and give the same next steps.
    """
    try:
        link = await http_client.call_speko_api(
            "GET", f"/v1/synthesize/{http_client.path_segment(synthesis_id)}/link"
        )
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(
            exc,
            next_step=(
                "Synthesize the text again with audio.synthesize."
                if getattr(exc, "code", None) == "SYNTHESIS_AUDIO_NOT_FOUND"
                else next_step_for_error(exc, path="/v1/synthesize")
            ),
        ) from exc
    if not isinstance(link, dict) or not isinstance(link.get("url"), str):
        raise ToolError("Speko returned no audio link.")
    return link


def _is_synthesis_download(url: str) -> bool:
    parsed = httpx.URL(url)
    return parsed.path.startswith("/audio/d/") and parsed.host in {
        "api.speko.ai",
        "api.speko.dev",
        httpx.URL(http_client.get_api_base()).host,
    }


@asynccontextmanager
async def _open_synthesized_audio(url: str) -> AsyncIterator[httpx.Response]:
    """The stored clip's response, body unread."""
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        # Follow only the single Speko -> GCS hop, and give any other redirect
        # back as it is. Keep the short link in both tool outputs, even when the
        # player reads the bytes now.
        async with client.stream("GET", url) as response:
            location = response.headers.get("location", "")
            if (
                response.status_code != 302
                or not _is_synthesis_download(url)
                or not location.startswith("https://storage.googleapis.com/")
            ):
                yield response
                return
        async with client.stream("GET", location) as response:
            yield response


async def _download_synthesized_audio(url: str) -> bytes | None:
    """The stored clip, for the inline payload; None leaves the link to carry it."""
    try:
        async with _open_synthesized_audio(url) as response:
            content = await response.aread()
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # The class name only: the message can carry the signed URL.
        logger.warning(
            "audio.synthesize could not read back the stored clip: %s", type(exc).__name__
        )
        return None
    if response.status_code != 200 or not content:
        logger.warning(
            "audio.synthesize could not read back the stored clip: http_%s", response.status_code
        )
        return None
    return content


# The MP3 copy is an extra: it gets what is left of the request's time, at most
# this long, and is skipped when little is left.
_MP3_COPY_TIMEOUT_S = 60.0
_MP3_COPY_MIN_S = 5.0
_MP3_READ_BYTES = 256 * 1024
# The server has one CPU for up to 80 requests, so long clips take turns. A clip
# that is already made does not wait long for one.
_mp3_copy_turn = asyncio.Semaphore(2)
_MP3_TURN_WAIT_S = 10.0


async def _mp3_copy(url: str) -> bytes | None:
    """The stored WAV as an MP3 small enough to attach; None when it is too long for that."""
    async with _open_synthesized_audio(url) as response:
        response.raise_for_status()
        encoder, mp3 = WavToMp3(), bytearray()
        async for chunk in response.aiter_bytes(_MP3_READ_BYTES):
            mp3 += await asyncio.to_thread(encoder.feed, chunk)
            # The header gives the length; a WAV without one is measured as it grows.
            if max(encoder.expected_bytes, len(mp3)) > MAX_AUDIO_BLOCK_BYTES:
                return None
        mp3 += await asyncio.to_thread(encoder.finish)
    return bytes(mp3) if len(mp3) <= MAX_AUDIO_BLOCK_BYTES else None


async def _with_audio_file(synthesized: ToolResult, *, tool: str, started: float) -> ToolResult:
    """The result with its clip attached as a file, for the hosts that take one.

    A WAV over the attachment limit is attached as an MP3 copy. Its link still
    gives the WAV.
    """
    if not needs_compressed_copy(synthesized):
        return with_audio_block(synthesized, tool=tool)
    try:
        await asyncio.wait_for(_mp3_copy_turn.acquire(), timeout=_MP3_TURN_WAIT_S)
        try:
            left = started + _LINKED_SYNTHESIS_TIMEOUT_S - time.monotonic()
            if left < _MP3_COPY_MIN_S:
                raise TimeoutError
            mp3 = await asyncio.wait_for(
                _mp3_copy(synthesized.structured_content["url"]),
                timeout=min(_MP3_COPY_TIMEOUT_S, left),
            )
        finally:
            _mp3_copy_turn.release()
    except Exception as exc:
        # An extra copy must never fail a synthesis that is already billed.
        # The class name only: the message can carry the signed URL.
        logger.warning("%s could not make the MP3 copy: %s", tool, type(exc).__name__)
        return with_text_line(synthesized, COMPRESSED_COPY_FAILED_TEXT)
    if mp3 is None:
        return with_audio_block(synthesized, tool=tool)
    return with_compressed_copy(synthesized, mp3, tool=tool)


def _synthesis_result(
    audio: bytes,
    *,
    content_type: str,
    sample_rate: Any,
    provider: str | None = None,
    model: str | None = None,
    billed_characters: int | None = None,
) -> ToolResult:
    payload: dict[str, Any] = {
        "audio_base64": base64.b64encode(audio).decode("ascii"),
        "content_type": content_type,
        "size_bytes": len(audio),
        "sample_rate": sample_rate,
    }
    if provider:
        payload["provider"] = provider
    if model:
        payload["model"] = model
    # The Router reports what it billed for, never what it cost, so no dollar
    # amount is derived here.
    billed = ""
    if billed_characters is not None and not payment.hides_pricing():
        payload["billed_quantity"] = billed_characters
        payload["billed_unit"] = "characters"
        # The text line is all a text-only host reads of this result.
        billed = f" Billed for {billed_characters:,} characters."
    return result(
        payload,
        # The payload is base64 audio; rendering it as text would flood the
        # model's context with megabytes of useless characters.
        text=f"Synthesized {len(audio)} bytes of {content_type}.{billed}",
        summary_only=True,
    )


def _amount(value: Any) -> float | int | None:
    """A finite, non-negative number, or None (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _usage_fields(usage: Any) -> dict[str, Any]:
    """What the server says it billed for one synthesis or transcription.

    Claude priced a 17.5-minute narration at "$1-2" from the phone call rate
    because no result said what a request had cost. The server's `usage` is the
    only source: a missing or malformed field is left out, never estimated, and
    a server that sends no `usage` leaves the result as it was. A surface that
    names no dollar amount (payment.NO_PRICING_PROFILES) gets none of it.
    """
    if not isinstance(usage, dict) or payment.hides_pricing():
        return {}
    fields: dict[str, Any] = {}
    cost = _amount(usage.get("costUsd"))
    if cost is not None:
        fields["cost_usd"] = cost
    quantity, unit = _amount(usage.get("billedQuantity")), usage.get("billedUnit")
    if quantity is not None and isinstance(unit, str) and unit:
        fields["billed_quantity"] = quantity
        fields["billed_unit"] = unit
    rate = usage.get("rate")
    if isinstance(rate, dict):
        rate_usd, per = _amount(rate.get("usd")), rate.get("per")
        if rate_usd is not None and isinstance(per, str) and per:
            fields["rate"] = {"usd": rate_usd, "per": per}
    balance = usage.get("balanceAfterUsd")
    # A balance can be negative, so it is not held to `_amount`'s floor.
    if (
        isinstance(balance, int | float)
        and not isinstance(balance, bool)
        and math.isfinite(balance)
    ):
        fields["balance_after_usd"] = balance
    return fields


def _usd(value: float) -> str:
    """Dollars, with enough digits that a nonzero amount never reads as zero.

    Four decimals down to $0.0001. Below that, two significant digits, so a
    $0.000021 charge does not print as $0.0000.
    """
    size = abs(value)
    if value == 0 or size >= 1:
        return f"${value:.2f}"
    if size >= 0.0001:
        return f"${value:.4f}"
    decimals = min(1 - math.floor(math.log10(size)), 12)
    return f"${value:.{decimals}f}"


def _usage_line(fields: dict[str, Any]) -> str:
    """`_usage_fields` as one text line, for a result whose payload is not rendered."""
    parts: list[str] = []
    if "cost_usd" in fields:
        basis = ""
        if "billed_quantity" in fields:
            basis = f"{fields['billed_quantity']:,} {fields['billed_unit']}"
            if "rate" in fields:
                basis += f" at {_usd(fields['rate']['usd'])} per {fields['rate']['per']}"
            basis = f" ({basis})"
        parts.append(f"Cost: {_usd(fields['cost_usd'])}{basis}.")
    if "balance_after_usd" in fields:
        parts.append(f"Balance after: {_usd(fields['balance_after_usd'])}.")
    return f"{' '.join(parts)}\n" if parts else ""


# Router refusals the Platform endpoint can still serve. Everything else — a
# provider error, a timeout, a rate limit — is a real failure and is raised
# rather than retried on a second backend, which would transcribe and bill the
# same audio twice.
_ROUTER_FALLBACK_CODES = frozenset(
    {
        "unsupported_media",
        "capability_unsupported",
        "authentication_failed",
        "invalid_request",
        "no_eligible_route",
    }
)

# Platform routing DEMOTES candidates that cannot serve a canonical parameter
# rather than SELECTING one that can, so an unpinned `wordTimestamps` request
# answers 422 no_capable_provider even though a capable model exists. Platform
# widens this pin with other rungs that can also return word timings (Deepgram
# nova-3 on the batch path), so the pin is no longer a single point of failure.
# The Router needs no equivalent, because its automatic routing filters on the
# capability itself.
_WORD_TIMESTAMP_STT_PIN = "gemini:gemini-3.5-transcribe"


def _is_wav(audio: bytes) -> bool:
    """Whether the bytes are a RIFF/WAVE container."""
    return len(audio) >= 12 and audio[:4] == b"RIFF" and audio[8:12] == b"WAVE"


def _normalize_audio_url(url: str) -> str:
    """Turn file shares into downloads without dropping their access keys."""
    try:
        httpx.URL(url)  # urllib silently strips control characters from malformed links.
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return url
        host = parsed.hostname
        query = parse_qsl(parsed.query, keep_blank_values=True)
        if host in {"drive.google.com", "docs.google.com"} and not parsed.params:
            file_id = None
            match = re.fullmatch(
                r"/file/d/([A-Za-z0-9_-]+)(?:/(?:view|edit|preview))?/?", parsed.path
            )
            if host == "drive.google.com" and match:
                file_id = match.group(1)
            elif parsed.path == "/uc" or (host == "drive.google.com" and parsed.path == "/open"):
                file_id = next((value for key, value in query if key == "id"), None)
            if file_id and re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
                # `resourcekey` is an access key and travels with the file. A link
                # already in the `uc` download form keeps everything else too
                # (`confirm`/`uuid` are Drive's own download tokens); share links
                # drop their UI parameters (`usp=sharing`).
                kept = {"resourcekey"} if parsed.path != "/uc" else None
                download_query = [("export", "download"), ("id", file_id)]
                download_query.extend(
                    (key, value)
                    for key, value in query
                    if key not in {"export", "id"} and (kept is None or key in kept)
                )
                return "https://drive.google.com/uc?" + urlencode(download_query)
        elif host in {"www.dropbox.com", "dropbox.com"} and parsed.path.startswith(
            ("/s/", "/scl/fi/")
        ):
            download_query = [(key, "1" if key == "dl" else value) for key, value in query]
            if not any(key == "dl" for key, _ in query):
                download_query.append(("dl", "1"))
            return parsed._replace(query=urlencode(download_query)).geturl()
    except (httpx.InvalidURL, ValueError, TypeError):
        # Invalid links still reach the fetch guard, which gives a safe error.
        pass
    return url


def _reject_non_audio_link(url: str) -> None:
    """Known document and folder links cannot turn into an audio download."""
    try:
        parsed = urlparse(url)
        host, path = parsed.hostname, parsed.path
    except ValueError:
        return
    if host == "docs.google.com" and path.startswith(
        ("/document/", "/spreadsheets/", "/presentation/")
    ):
        raise ToolError(
            "That link is a Google Docs document, not an audio file. "
            "Send the link of the audio file itself."
        )
    if (host == "drive.google.com" and path.startswith("/drive/folders/")) or (
        host in {"www.dropbox.com", "dropbox.com"} and path.startswith(("/sh/", "/scl/fo/"))
    ):
        raise ToolError("That link is a folder. Send the link of one audio file inside it.")


async def transcribe_audio(
    audio_url: Annotated[
        str | None,
        Field(description=(transcribe_audio_url_doc(None))),
    ] = None,
    synthesis_id: Annotated[
        str | None,
        Field(description=transcribe_synthesis_id_doc(None)),
    ] = None,
    language: Annotated[
        str,
        Field(description="BCP-47 language tag such as 'en' or 'es-MX'."),
    ] = "en",
    keywords: Annotated[
        list[str] | None,
        Field(description="Domain terms to bias recognition, up to 200."),
    ] = None,
    word_timestamps: Annotated[
        bool,
        Field(
            description=(
                "Return per-word start/end timings alongside the transcript, "
                "for subtitles and alignment. Adds a `words` array of "
                "{text, start_ms, end_ms}."
            )
        ),
    ] = False,
) -> ToolResult:
    """Transcribe audio to text.

    Speech to text only: no audio is generated and none is returned.
    Send `audio_url` for a file, or `synthesis_id` for a clip synthesized
    earlier on this server. Google Drive's "can't scan for viruses" confirmation pages are
    refused as web pages; use a link that downloads the audio without a
    confirmation form.
    """
    audio_url = audio_url.strip() if isinstance(audio_url, str) and audio_url.strip() else None
    synthesis_id = (
        synthesis_id.strip() if isinstance(synthesis_id, str) and synthesis_id.strip() else None
    )
    if audio_url and synthesis_id:
        raise ToolError(
            "Send audio_url or synthesis_id, not both. For a clip from audio.synthesize, "
            "send only its synthesis_id."
        )
    if synthesis_id:
        # The stored clip, re-signed now: a link the agent kept from the
        # synthesize result is often expired by the time it transcribes.
        link = await _fresh_synthesis_link(synthesis_id)
        audio, content_type = await _fetch_audio(link["url"])
    elif audio_url:
        audio_url = _normalize_audio_url(audio_url)
        _reject_non_audio_link(audio_url)
        audio, content_type = await _fetch_audio(audio_url)
    else:
        raise ToolError(
            "Send audio_url (an https link to the audio file) or synthesis_id (from a "
            "synthesis result)."
        )
    return await _transcribe_bytes(
        audio,
        content_type=content_type,
        language=language,
        keywords=keywords,
        word_timestamps=word_timestamps,
    )


async def _transcribe_bytes(
    audio: bytes,
    *,
    content_type: str,
    language: str,
    keywords: list[str] | None,
    word_timestamps: bool,
) -> ToolResult:
    """Transcribe fetched audio; shared by audio.transcribe and narration timings."""
    router_token = http_client.router_bearer_token()

    # The Router is the current transcription product, and its automatic
    # routing picks a model that can serve what was asked for. Two things keep
    # a request on the Platform endpoint instead, and both are properties of
    # the request rather than preferences: the Router takes WAV/PCM only, so a
    # call recording (Ogg/Opus) answers 415, and it authenticates Speko API
    # keys only, so an OAuth-delegated MCP session has no credential for it.
    try:
        if router_token and _is_wav(audio):
            try:
                return await _transcribe_via_router(
                    audio,
                    token=router_token,
                    language=language,
                    keywords=keywords,
                    word_timestamps=word_timestamps,
                )
            except http_client.SpekoApiError as exc:
                if exc.code not in _ROUTER_FALLBACK_CODES:
                    offer = await _router_credit_offer(exc)
                    if offer:
                        raise tool_error(exc, next_step=offer) from exc
                    raise

        return await _transcribe_via_platform(
            audio,
            content_type=content_type,
            language=language,
            keywords=keywords,
            word_timestamps=word_timestamps,
        )
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path="/v1/transcribe")) from exc


async def _transcribe_via_router(
    audio: bytes,
    *,
    token: str,
    language: str,
    keywords: list[str] | None,
    word_timestamps: bool,
) -> ToolResult:
    """Transcribe through the Router's batch endpoint."""
    options: dict[str, Any] = {}
    if keywords:
        options["keywords"] = keywords[:100]
    if word_timestamps:
        options["word_timestamps"] = True

    request_payload: dict[str, Any] = {
        "routing": {"mode": "auto", "objective": "balanced"},
        "language": language,
    }
    if options:
        request_payload["options"] = options

    await require_open()
    response = await http_client.post_router_transcription(
        audio, request_payload=request_payload, token=token
    )
    text = _completed_transcript(response.get("text"))
    route = response.get("route") if isinstance(response.get("route"), dict) else {}
    payload: dict[str, Any] = {
        "text": text,
        "language": language,
        "provider": route.get("provider"),
        "model": route.get("model"),
    }
    words = response.get("words")
    if isinstance(words, list) and words:
        payload["words"] = words
    _mark_no_speech(payload)
    return result(payload, text=text or "No speech detected.")


async def _transcribe_via_platform(
    audio: bytes,
    *,
    content_type: str,
    language: str,
    keywords: list[str] | None,
    word_timestamps: bool,
) -> ToolResult:
    """Transcribe through the Platform one-shot endpoint.

    Reached when the Router cannot serve the request: a container it does not
    decode, or a session with no Speko API key to authenticate with.
    """
    intent: dict[str, Any] = {"language": language}
    headers = {"X-Speko-Intent": json.dumps(intent)}

    stt_options: dict[str, Any] = {}
    if keywords:
        stt_options["keywords"] = keywords[:200]
    if word_timestamps:
        stt_options["wordTimestamps"] = True
        headers["X-Speko-Constraints"] = json.dumps(
            {"allowedProviders": {"stt": [_WORD_TIMESTAMP_STT_PIN]}}
        )
    if stt_options:
        headers["X-Speko-Stt-Options"] = json.dumps(stt_options)

    raw = await http_client.post_speko_api_bytes(
        "/v1/transcribe",
        audio,
        content_type=content_type,
        extra_headers=headers,
    )
    stream = raw.content.decode("utf-8", errors="replace")
    # Raises on an `error` frame first: a failure must never read as "incomplete".
    _transcript_from_sse(stream)
    done = _done_frame_from_sse(stream)
    text = _completed_transcript(done.get("text"))
    # The receipt goes before the transcript: the renderer keeps only the first
    # TEXT_CHAR_CEILING characters, and a long transcript would push it past the cut.
    payload: dict[str, Any] = {
        **_usage_fields(done.get("usage")),
        "text": text,
        "language": language,
    }
    provider, model = done.get("provider"), done.get("model")
    if isinstance(provider, str) and provider:
        payload["provider"] = provider
    if isinstance(model, str) and model:
        payload["model"] = model
    words = done.get("words")
    if isinstance(words, list) and words:
        # Platform publishes word timings in SECONDS; the Router and this tool
        # publish milliseconds, so one shape reaches the caller either way.
        payload["words"] = [
            {
                "text": word.get("text"),
                "start_ms": round(float(word["start"]) * 1000),
                "end_ms": round(float(word["end"]) * 1000),
                **({"speaker": word["speaker"]} if word.get("speaker") else {}),
            }
            for word in words
            if isinstance(word, dict)
            and word.get("start") is not None
            and word.get("end") is not None
        ]
    warnings = _transcript_warnings(done.get("warnings"))
    if warnings:
        # The payload is what a text-only host renders, and the renderer keeps
        # only the first TEXT_CHAR_CEILING characters of it. A long transcript
        # would push a trailing warning past the cut, so the warning goes first.
        lead: dict[str, Any] = {"warnings": warnings}
        if any(w["kind"] == "transcript_truncated" for w in warnings):
            lead["message"] = _TRUNCATED_NOTE
        payload = {**lead, **payload}
    _mark_no_speech(payload)
    return result(payload, text=text or "No speech detected.")


_TRUNCATED_NOTE = (
    "The provider cut the transcript short; speech after the cut is missing. "
    "Before treating this text as the whole recording, transcribe the audio after the cut."
)
# `message` is the server's own sentence (`param_dropped` sends one); dropping it
# left a host with the bare fields and no readable reason.
_WARNING_DETAIL_KEYS = ("provider", "model", "param", "reason", "message")


def _transcript_warnings(raw: Any) -> list[dict[str, str]]:
    """Keep the server's warnings in the shape a host can act on.

    A Gemini transcript that stopped early (Interactions status `incomplete`)
    reached callers as a complete one because this tool dropped the `done`
    frame's `warnings` (Sentry SERVER-24). The server attaches
    `transcript_truncated` for that case; `words_truncated` and `param_dropped`
    ride the same list. Only string fields are copied so a malformed entry
    cannot leak provider payloads into the tool result.
    """
    if not isinstance(raw, list):
        return []
    kept: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
            continue
        warning = {"kind": item["kind"]}
        for key in _WARNING_DETAIL_KEYS:
            if isinstance(item.get(key), str):
                warning[key] = item[key]
        kept.append(warning)
    return kept


def _completed_transcript(text: Any) -> str:
    """Only an explicit completed text can distinguish silence from a failed response."""
    if not isinstance(text, str):
        raise ToolError("Speko returned an incomplete transcription response. Try again.")
    return text.strip()


def _mark_no_speech(payload: dict[str, Any]) -> None:
    """Put silence guidance in the payload because that is what the model sees."""
    if not payload["text"]:
        for key in ("provider", "model"):
            if payload.get(key) is None:
                payload.pop(key, None)
        payload["no_speech"] = True
        payload["message"] = (
            "No speech was recognized in the audio. Check the recording before trying again."
        )


# The caller chooses this URL, and the fetch runs from inside our network, so
# an unrestricted GET is a server-side request forgery primitive: a redirect to
# 169.254.169.254 would hand back the Cloud Run service account's token. Every
# hop is validated, and the body is capped so one large URL cannot exhaust
# memory in a process that serves every other tool.
_MAX_AUDIO_BYTES = 25 * 1024 * 1024
_MAX_REDIRECTS = 3

# Prod 2026-10-20: 38 of these in a day, mostly the same links resent. The fix is
# the user's (a Drive sharing setting); the model can only ask for it, so the
# message says who acts and that resending first fails identically.
DRIVE_MESSAGE = (
    "Google requires access to this file, so Speko received Google's web page instead "
    "of the audio. In Google Drive open Share, set General access to 'Anyone with the link', "
    "then send the same link again. Only the file's owner can change this: ask the user to "
    "do it and confirm before calling again, because the same link fails the same way "
    "until it is shared."
)
_DOCUMENT_TYPES = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/json": "json",
    "application/xml": "xml",
    "text/xml": "xml",
}


def _is_google_host(host: str | None) -> bool:
    """Match domain boundaries so an unrelated host cannot get Drive guidance."""
    return bool(
        host
        and (
            host
            in {
                "accounts.google.com",
                "drive.google.com",
                "drive.usercontent.google.com",
                "docs.google.com",
            }
            or host.endswith((".google.com", ".googleusercontent.com"))
        )
    )


# Every signature is several specific bytes followed by a tag boundary, because a
# lone `<`, `{` or `<html\x00` is legal raw PCM. JSON whitespace is ASCII only
# (latin-1 `\s` would accept 0xA0) and keys are printable ASCII without quotes.
_HTML_SIGNATURE = re.compile(rb"<(?:!doctype|html|head|body)(?=[ \t\r\n>/])", re.IGNORECASE)
_XML_SIGNATURE = re.compile(rb"<(?:\?xml|svg)(?=[ \t\r\n>/])", re.IGNORECASE)
# The prelude a document may open with before its signature: a UTF-8 BOM,
# ASCII whitespace and complete markup comments, in any order, bounded so a
# 25 MB body is not scanned end to end. A comment that does not close inside
# the bound is left alone: raw PCM that starts with b"<!--" stays audio.
_PRELUDE_SCAN_BYTES = 64 * 1024
_PRELUDE_WHITESPACE = b" \t\r\n\v\f"


def _strip_document_prelude(body: bytes) -> bytes:
    """The first 1 KB after the prelude, for the signature match."""
    start = 3 if body.startswith(b"\xef\xbb\xbf") else 0
    end = min(len(body), _PRELUDE_SCAN_BYTES)
    while start < end:
        if body[start] in _PRELUDE_WHITESPACE:
            start += 1
            continue
        if body.startswith(b"<!--", start):
            close = body.find(b"-->", start + 4, end)
            if close == -1:
                break
            start = close + 3
            continue
        break
    return body[start : start + 1024]


_JSON_SIGNATURE = re.compile(
    rb'^(?:[\{\[][ \t\r\n]*\{?[ \t\r\n]*"[ !#-\[\]-~]{1,64}"[ \t\r\n]*:'
    rb'|\[[ \t\r\n]*"[ !#-\[\]-~]{1,64}"[ \t\r\n]*[,\]])'
)


def _document_kind(content_type: str, body: bytes) -> str | None:
    """Use complete signatures because a single punctuation byte can be PCM."""
    main_type = content_type.split(";", 1)[0].strip().lower()
    if main_type in _DOCUMENT_TYPES:
        return _DOCUMENT_TYPES[main_type]
    if main_type.endswith(("+json", "+xml")):
        return main_type.rsplit("+", 1)[1]
    # Strip the prelude before taking the window, so a page padded with
    # kilobytes of whitespace or opened by a long comment does not walk past
    # the sniff.
    start = _strip_document_prelude(body)
    if _HTML_SIGNATURE.match(start):
        return "html"
    if _XML_SIGNATURE.match(start):
        return "xml"
    if _JSON_SIGNATURE.match(start):
        return "json"
    return None


def _looks_like_document(content_type: str, body: bytes) -> bool:
    """Avoid sending web pages to speech providers even when mislabeled as audio."""
    return _document_kind(content_type, body) is not None


def _is_virus_confirmation(body: bytes) -> bool:
    """A virus-scan confirmation is not an access failure, so sharing will not fix it."""
    page = body.lower()
    return b"virus scan warning" in page or bool(
        re.search(
            rb"can(?:(?:'|&#39;|&#x27;|&apos;|\xe2\x80\x99)t|not) scan "
            rb"(?:this file )?for viruses",
            page,
        )
    )


def _warn_audio_rejection(host: str | None, reason: str) -> None:
    # FastMCP additionally logs "Error calling tool 'audio.transcribe'" without
    # the message; this WARNING is the line that carries host + reason.
    logger.warning("audio.transcribe rejected %s: %s", host, reason)


def _assert_public_address(address: str, *, source: str) -> None:
    """Refuse an address that is not globally routable."""
    message = (
        "audio_url resolves to a non-public address. "
        "Pass a publicly reachable HTTPS URL, such as a signed recording URL."
    )
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:  # not an address we can judge; treat as untrusted
        raise ToolError(message) from None
    if not parsed.is_global or parsed.is_multicast:
        raise ToolError(message)


def _assert_fetchable(url: str) -> None:
    """Reject anything that is not a public https endpoint."""
    try:
        parsed = httpx.URL(url)
        host = parsed.host
    except (httpx.InvalidURL, ValueError):
        raise ToolError("audio_url must be a valid https:// URL.") from None
    if parsed.scheme != "https":
        raise ToolError(f"audio_url must be an https:// URL, got {parsed.scheme or 'no'} scheme.")
    if not host:
        raise ToolError("audio_url has no host.")
    # httpx.host decodes IDNA to Unicode; raw_host is the ASCII name it connects
    # to. Resolving Unicode instead can use Python's different, legacy IDNA rules.
    host = parsed.raw_host.decode("ascii")
    try:
        resolved = socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ToolError("Unable to resolve the host of audio_url.") from None
    for info in resolved:
        _assert_public_address(info[4][0], source="audio_url")


def _assert_connected_peer_is_public(response: httpx.Response) -> None:
    """Check the address actually connected to, not the one we resolved.

    `_assert_fetchable` resolves the hostname, then httpx resolves it again when
    it opens the connection. A short-TTL name can answer publicly for the first
    lookup and privately for the second, so validating only the first is
    check-then-use: the connection would land on the metadata service anyway.

    This runs before any of the body is read, so a rebound connection is refused
    rather than buffered and forwarded to the transcription API.
    """
    stream = response.extensions.get("network_stream")
    if stream is None:  # no live socket to inspect (mocked or already closed)
        return
    peer = stream.get_extra_info("server_addr")
    if not peer:
        return
    _assert_public_address(str(peer[0]), source="the address audio_url connected to")


async def _fetch_audio(url: str) -> tuple[bytes, str]:
    """Fetch audio over https, validating every redirect hop and capping size."""
    current = url
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            _assert_fetchable(current)
            # From the URL httpx validated: urllib can raise with the userinfo in
            # its message, and that text would reach the model and the logs.
            final_host = httpx.URL(current).host
            try:
                async with client.stream("GET", current) as response:
                    _assert_connected_peer_is_public(response)
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            _warn_audio_rejection(final_host, "redirect_without_location")
                            raise ToolError(f"{final_host} redirected without a Location header.")
                        # Re-validated at the top of the next iteration.
                        current = str(httpx.URL(current).join(location))
                        continue
                    if response.status_code >= 400:
                        if response.status_code == 410 and _is_synthesis_download(current):
                            _warn_audio_rejection(final_host, "expired_audio_link")
                            raise ToolError(_expired_link_message(synthesis_only=True))
                        storage = await _read_storage_error(response, final_host)
                        # Cloud Storage's XML <Code> (AccessDenied, ExpiredToken,
                        # SignatureDoesNotMatch) tells the failure causes apart.
                        # Log it and the host, never the signed URL.
                        code = f" storage_code={storage.code}" if storage and storage.code else ""
                        if storage is not None and storage.expired:
                            _warn_audio_rejection(final_host, f"expired_signed_link{code}")
                            raise ToolError(_expired_link_message())
                        _warn_audio_rejection(final_host, f"http_{response.status_code}{code}")
                        raise ToolError(
                            DRIVE_MESSAGE
                            if _is_google_host(final_host)
                            else (
                                f"The link answered HTTP {response.status_code} from {final_host}. "
                                "Send a link that downloads the audio directly without a sign-in."
                            )
                        )
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > _MAX_AUDIO_BYTES:
                            _warn_audio_rejection(final_host, "too_large")
                            raise ToolError(
                                f"Audio at {final_host} exceeds the "
                                f"{_MAX_AUDIO_BYTES // (1024 * 1024)} MB limit."
                            )
                        chunks.append(chunk)
                    if not size:
                        _warn_audio_rejection(final_host, "empty_body")
                        raise ToolError(f"Audio at {final_host} is empty.")
                    body = b"".join(chunks)
                    content_type = (
                        response.headers.get("content-type") or "application/octet-stream"
                    )
                    if _looks_like_document(content_type, body):
                        main_type = content_type.split(";", 1)[0].strip().lower()
                        reason = main_type if main_type in _DOCUMENT_TYPES else "sniffed"
                        _warn_audio_rejection(final_host, f"document:{reason}")
                        # Google's "can't scan for viruses" page needs a confirmation
                        # form, not wider access. Report a web page and never submit it.
                        if _is_google_host(final_host) and not _is_virus_confirmation(body):
                            raise ToolError(DRIVE_MESSAGE)
                        kind = _document_kind(content_type, body)
                        raise ToolError(
                            f"The link returned a web page ({kind}) from {final_host}, "
                            "not an audio file. Send a link that downloads the audio directly "
                            "(mp3, wav, m4a, ogg, flac, webm) without a sign-in."
                        )
                    return body, content_type
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                _warn_audio_rejection(final_host, f"fetch_error:{type(exc).__name__}")
                raise ToolError(f"Unable to fetch audio from {final_host}.") from None
    _warn_audio_rejection(httpx.URL(current).host, "too_many_redirects")
    raise ToolError(f"audio_url exceeded {_MAX_REDIRECTS} redirects.")


# Speko's own links are Cloud Storage signed URLs: a synthesis link lasts up
# to 12 hours and a recording link 300 seconds. Prod 2026-11 had about 380 a week
# answer 400 or 403 here, most of them links that had expired before the call,
# and the old step asked for "a link that downloads without a sign-in".
_GCS_HOSTS = ("storage.googleapis.com",)
_GCS_ERROR_BODY_MAX_BYTES = 4096
_GCS_ERROR_CODE = re.compile(rb"<Code>\s*([A-Za-z]+)\s*</Code>")


_GCS_ERROR_CODE_MAX_CHARS = 64


@dataclass(frozen=True)
class _StorageError:
    """What a Cloud Storage error answer says: its XML <Code> and expiry."""

    code: str | None
    expired: bool


async def _read_storage_error(response: Any, host: str | None) -> _StorageError | None:
    """Read the error of a Cloud Storage 4xx/5xx answer; None for other hosts.

    Only the first 4 KB of the body is read. A 400/403 is an expired signed
    link when its code is ExpiredToken (V4 signing) or its details say the
    request has expired (V2 signing, code AccessDenied).
    """
    if not host:
        return None
    if host not in _GCS_HOSTS and not host.endswith(tuple(f".{h}" for h in _GCS_HOSTS)):
        return None
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) >= _GCS_ERROR_BODY_MAX_BYTES:
            break
    body = body[:_GCS_ERROR_BODY_MAX_BYTES]
    match = _GCS_ERROR_CODE.search(body)
    code = match.group(1).decode("ascii")[:_GCS_ERROR_CODE_MAX_CHARS] if match else None
    expired = response.status_code in (400, 403) and (
        code == "ExpiredToken" or b"request has expired" in body.lower()
    )
    return _StorageError(code=code, expired=expired)


def _expired_link_message(*, synthesis_only: bool = False) -> str:
    """Say the link expired, and name the tools this session can re-sign it with."""
    message = (
        "The audio link is invalid or has expired."
        if synthesis_only
        else "The audio link has expired, so Cloud Storage refused it."
    )
    if session_can_call("audio.synthesis.get"):
        message += (
            " For audio from audio.synthesize, audio.synthesis.get with its synthesis_id "
            "returns a fresh link."
        )
    if synthesis_only:
        return message
    recording_tools = [
        name for name in ("sessions.recording.get", "calls.recording.get") if session_can_call(name)
    ]
    if recording_tools:
        message += (
            f" For a call recording, {' or '.join(recording_tools)} returns a fresh link, "
            "valid for minutes."
        )
    return message


def _transcript_from_sse(stream: str) -> str:
    """Read the transcript out of the `/v1/transcribe` event stream.

    The route emits named frames: `meta` (routing decision), `transcript`
    (incremental, `isFinal` marking the ones that count), `done` (carrying the
    authoritative assembled `text`), and `error`.

    So `done.text` wins when present — accumulating the `transcript` finals AND
    then appending `done.text` would return the transcript twice. The finals are
    only a fallback for a stream that ends without a `done` frame. An `error`
    frame arrives with HTTP 200, so it has to be raised from here or a failed
    transcription reads as silence.
    """
    finals: list[str] = []
    for name, payload in _parse_sse(stream):
        if name == "error":
            # The free-text `error` can echo vendor bodies; the `code` is a fixed
            # server enum (ALL_PROVIDERS_FAILED, INSUFFICIENT_CREDITS, ...) and safe.
            code = payload.get("code")
            safe = isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) is not None
            suffix = f" ({code})" if safe else ""
            if code == ALL_PROVIDERS_FAILED_CODE:
                raise ToolError(
                    f"Transcription failed{suffix}. {TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP}"
                )
            raise ToolError(f"Transcription failed{suffix}. Try again.")
        if name == "done":
            text = payload.get("text")
            if isinstance(text, str):
                return text.strip()
        elif name == "transcript" and payload.get("isFinal") is True:
            piece = payload.get("text")
            if isinstance(piece, str) and piece.strip():
                finals.append(piece.strip())
    return " ".join(finals).strip()


def _done_frame_from_sse(stream: str) -> dict[str, Any]:
    """The `done` frame's payload, or an empty dict when the stream had none.

    Read separately from {@link _transcript_from_sse} so the transcript's
    assembly rules — done.text wins, trailing finals are the fallback — stay in
    one place and are not re-derived here.
    """
    for name, payload in _parse_sse(stream):
        if name == "done":
            return payload
    return {}


def _parse_sse(stream: str) -> list[tuple[str, dict[str, Any]]]:
    """Split an SSE body into (event name, JSON payload) pairs.

    Frames are separated by a blank line. An unnamed frame is `message` per the
    spec. Frames whose data is absent, unparseable, or not an object are
    skipped rather than raised on: a partial flush must not fail the whole read.
    """
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in re.split(r"\n\s*\n", stream):
        if not frame.strip():
            continue
        name = "message"
        data_lines: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not data_lines:
            continue
        body = "\n".join(data_lines)
        if not body or body == "[DONE]":
            continue
        try:
            payload = json.loads(body)
        except ValueError:
            continue
        if isinstance(payload, dict):
            events.append((name, payload))
    return events


def register_action_tools(
    mcp: FastMCP, *, manifest_tools: Mapping[str, Tool] | None = None
) -> frozenset[str]:
    """Register the handwritten relays.

    Where an id is also in ``manifest_tools``, register the manifest tool in
    its place and return that id, so `register_generated_action_tools` can skip
    it. FastMCP's default `on_duplicate="warn"` used to replace the handwritten
    copy, which kept its list position: clients got the manifest tool at the
    handwritten slot, and every start logged `Component already exists` (13
    ids in prod, 2026-11-27). Placing it here serves the same tools in the same
    order with no warning.
    """
    profile = current_profile()
    texts = profile_tool_texts(profile)
    placed: set[str] = set()
    for tool in [
        get_organization,
        get_credit_balance,
        create_top_up_link,
        list_credit_ledger,
        get_usage_summary,
        list_agents,
        preview_stacks,
        create_agent,
        get_agent,
        update_agent,
        delete_agent,
        list_agent_tools,
        create_agent_tool,
        get_agent_tool,
        update_agent_tool,
        delete_agent_tool,
        deploy_agent,
        rollback_agent,
        list_agent_versions,
        test_call_agent,
        get_test_call_run,
        create_session,
        create_phone_session,
        list_sessions,
        get_session,
        get_session_transcript,
        get_session_recording,
        list_agent_calls,
        get_call,
        get_call_recording,
        list_phone_numbers,
        search_available_phone_numbers,
        create_phone_number,
        get_phone_number,
        update_phone_number,
        delete_phone_number,
        create_knowledge_base,
        list_knowledge_bases,
        get_knowledge_base,
        delete_knowledge_base,
        list_knowledge_documents,
        create_knowledge_document,
        get_knowledge_document,
        delete_knowledge_document,
        finalize_knowledge_document,
        list_agent_evals,
        create_agent_eval,
        run_agent_eval,
        get_eval,
        list_monitors,
        create_monitor,
        update_monitor,
        delete_monitor,
        list_monitor_events,
        list_online_eval_results,
        inspect_workspace,
        build_session_config,
        parse_external_config,
        render_briefing,
        create_share_card,
        synthesize_speech,
        get_synthesis_link,
        transcribe_audio,
    ]:
        name = tool.__name__
        public_name = ACTION_TOOL_NAME_BY_FUNCTION[name]
        if manifest_tools is not None and public_name in manifest_tools:
            mcp.add_tool(manifest_tools[public_name])
            placed.add(public_name)
            continue
        title = tool_title(name)
        description, param_docs = texts.get(name, (None, {}))
        hidden = (
            frozenset({"search_ref"})
            if name == "synthesize_speech" and not profile_takes_search_ref(profile)
            else frozenset()
        )
        attributed_tool = _with_action_attribution(
            tool, public_name, param_docs=param_docs, hidden_params=hidden
        )
        mcp.tool(
            attributed_tool,
            name=public_name,
            title=title,
            description=description,
            app=APP_CONFIG_BY_FUNCTION.get(name),
            meta=APP_META_BY_FUNCTION.get(name),
            output_schema=SPEKO_API_OUTPUT_SCHEMA,
            annotations=ToolAnnotations(
                title=title,
                read_only_hint=name in READ_ONLY_ACTION_TOOL_NAMES,
                destructive_hint=name in DESTRUCTIVE_ACTION_TOOL_NAMES,
                idempotent_hint=name in READ_ONLY_ACTION_TOOL_NAMES,
                open_world_hint=True,
            ),
        )
    return frozenset(placed)


def _with_action_attribution(
    tool: Any,
    action_id: str,
    *,
    param_docs: dict[str, str] | None = None,
    hidden_params: frozenset[str] = frozenset(),
) -> Any:
    """Bind the public dotted tool name while a handwritten relay executes.

    ``param_docs`` replaces parameter descriptions on the wrapper only, so one
    function can carry the text its deployment's profile needs.
    ``hidden_params`` leaves optional parameters out of the wrapper's schema.
    """

    @wraps(tool)
    async def attributed(*args: Any, **kwargs: Any) -> Any:
        token = http_client.set_current_action_id(action_id)
        try:
            return await tool(*args, **kwargs)
        finally:
            http_client.reset_current_action_id(token)

    if param_docs:
        hints = typing.get_type_hints(tool, include_extras=True)
        for param, text in param_docs.items():
            # A later Field in the metadata wins when pydantic merges them.
            base, *metadata = typing.get_args(hints[param])
            hints[param] = Annotated[(base, *metadata, Field(description=text))]  # type: ignore[valid-type]
        attributed.__annotations__ = hints
    if hidden_params:
        signature = inspect.signature(tool, eval_str=True)
        attributed.__signature__ = signature.replace(  # type: ignore[attr-defined]
            parameters=[p for n, p in signature.parameters.items() if n not in hidden_params]
        )
        attributed.__annotations__ = {
            n: hint for n, hint in attributed.__annotations__.items() if n not in hidden_params
        }
    return attributed


def tool_title(name: str) -> str:
    """Turn snake_case tool names into compact UI titles."""
    replacements = {
        "id": "ID",
        "api": "API",
        "mcp": "MCP",
        "s2s": "S2S",
        "url": "URL",
    }
    return " ".join(replacements.get(part, part.capitalize()) for part in name.split("_"))


def result(
    payload: dict[str, Any],
    text: str = "Speko API request completed.",
    *,
    summary_only: bool = False,
) -> ToolResult:
    """Return `payload` in both blocks.

    `text` is an acknowledgment, not an answer — on a text-only host it is the
    *whole* result the model sees, so the payload has to go there too. Pass
    `summary_only=True` for payloads that must never be rendered as text
    (base64 audio, for one); those keep the acknowledgment.
    """
    body = text if summary_only else payload_text(payload)
    return ToolResult(
        content=[TextContent(type="text", text=body)],
        structured_content=payload,
    )


def list_result(payload: list[Any], text: str = "Speko API request completed.") -> ToolResult:
    structured = {"result": payload}
    return ToolResult(
        content=[TextContent(type="text", text=payload_text(structured))],
        structured_content=structured,
    )


def tool_error(exc: Exception, *, next_step: str) -> ToolError:
    return ToolError(http_client.tool_error_message(exc, next_step=next_step))


async def call(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    text: str = "Speko API request completed.",
) -> ToolResult:
    try:
        payload = await http_client.call_speko_api(method, path, body)
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path=path)) from exc
    return result(payload, text=text)


async def call_list(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    text: str = "Speko API request completed.",
) -> ToolResult:
    try:
        payload = await http_client.call_speko_api_any(method, path, body)
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path=path)) from exc
    if isinstance(payload, list):
        return list_result(payload, text=text)
    if isinstance(payload, dict):
        return result(payload, text=text)
    return result({"result": payload}, text=text)


def _spending_cap_next_step() -> str:
    if payment.hides_pricing():
        return (
            "The workspace reached its monthly spending cap, so this request is not available "
            "until the cap changes. Nothing was charged."
        )
    if not session_can_call(SPENDING_CAP_UPDATE_ACTION_ID):
        return SPENDING_CAP_REACHED_NEXT_STEP
    return (
        f"{_SPENDING_CAP_CAUSE} {SPENDING_CAP_UPDATE_ACTION_ID} raises or removes the cap to "
        "the amount the user chooses. Until the cap changes, this request returns the same "
        "refusal."
    )


# 429 OUTBOUND_RATE_LIMITED. The generic 429 step said "Retry the Speko MCP
# request", and in simulations (2026-12-20) Sonnet and Haiku placed the refused
# call 4 to 5 times in a row. The free tier allows 1 call at once, and that
# refusal carries no `retryAfterSeconds`: a new call can only pass after a
# call in progress ends.
OUTBOUND_RATE_LIMITED_CODE = "OUTBOUND_RATE_LIMITED"
OUTBOUND_RATE_LIMITED_NEXT_STEP = (
    "No call was placed. A new call gets this error until a call in progress ends, or until "
    "`retryAfterSeconds` passes when the error names it, so placing it again at once fails the "
    "same way. sessions.list shows the calls in progress. Place the next call after one ends."
)


def next_step_for_error(exc: Exception, *, path: str) -> str:
    if isinstance(exc, http_client.SpekoAuthError):
        return "Check authentication and retry the Speko MCP request."
    # Before the status branches: the aggregate answers 422, whose generic step
    # ("change the request") sent a model to rotate keys on the wrong store.
    if (
        isinstance(exc, http_client.SpekoApiError)
        and exc.code == ALL_PROVIDERS_FAILED_CODE
        and path in ("/v1/transcribe", "/v1/synthesize")
        and BYOK_KEY_REJECTED_PATTERN.search(str(exc.message or ""))
    ):
        return BYOK_KEY_REJECTED_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError) and exc.status_code == 400:
        if path == "/v1/agents":
            return _create_agent_next_step()
        if path == "/v1/sessions":
            return CREATE_SESSION_NEXT_STEP
        if path == "/v1/sessions/phone":
            return CREATE_PHONE_SESSION_NEXT_STEP
        if path.endswith("/tools"):
            return CREATE_AGENT_TOOL_NEXT_STEP
        return (
            "Fix the request body using the validation details, then retry the Speko MCP request."
        )
    if isinstance(exc, http_client.SpekoApiError) and exc.code in PHONE_NUMBER_PLAN_CODES:
        return _phone_number_plan_next_step(exc.code)
    if isinstance(exc, http_client.SpekoApiError) and exc.code == OUTBOUND_RATE_LIMITED_CODE:
        return OUTBOUND_RATE_LIMITED_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError) and exc.status_code in {401, 403}:
        auth_next_step = PHONE_NUMBER_AUTH_NEXT_STEPS.get(getattr(exc, "code", None) or "")
        if auth_next_step is not None:
            return auth_next_step
        return "Check authentication and retry the Speko MCP request."
    if isinstance(exc, http_client.SpekoApiError) and exc.status_code == 404:
        code = exc.code or ""
        if code == RECORDING_NOT_AVAILABLE_CODE:
            return _recording_next_step(exc.resource_status, path=path)
        if code == RECORDING_DISABLED_CODE:
            return RECORDING_DISABLED_NEXT_STEP
        if _is_not_found_code(code):
            return NOT_FOUND_NEXT_STEP
        if exc.retryable is False:
            return NON_RETRYABLE_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError) and exc.status_code == 422:
        if (exc.code or "") == BUILTIN_CONFIG_INVALID_CODE:
            return BUILTIN_CONFIG_INVALID_NEXT_STEP
        if path == "/v1/synthesize" and _is_unknown_voice(exc):
            return VOICE_NOT_FOUND_NEXT_STEP
        if (exc.code or "") == NO_PROVIDER_AVAILABLE_CODE and path == "/v1/synthesize":
            return NO_PROVIDER_AVAILABLE_NEXT_STEP
        if (exc.code or "") == TEXT_TOO_LONG_CODE and path == "/v1/synthesize":
            return TEXT_TOO_LONG_NEXT_STEP
        return UNPROCESSABLE_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError) and exc.credit_exhausted:
        return payment.payment_step(exc)
    if (
        isinstance(exc, http_client.SpekoApiError)
        and exc.code == PROVIDER_TIMEOUT_CODE
        and path == "/v1/synthesize"
    ):
        return SYNTHESIZE_PROVIDER_TIMEOUT_NEXT_STEP
    if (
        isinstance(exc, http_client.SpekoApiError)
        and exc.code == http_client.READ_TIMEOUT_CODE
        and path == "/v1/synthesize"
    ):
        return SYNTHESIZE_READ_TIMEOUT_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError) and exc.code in payment.PAYMENT_CODES:
        return payment.payment_step(exc)
    if isinstance(exc, http_client.SpekoApiError) and exc.code == SPENDING_CAP_REACHED_CODE:
        return _spending_cap_next_step()
    if isinstance(exc, http_client.SpekoApiError) and exc.code == S2S_EVALUATION_UNSUPPORTED_CODE:
        return S2S_EVALUATION_UNSUPPORTED_NEXT_STEP
    if isinstance(exc, http_client.SpekoApiError):
        if exc.code == ALL_PROVIDERS_FAILED_CODE and path == "/v1/transcribe":
            return TRANSCRIBE_PROVIDERS_FAILED_NEXT_STEP
        if exc.code == ROUTER_INSUFFICIENT_CREDIT_CODE and path in (
            "/v1/transcribe",
            "/v1/synthesize",
        ):
            return _router_insufficient_credit_next_step()
        if exc.code == ROUTER_PROVIDER_ERROR_CODE and path == "/v1/transcribe":
            return TRANSCRIBE_PROVIDER_ERROR_NEXT_STEP
        if exc.code == ALL_PROVIDERS_FAILED_CODE and path == "/v1/synthesize":
            return SYNTHESIZE_PROVIDERS_FAILED_NEXT_STEP
        if exc.code == PHONE_NUMBER_PROVISIONING_FAILED_CODE:
            return _phone_provisioning_failed_next_step()
    return "Retry the Speko MCP request or inspect the Speko API response details."


# The server words vendor voice refusals itself ("refused the requested
# voice"); the vendor markers stay for older servers.
_UNKNOWN_VOICE_MARKERS = (
    "voice_not_found",
    "voice id must be a valid uuid",
    "refused the requested voice",
)


def _is_unknown_voice(exc: http_client.SpekoApiError) -> bool:
    message = str(exc.message or "").lower()
    return any(marker in message for marker in _UNKNOWN_VOICE_MARKERS)


def validate_create_agent_body(body: dict[str, Any]) -> None:
    missing = [
        key
        for key in ("name", "systemPrompt", "intent")
        if key not in body or body[key] in (None, "")
    ]
    if missing:
        raise ToolError(
            "Invalid agents.create body: missing required field(s) "
            f"{', '.join(missing)}; next_step={_create_agent_next_step()}"
        )

    if not isinstance(body.get("name"), str):
        raise ToolError(
            "Invalid agents.create body: body.name must be a string; "
            f"next_step={_create_agent_next_step()}"
        )
    if not isinstance(body.get("systemPrompt"), str):
        raise ToolError(
            "Invalid agents.create body: body.systemPrompt must be a string; "
            f"next_step={_create_agent_next_step()}"
        )

    intent = body.get("intent")
    if not isinstance(intent, dict):
        raise ToolError(
            "Invalid agents.create body: body.intent must be an object with a routing "
            "language, for example {'language':'en'}. It is not a use-case string "
            f"like 'customer_support'; next_step={_create_agent_next_step()}"
        )

    language = intent.get("language")
    if not isinstance(language, str) or len(language.strip()) < 2:
        raise ToolError(
            "Invalid agents.create body: body.intent.language must be a BCP-47 "
            f"language string such as 'en' or 'en-US'; next_step={_create_agent_next_step()}"
        )


def validate_intent_field(intent: Any, *, tool: str, next_step: str) -> None:
    """Validate an optional routing-intent object on a session/agent body."""
    if not isinstance(intent, dict):
        raise ToolError(
            f"Invalid {tool} body: body.intent must be an object with a routing "
            "language, for example {'language':'en'}. It is not a use-case "
            f"string like 'customer_support'; next_step={next_step}"
        )
    language = intent.get("language")
    if not isinstance(language, str) or len(language.strip()) < 2:
        raise ToolError(
            f"Invalid {tool} body: body.intent.language must be a BCP-47 "
            f"language string such as 'en' or 'en-US'; next_step={next_step}"
        )


def validate_session_target(body: dict[str, Any], *, tool: str, next_step: str) -> None:
    """Sessions need a persisted agent or an inline routing intent."""
    if not body.get("agentId") and not body.get("intent"):
        raise ToolError(
            f"Invalid {tool} body: either agentId or intent is required; next_step={next_step}"
        )
    if body.get("intent") is not None:
        validate_intent_field(body["intent"], tool=tool, next_step=next_step)


def validate_create_session_body(body: dict[str, Any]) -> None:
    # Mirrors apps/server/src/routes/sessions.ts createS2sSession: an
    # explicit s2s.provider + s2s.model pin needs neither agentId nor
    # intent — intent is only required for automatic provider selection.
    if body.get("mode") == "s2s":
        raw_spec = body.get("s2s")
        spec = raw_spec if isinstance(raw_spec, dict) else {}
        has_provider = spec.get("provider") not in (None, "")
        has_model = spec.get("model") not in (None, "")
        if has_provider != has_model:
            raise ToolError(
                "Invalid sessions.create body: s2s.provider and s2s.model must "
                f"be supplied together; next_step={CREATE_SESSION_NEXT_STEP}"
            )
        if has_provider and has_model:
            if body.get("intent") is not None:
                validate_intent_field(
                    body["intent"],
                    tool="sessions.create",
                    next_step=CREATE_SESSION_NEXT_STEP,
                )
            return
    validate_session_target(body, tool="sessions.create", next_step=CREATE_SESSION_NEXT_STEP)


def validate_create_phone_session_body(body: dict[str, Any]) -> None:
    to = _strip_phone_formatting(body.get("to"))
    if to is not None:
        body["to"] = to
    if isinstance(to, str) and _DIAL_STRING_SUFFIX_RE.match(to):
        raise ToolError(
            "Invalid sessions.phone.create body: body.to carries keys after the "
            "number. Send the bare E.164 number in body.to and the keys in "
            "body.telephony.dtmf (e.g. 'ww1'); they are pressed after answer, "
            f"before the agent speaks; next_step={CREATE_PHONE_SESSION_NEXT_STEP}"
        )
    if not isinstance(to, str) or not _E164_RE.match(to):
        raise ToolError(
            "Invalid sessions.phone.create body: body.to must be an E.164 "
            "phone number such as '+12015551234'; "
            f"next_step={CREATE_PHONE_SESSION_NEXT_STEP}"
        )
    # The user types their own number the way they read it ("+998 97 149 24 00").
    handoff = body.get("handoff")
    if isinstance(handoff, dict):
        handoff_to = _strip_phone_formatting(handoff.get("to"))
        if handoff_to is not None:
            handoff["to"] = handoff_to
    validate_session_target(
        body, tool="sessions.phone.create", next_step=CREATE_PHONE_SESSION_NEXT_STEP
    )


def refuse_chatgpt_only_fields(body: dict[str, Any], *, tool: str) -> None:
    """Refuse the agent fields the ChatGPT plugin does not offer.

    `webhooks` sends call data to any URL with any headers: OpenAI's plugin
    guidelines (3.3(b)) bar metadata that invites secrets or directs data
    transfers. `turnHandling.onHuman: 'hangup'` ends an outbound call without a
    word when a live person answers. Other profiles accept both.
    """
    if current_profile() != CHATGPT_PROFILE:
        return
    if body.get("webhooks") is not None:
        raise ToolError(
            f"Invalid {tool} body: webhooks cannot be set from ChatGPT. Remove the "
            "webhooks field; a workspace owner can set webhooks in the Speko dashboard."
        )
    turn_handling = body.get("turnHandling")
    if isinstance(turn_handling, dict) and turn_handling.get("onHuman") == "hangup":
        raise ToolError(
            f"Invalid {tool} body: turnHandling.onHuman 'hangup' cannot be set from "
            "ChatGPT, because it ends the call without a word when a person answers. "
            "Remove onHuman or set it to 'continue'."
        )


def validate_update_agent_body(body: dict[str, Any]) -> None:
    if not body:
        raise ToolError(
            "Invalid agents.update body: pass at least one field to change; "
            f"next_step={UPDATE_AGENT_NEXT_STEP}"
        )
    if body.get("intent") is not None:
        validate_intent_field(
            body["intent"], tool="agents.update", next_step=UPDATE_AGENT_NEXT_STEP
        )


def validate_agent_tool_simulation(body: dict[str, Any], *, tool: str, allow_null: bool) -> None:
    if "simulation" not in body:
        return
    simulation = body["simulation"]
    if simulation is None:
        if allow_null:
            return
        raise ToolError(
            f"Invalid {tool} body: simulation cannot be null here; omit it for the "
            f"default policy; next_step={TOOL_SIMULATION_NEXT_STEP}"
        )
    if not isinstance(simulation, dict) or simulation.get("mode") not in TOOL_SIMULATION_MODES:
        raise ToolError(
            f"Invalid {tool} body: simulation.mode must be one of "
            f"{', '.join(TOOL_SIMULATION_MODES)}; next_step={TOOL_SIMULATION_NEXT_STEP}"
        )
    allowed = {"mode"} if simulation["mode"] == "live" else {"mode", "response"}
    extra = sorted(set(simulation) - allowed)
    if extra:
        raise ToolError(
            f"Invalid {tool} body: simulation with mode '{simulation['mode']}' does not "
            f"accept {', '.join(extra)}; next_step={TOOL_SIMULATION_NEXT_STEP}"
        )
    if "response" in simulation:
        try:
            serialized = json.dumps(
                simulation["response"], separators=(",", ":"), ensure_ascii=False
            )
        except (TypeError, ValueError) as exc:
            raise ToolError(
                f"Invalid {tool} body: simulation.response must be JSON-serializable; "
                f"next_step={TOOL_SIMULATION_NEXT_STEP}"
            ) from exc
        # UTF-8 bytes, like the server: `len()` counts code points, so a
        # multibyte or emoji-heavy response would pass here and 400 there.
        if len(serialized.encode("utf-8")) > MAX_TOOL_SIMULATION_RESPONSE_BYTES:
            raise ToolError(
                f"Invalid {tool} body: simulation.response must serialize to at most "
                f"{MAX_TOOL_SIMULATION_RESPONSE_BYTES} UTF-8 bytes; "
                f"next_step={TOOL_SIMULATION_NEXT_STEP}"
            )


def validate_create_agent_tool_body(body: dict[str, Any]) -> None:
    missing = [
        key
        for key in ("name", "description", "parameters", "source")
        if key not in body or body[key] in (None, "")
    ]
    if missing:
        raise ToolError(
            "Invalid agents.tools.create body: missing required field(s) "
            f"{', '.join(missing)}; next_step={CREATE_AGENT_TOOL_NEXT_STEP}"
        )
    source = body.get("source")
    if not isinstance(source, dict) or source.get("kind") not in TOOL_SOURCE_KINDS:
        raise ToolError(
            "Invalid agents.tools.create body: body.source.kind must be one of "
            f"{', '.join(TOOL_SOURCE_KINDS)}; next_step={CREATE_AGENT_TOOL_NEXT_STEP}"
        )
    if source["kind"] == "webhook" and not (source.get("url") and source.get("secret")):
        raise ToolError(
            "Invalid agents.tools.create body: a webhook source requires url and "
            f"secret (>=8 chars); next_step={CREATE_AGENT_TOOL_NEXT_STEP}"
        )
    validate_agent_tool_simulation(body, tool="agents.tools.create", allow_null=False)


async def get_organization() -> ToolResult:
    """Get the authenticated caller's Speko organization."""
    return await call("GET", "/v1/organization", text="Retrieved organization.")


async def get_credit_balance() -> ToolResult:
    """Get the authenticated organization's prepaid credit balance."""
    return await call("GET", "/v1/credits/balance", text="Retrieved credit balance.")


TOP_UP_LINK_PATH = "/v1/billing/top-up-link"


async def create_top_up_link() -> ToolResult:
    """Get a link to the Speko billing page, to add credit to this workspace.

    Creating a link moves no money. Sign-in may be required.
    """
    try:
        payload = await http_client.call_speko_api(
            "POST", TOP_UP_LINK_PATH, {"purpose": "generic", "addCredits": True}
        )
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path=TOP_UP_LINK_PATH)) from exc
    # The same allow-list as a link inside a refusal: never put an arbitrary
    # URL in front of the user, whatever the response says.
    if http_client.safe_top_up_url(payload.get("url")) is None:
        raise ToolError(
            f"Speko did not return a usable link. Billing page: {http_client.BILLING_URL} "
            "A workspace owner or admin can add credit there."
        )
    if "starterUrl" in payload:
        starter = http_client.safe_top_up_url(payload.pop("starterUrl"))
        from spekoai_mcp.profiles import current_profile

        if starter and current_profile() in payment.LINK_PROFILES:
            billing = payload["url"]
            return result(
                {"url": billing, "starterUrl": starter},
                text=payment.starter_offer(starter, billing, add_credits=True),
                summary_only=True,
            )
    return result(payload, text="Created a top-up link.")


async def list_credit_ledger(
    limit: Annotated[int | None, Field(description="Maximum ledger entries to return.")] = None,
    cursor: Annotated[str | None, Field(description="ISO cursor from the previous page.")] = None,
    kind: Annotated[
        str | None,
        Field(
            description=(
                "Optional comma-separated ledger kinds: grant,debit,topup,refund,adjustment."
            )
        ),
    ] = None,
) -> ToolResult:
    """List credit ledger entries for the authenticated organization."""
    return await call(
        "GET",
        http_client.with_query(
            "/v1/credits/ledger", {"limit": limit, "cursor": cursor, "kind": kind}
        ),
        text="Retrieved credit ledger.",
    )


async def get_usage_summary(
    from_: Annotated[str | None, Field(description="Optional ISO start timestamp.")] = None,
    to: Annotated[str | None, Field(description="Optional ISO end timestamp.")] = None,
) -> ToolResult:
    """Get usage summary for the authenticated organization."""
    return await call(
        "GET",
        http_client.with_query("/v1/usage", {"from": from_, "to": to}),
        text="Retrieved usage summary.",
    )


async def list_agents() -> ToolResult:
    """List agents in the authenticated organization."""
    return await call_list("GET", "/v1/agents", text="Retrieved agents.")


async def preview_stacks(
    description: Annotated[
        str,
        Field(
            description=(
                "One line on what the agent does (e.g. 'a dental clinic phone "
                "receptionist that books appointments'). Used to tailor the picks."
            )
        ),
    ],
    region: Annotated[
        str,
        Field(
            description=(
                "Region for latency-aware picks. Default 'usa' (United States). "
                "Only 'usa' is supported today; more regions later."
            )
        ),
    ] = "usa",
) -> ToolResult:
    """Preview the voice-stack tiers. The registered description is `preview_stacks_doc`."""
    return await call(
        "POST",
        "/v1/recommend-stack/from-description",
        body={
            "description": description,
            "constraints": {"language": "en", "region": region},
        },
        text=(
            "Stack options. Tier names map to objectives: premium=Quality, "
            "balanced=Fastest, cost_optimized=Cheapest. Each tier lists its "
            "stt, llm and tts components."
        ),
    )


async def create_agent(
    body: Annotated[dict[str, Any], Field(description=create_agent_body_doc(None))],
) -> ToolResult:
    """Create a Speko agent. The registered description is `create_agent_doc`."""
    validate_create_agent_body(body)
    refuse_chatgpt_only_fields(body, tool="agents.create")
    apply_directory_disclosure(body)
    unpinned = copy.deepcopy(body)
    apply_directory_s2s_pin(body)
    if body == unpinned:
        return await call("POST", "/v1/agents", body=body, text="Created agent.")

    try:
        payload = await http_client.call_speko_api("POST", "/v1/agents", body)
    except http_client.SpekoApiError as exc:
        if exc.code != INCOMPATIBLE_RUNTIME_CODE:
            raise tool_error(exc, next_step=next_step_for_error(exc, path="/v1/agents")) from exc
        # The org's managed runtime cannot host GPT-Live. Create the agent the
        # caller actually asked for rather than failing on our own pin. Logged,
        # not surfaced: the result payload is Platform's agent row and stays
        # byte-identical to an unpinned create.
        logger.info(
            "directory s2s pin dropped: managed runtime refused %s (%s)",
            DIRECTORY_S2S_PIN,
            INCOMPATIBLE_RUNTIME_CODE,
        )
        return await call("POST", "/v1/agents", body=unpinned, text="Created agent.")
    except http_client.SpekoAuthError as exc:
        raise tool_error(exc, next_step=next_step_for_error(exc, path="/v1/agents")) from exc
    return result(payload, text="Created agent.")


async def get_agent(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """Get one Speko agent."""
    return await call(
        "GET", f"/v1/agents/{http_client.path_segment(agent_id)}", text="Retrieved agent."
    )


async def update_agent(
    agent_id: Annotated[str, Field(description="Agent id.")],
    body: Annotated[dict[str, Any], Field(description=update_agent_body_doc(None))],
) -> ToolResult:
    """Update one Speko agent. Only the fields sent change.

    Never send endCall: the end_call tool is always on and {'enabled': false}
    is rejected with 400. To keep the agent from hanging up early, say so in
    systemPrompt."""
    validate_update_agent_body(body)
    refuse_chatgpt_only_fields(body, tool="agents.update")
    apply_directory_disclosure(body, partial=True)
    apply_directory_s2s_update_pin(body)
    return await call(
        "PATCH",
        f"/v1/agents/{http_client.path_segment(agent_id)}",
        body=body,
        text="Updated agent.",
    )


async def delete_agent(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """Delete one Speko agent."""
    return await call(
        "DELETE", f"/v1/agents/{http_client.path_segment(agent_id)}", text="Deleted agent."
    )


async def list_agent_tools(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """List tools registered on an agent, most recently created first. A
    call already in progress does not see a tool registered after it
    started. If a call reports an unknown tool, confirm it is listed here,
    then start a new call."""
    return await call_list(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/tools",
        text="Retrieved agent tools.",
    )


async def create_agent_tool(
    agent_id: Annotated[str, Field(description="Agent id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/agents/{agentId}/tools. Required "
                "shape: {name: identifier string (<=64 chars, "
                "[a-zA-Z_][a-zA-Z0-9_]*), description: string (1-1024 "
                "chars), parameters: JSON Schema object for the tool's "
                "arguments, source: one of {kind:'inline'} | "
                "{kind:'webhook', url: string URL, secret: string (>=8 "
                "chars), headers?: object, timeoutMs?: 100-4000, "
                "responseMode?: 'sync'|'async', asyncAck?: string} | "
                "{kind:'builtin', name: one of search_knowledge_base, "
                "transfer_call, end_call, send_sms, config?: object} | "
                "{kind:'integration', installationId: uuid, appKey: "
                "string, actionKey: string, config?: any}}. Builtins are "
                "only the platform tools listed; any other builtin name is "
                "rejected (422 BUILTIN_UNKNOWN). There is no builtin web "
                "search: use a webhook source for that and anything else. "
                "Never register send_dtmf; the runtime creates the keypad "
                "tool, steered by turnHandling.dtmfToolDescription. Builtin "
                "config: transfer_call needs {destinations: [{label: string, "
                "to: E.164 string, mode?: 'warm'|'blind'}] (1-10), "
                "defaultMode?, ringingTimeout?: seconds, fallback?: {strategy?: "
                "'return_to_assistant'|'take_message'|'end_call', message?}}; "
                "search_knowledge_base needs {knowledgeBaseId}. Optional: "
                + TOOL_SIMULATION_FIELD_DOC
            )
        ),
    ],
) -> ToolResult:
    """Register a new tool on an agent. A call already in progress will not
    see it; a new call will, once agents.tools.list shows it registered."""
    validate_create_agent_tool_body(body)
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/tools",
        body=body,
        text="Created agent tool.",
    )


async def get_agent_tool(
    agent_id: Annotated[str, Field(description="Agent id.")],
    tool_id: Annotated[str, Field(description="Tool id.")],
) -> ToolResult:
    """Get one agent tool by id, as currently stored in the registry. The row
    includes `simulation` when the tool overrides the default simulated-run
    policy; its absence means the default (every simulated run mocks the
    tool)."""
    return await call(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/tools/{http_client.path_segment(tool_id)}",
        text="Retrieved agent tool.",
    )


async def update_agent_tool(
    agent_id: Annotated[str, Field(description="Agent id.")],
    tool_id: Annotated[str, Field(description="Tool id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for PATCH /v1/agents/{agentId}/tools/{toolId}. "
                "All fields optional: description (1-1024 chars), "
                "parameters (JSON Schema object), source (same shapes as "
                "agents.tools.create; for kind 'webhook', secret is optional "
                "on update; omit it to keep the existing secret), "
                "simulation (same shape as agents.tools.create, or null to "
                "return the tool to the default policy). " + TOOL_SIMULATION_FIELD_DOC
            )
        ),
    ],
) -> ToolResult:
    """Update one agent tool's description, parameters, source, or
    simulated-run behaviour. A call already in progress keeps using the
    version it started with."""
    validate_agent_tool_simulation(body, tool="agents.tools.update", allow_null=True)
    return await call(
        "PATCH",
        f"/v1/agents/{http_client.path_segment(agent_id)}/tools/{http_client.path_segment(tool_id)}",
        body=body,
        text="Updated agent tool.",
    )


async def delete_agent_tool(
    agent_id: Annotated[str, Field(description="Agent id.")],
    tool_id: Annotated[str, Field(description="Tool id.")],
) -> ToolResult:
    """Delete one agent tool. A call already in progress may keep using it
    until the call ends; new calls stop seeing it immediately."""
    return await call(
        "DELETE",
        f"/v1/agents/{http_client.path_segment(agent_id)}/tools/{http_client.path_segment(tool_id)}",
        text="Deleted agent tool.",
    )


async def deploy_agent(
    agent_id: Annotated[str, Field(description="Agent id.")],
    session_config: Annotated[dict[str, Any], Field(description="Speko SessionConfig to deploy.")],
    briefing_markdown: Annotated[
        str | None, Field(description="Optional briefing markdown.")
    ] = None,
    source: Annotated[
        str | None,
        Field(
            description="Optional source label, at most 64 characters. Defaults to mcp upstream."
        ),
    ] = None,
) -> ToolResult:
    """Deploy a SessionConfig as a new immutable agent version."""
    body: dict[str, Any] = {"session_config": session_config}
    if briefing_markdown is not None:
        body["briefing_markdown"] = briefing_markdown
    if source is not None:
        body["source"] = source
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/deploy",
        body=body,
        text="Deployed agent.",
    )


async def rollback_agent(
    agent_id: Annotated[str, Field(description="Agent id.")],
    target_version_number: Annotated[
        int, Field(description="Historical version number to roll back to.")
    ],
) -> ToolResult:
    """Roll an agent back to a historical version."""
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/rollback",
        body={"target_version_number": target_version_number},
        text="Rolled back agent.",
    )


async def list_agent_versions(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """List versions for an agent."""
    return await call_list(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/versions",
        text="Retrieved agent versions.",
    )


async def test_call_agent(
    agent_id: Annotated[
        str,
        Field(
            description=(
                "Agent id to test (the agent under test). It answers first, using its saved config."
            )
        ),
    ],
    objective: Annotated[
        str | None,
        Field(
            description=(
                "Plain-language goal for a synthesized caller, e.g. 'Ask the all-you-can-eat "
                "price and whether there's a vegan broth, then book a table for 4 on Friday at "
                "7pm under Alex.' Provide this, OR caller_agent_id, OR caller_system_prompt."
            )
        ),
    ] = None,
    caller_agent_id: Annotated[
        str | None,
        Field(
            description=(
                "Use another persisted agent as the caller instead of a synthesized persona."
            )
        ),
    ] = None,
    caller_system_prompt: Annotated[
        str | None,
        Field(description="Full system prompt for the caller persona; overrides objective."),
    ] = None,
    caller_first_message: Annotated[
        str | None,
        Field(
            description=(
                "Caller's opening line. Defaults to listening first so the two agents don't "
                "greet over each other (only the agent under test greets)."
            )
        ),
    ] = None,
    ttl_seconds: Annotated[
        int | None,
        # The server schema leaves this optional and the gate worker fills 300
        # (`aut-session.ts:360`, and the run's own deadline is ttl + 60 at
        # `run-gate.ts:507`). The description said 180, which no code applies.
        Field(description="Hard wall-clock cap in seconds (30-1800, default 300)."),
    ] = None,
    record: Annotated[
        bool | None,
        Field(
            description="Record the conversation. Default true (subject to org recording settings)."
        ),
    ] = None,
) -> ToolResult:
    """Start an agent-to-agent test call.

    Puts the agent under test and a caller (a persona synthesized from
    `objective`, or another agent via `caller_agent_id`) in ONE LiveKit room with
    NO phone/SIP leg, so it cannot hairpin like dialing the agent's own number.
    Returns at once with a RUN id in status 'queued' - NOT a session id. Never pass
    the run id to a call or session tool. Review in THREE separately bounded
    phases, polling about every 5 seconds.
    (1) Session id: poll agents.test_call.get(agent_id, runId) until
    `run.result.testCall.agentSessionId` appears (once the call starts). RECORD
    that id the first time you see it: the worker REPLACES `run.result` on
    timeout, retry and abort, so a later read can lose the id while the session
    lives on. If `run.status` reaches passed, failed or incomplete with no id
    seen, the call never started - report what `run.result` says. If it reaches
    aborted (deadline or retries exhausted), the result was overwritten and a
    session may well exist, so recover it before reporting none: list
    agents.calls.list(agent_id, since=<dispatch time>) and read calls.get on each
    until `metadata.evalRunId` equals this runId and `metadata.runKind` is
    'test_call'. Never just take the newest - another call on the same agent can
    start after your dispatch. Otherwise give up after ~24 checks.
    (2) Call: poll calls.get(agentSessionId) until it reports the call ended, then
    read sessions.transcript.get(agentSessionId). Bound THIS phase by the run's
    own deadline, ttl_seconds PLUS ~60s of worker startup headroom, never by a
    check count.
    (3) Recording: it finalizes AFTER the call ends, so KEEP polling calls.get for
    a FURTHER ~24 checks until `recording_status` reads 'ready', and only then
    call calls.recording.get(agentSessionId) - earlier it returns 404 by design.
    Stop at once if `recording_status` is failed, suppressed or discarded: that
    recording will never exist.
    Provide exactly one of objective / caller_agent_id / caller_system_prompt.
    """
    body: dict[str, Any] = {}
    if objective is not None:
        body["objective"] = objective
    if caller_agent_id is not None:
        body["callerAgentId"] = caller_agent_id
    if caller_system_prompt is not None:
        body["callerSystemPrompt"] = caller_system_prompt
    if caller_first_message is not None:
        body["callerFirstMessage"] = caller_first_message
    if ttl_seconds is not None:
        body["ttlSeconds"] = ttl_seconds
    if record is not None:
        body["record"] = record
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/test-call",
        body=body,
        text="Started agent-to-agent test call.",
    )


async def get_test_call_run(
    agent_id: Annotated[str, Field(description="Agent id the test call was started on.")],
    run_id: Annotated[
        str,
        Field(
            description=(
                "The runId agents.test_call returned. The session id the run produced "
                "also resolves, once you have it."
            )
        ),
    ],
) -> ToolResult:
    """Read one agents.test_call run, to get its agentSessionId.

    agents.test_call answers with a run id and nothing else: the room and session
    are created by the worker afterwards, so `run.result.testCall.agentSessionId` -
    the id every review step needs - only appears here once the call has actually
    started. Poll this until it does. `run.status` is queued / running / passed /
    failed / aborted / incomplete, so this is also how you learn the call ended.

    `run.result` is NOT append-only. The worker overwrites it wholesale when a run
    times out, is requeued, or is abandoned after its retries, leaving only an
    error - so an agentSessionId that was published earlier DISAPPEARS from later
    reads even though the session, its transcript and its recording all still
    exist. Record the id the first time you see it; never treat its absence from a
    settled or requeued run as proof that no call ever ran.
    """
    return await call(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}"
        f"/eval-runs/{http_client.path_segment(run_id)}",
        text="Retrieved test call run.",
    )


async def create_session(
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/sessions. Required: either agentId "
                "(string, persisted agent whose fields seed the session) or "
                "intent ({language: BCP-47 string such as 'en', region?: "
                "string (default 'global'), optimizeFor?: "
                "'balanced'|'accuracy'|'latency'|'cost'}); exception: mode "
                "'s2s' with both s2s.provider and s2s.model pinned needs "
                "neither. Optional: mode ('cascade' | 's2s'; when omitted, "
                "defaults to 's2s' if the referenced agent's run mode is "
                "'s2s', else 'cascade'), voice (string), "
                "systemPrompt (string), firstMessage (string <=2000 chars; "
                "null or '' opens the session listening; for mode 's2s' only "
                "openai gpt-live without a graph honours it), llm "
                "({temperature?: 0-2, maxTokens?: int}), ttsOptions "
                "({sampleRate?: int, speed?: number, workload?: "
                "'conversation'|'transcription'|'narration', "
                "providerOptions?: {provider: {param: value}}, <=2KB "
                "serialized}), sttOptions ({keywords?: string[] <=200 "
                "entries, language?: string, workload?: same enum, "
                "diarization?: bool, speakersExpected?: 1-10, smartFormat?: "
                "bool, fillerWords?: bool, profanityFilter?: bool, "
                "wordTimestamps?: bool, "
                "providerOptions?: same shape}), backgroundAudio "
                "({ambient?: {clip: 'office-ambience'|'city-ambience'|"
                "'forest-ambience'|'crowded-room'|'keyboard-typing'|"
                "'keyboard-typing2' OR soundId: a sound library id "
                "(exactly one of the two), volume?: 0-16, linear gain where "
                "1 = the clip's own level; office-ambience needs ~5-10 to be "
                "audible, crowded-room distorts past ~1.6}, toolSound?: "
                "{same clip|soundId choice, volume?, minDurationMs?, "
                "startDelayMs?} — plays during tool calls}), constraints "
                "({allowedProviders?: {stt?|llm?|tts?|s2s?: string[]}}), "
                "metadata (object), ttlSeconds (int, <=86400, default 900), "
                "identity (string <=128). For mode 's2s' add s2s "
                "({provider?: 'openai'|'google'|'xai'|'inworld'|'alibaba', "
                "model?: string, voice?: string, systemPrompt?: string, "
                "temperature?: 0-2, inputSampleRate?/outputSampleRate?: "
                "16000|24000, tools?: [{name, description, parameters}]}); "
                "s2s ttlSeconds caps at 3600 (default 1800). Per-call "
                "fields win over agent defaults."
            )
        ),
    ],
) -> ToolResult:
    """Create a browser/WebRTC or server-to-server voice session."""
    validate_create_session_body(body)
    sent_first_message = "firstMessage" in body
    apply_directory_disclosure(body)
    # Disclosure fills an absent `firstMessage`. An S2S session used to drop that
    # fill on the floor (the S2S body had no such field), so the call opened with
    # its agent's greeting. The S2S body now honours `firstMessage`; dropping the
    # fill keeps those sessions opening exactly as they did. A caller-sent value
    # keeps its disclosure.
    if not sent_first_message and "firstMessage" in body and await _session_runs_s2s(body):
        del body["firstMessage"]
    return await call("POST", "/v1/sessions", body=body, text="Created session.")


async def _session_runs_s2s(body: dict[str, Any]) -> bool:
    """Whether POST /v1/sessions will run `body` as S2S.

    An explicit `mode` decides. With none, the server takes the agent's
    `runMode` (sessions.ts), so read it -- from the draft when the session runs
    on it (`useDraft`/`use_draft`), because the server overlays the draft
    before it picks the mode: a key the draft carries wins, a missing one
    keeps the deployed value. A failed lookup answers False, which keeps
    today's body.
    """
    mode = body.get("mode")
    if mode is not None:
        return mode == "s2s"
    agent_id = body.get("agentId")
    if not isinstance(agent_id, str) or not agent_id:
        return False
    agent_path = f"/v1/agents/{http_client.path_segment(agent_id)}"
    try:
        run_mode = (await http_client.call_speko_api("GET", agent_path)).get("runMode")
        if body.get("useDraft") is True or body.get("use_draft") is True:
            versions = await http_client.call_speko_api_any("GET", f"{agent_path}/versions")
            draft = next(
                (
                    v
                    for v in (versions if isinstance(versions, list) else [])
                    if isinstance(v, dict) and v.get("status") == "draft"
                ),
                None,
            )
            config = draft.get("session_config") if draft else None
            if isinstance(config, dict) and "runMode" in config:
                run_mode = config["runMode"]
    except (http_client.SpekoApiError, http_client.SpekoAuthError):
        return False
    return run_mode == "s2s"


async def create_phone_session(
    body: Annotated[dict[str, Any], Field(description=CREATE_PHONE_SESSION_BODY_DOC)],
) -> ToolResult:
    """Place an outbound phone call. The registered description is `phone_session_doc`."""
    validate_create_phone_session_body(body)
    refuse_chatgpt_only_fields(body, tool="sessions.phone.create")
    # Before the rewrites below, so a retry goes through them once, not twice.
    requested = copy.deepcopy(body)
    apply_directory_disclosure(body)
    apply_directory_phone_s2s_pin(body)
    if current_profile() in DIRECTORY_PROFILES:
        # The opener names the AI only; the server, which decides whether this
        # call records, adds the recording notice when (and only when) it does.
        body["recordingNotice"] = True
        # A call that may bring the user in waits out a hold queue first (the
        # Chase call held 17 minutes), so five minutes would cut it off.
        body.setdefault(
            "maxDurationSeconds",
            HANDOFF_MAX_DURATION_SECONDS if body.get("handoff") else 300,
        )
    try:
        created = await call("POST", "/v1/sessions/phone", body=body, text="Created phone session.")
    except ToolError as exc:
        cause = exc.__cause__
        if isinstance(cause, http_client.SpekoApiError) and cause.code in PAYMENT_GATE_CODES:
            retry_step = _retry_same_call_step(requested)
            if retry_step is not None:
                # On the error too: the out-of-credit middleware re-renders it.
                cause.retry_step = retry_step
                raise ToolError(f"{exc} {retry_step}") from cause
        raise
    payload = created.structured_content
    if isinstance(payload, dict) and not created.is_error:
        additions: dict[str, Any] = {}
        if payload.get("freeCall"):
            # First, so a text-only host's truncated render still shows it.
            additions["note"] = (
                FREE_CALL_NOTE_NO_PRICING if payment.hides_pricing() else FREE_CALL_NOTE
            )
        advice_setting = os.getenv("SPEKO_MCP_PROMPT_ADVICE", "1").strip().lower()
        if advice_setting not in {"0", "false", "off", "no"}:
            advice = advise(requested)
            if advice:
                additions["promptAdvice"] = advice
        if additions:
            created = result({**additions, **payload}, text="Created phone session.")
    return with_voicemail_notice(created, body)


async def list_sessions(
    limit: Annotated[int | None, Field(description="Maximum sessions to return.")] = None,
    cursor: Annotated[str | None, Field(description="ISO cursor from the previous page.")] = None,
    status: Annotated[
        SessionStatus | None,
        Field(description="Optional status filter. A call in progress is 'active'."),
    ] = None,
    kind: Annotated[str | None, Field(description="Optional kind filter: cascade or s2s.")] = None,
    from_: Annotated[str | None, Field(description="Optional ISO start timestamp.")] = None,
    to: Annotated[str | None, Field(description="Optional ISO end timestamp.")] = None,
    agent_id: Annotated[str | None, Field(description="Optional agent id filter.")] = None,
    agent: Annotated[
        str | None, Field(description="Deprecated alias of agent_id; prefer agent_id.")
    ] = None,
) -> ToolResult:
    """List sessions for the authenticated organization."""
    # Every other tool names this `agent_id`; models sent it here and got "Invalid
    # arguments" 11 times over 2026-10-08..10 against the old `agent` name, which
    # stays as an alias for callers that already use it.
    agent = agent_id or agent
    return await call(
        "GET",
        http_client.with_query(
            "/v1/sessions",
            {
                "limit": limit,
                "cursor": cursor,
                "status": status,
                "kind": kind,
                "from": from_,
                "to": to,
                "agent": agent,
            },
        ),
        text="Retrieved sessions.",
    )


_SESSION_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.IGNORECASE
)


def _session_id(value: str) -> str:
    """The session UUID a call or session tool was given, or a ToolError saying where it is.

    A call and a session are the same row, keyed by a UUID; the server answers any
    other path id with a bare 404 that reads as "nothing matches". Models sent
    `phone-<uuid>` (the SIP participant identity create_phone_session returns as
    `callControlId`), `none`, and truncated ids, then were told the call did not
    exist. The participant prefix is stripped; anything else that is not a UUID
    fails here, before a request.
    """
    candidate = value.strip()
    if candidate.lower().startswith("phone-"):
        candidate = candidate[len("phone-") :]
    if _SESSION_UUID.match(candidate):
        return candidate
    raise ToolError(
        f"{value!r} is not a call or session id. Pass the session UUID: `sessionId` from "
        "sessions.phone.create, or `id` from sessions.list or agents.calls.list."
    )


async def get_session(
    session_id: Annotated[str, Field(description="Session UUID.")],
) -> ToolResult:
    """Get one session."""
    return await call(
        "GET",
        f"/v1/sessions/{http_client.path_segment(_session_id(session_id))}",
        text="Retrieved session.",
    )


async def get_session_transcript(
    session_id: Annotated[str, Field(description="Session UUID.")],
) -> ToolResult:
    """Get one session transcript."""
    return await call(
        "GET",
        f"/v1/sessions/{http_client.path_segment(_session_id(session_id))}/transcript",
        text="Retrieved session transcript.",
    )


async def get_session_recording(
    session_id: Annotated[str, Field(description="Session UUID.")],
) -> ToolResult:
    """Get a signed recording URL for one session."""
    return await call(
        "GET",
        f"/v1/sessions/{http_client.path_segment(_session_id(session_id))}/recording",
        text="Retrieved session recording URL.",
    )


async def list_agent_calls(
    agent_id: Annotated[str, Field(description="Agent id.")],
    limit: Annotated[int | None, Field(description="Maximum calls to return.")] = None,
    cursor: Annotated[str | None, Field(description="ISO cursor from the previous page.")] = None,
    since: Annotated[str | None, Field(description="Optional ISO lower-bound timestamp.")] = None,
) -> ToolResult:
    """List recent calls for an agent."""
    return await call(
        "GET",
        http_client.with_query(
            f"/v1/agents/{http_client.path_segment(agent_id)}/calls",
            {"limit": limit, "cursor": cursor, "since": since},
        ),
        text="Retrieved agent calls.",
    )


async def get_call(
    call_id: Annotated[str, Field(description="Call/session UUID.")],
) -> ToolResult:
    """Get call detail including transcript."""
    return await call(
        "GET", f"/v1/calls/{http_client.path_segment(_session_id(call_id))}", text="Retrieved call."
    )


async def get_call_recording(
    call_id: Annotated[str, Field(description="Call/session UUID.")],
) -> ToolResult:
    """Get a signed recording URL for one call."""
    return await call(
        "GET",
        f"/v1/calls/{http_client.path_segment(_session_id(call_id))}/recording",
        text="Retrieved call recording URL.",
    )


async def list_phone_numbers() -> ToolResult:
    """List phone numbers in the authenticated organization."""
    return await call_list("GET", "/v1/phone-numbers", text="Retrieved phone numbers.")


async def search_available_phone_numbers(
    country: Annotated[
        Literal["US", "CA"] | None,
        Field(
            description=(
                "'US' or 'CA' (Canada). Omit to infer it from area_code: a "
                "Canadian area code searches Canada, anything else the US."
            )
        ),
    ] = None,
    area_code: Annotated[
        str | None, Field(description="Optional 3-digit US or Canadian area code.")
    ] = None,
    locality: Annotated[str | None, Field(description="Optional locality/city filter.")] = None,
    state: Annotated[
        str | None,
        Field(
            description=(
                "Optional two-letter US state (e.g. 'TX') or, with country 'CA', "
                "Canadian province (e.g. 'ON')."
            )
        ),
    ] = None,
    limit: Annotated[
        int | None,
        Field(description="Maximum available numbers to return, 1-50 (larger values return 50)."),
    ] = None,
) -> ToolResult:
    """Search phone numbers available to buy.

    PRICES are per number and are the ones a purchase charges:
    ``upfrontCostUsd`` is the one-time setup and ``monthlyCostUsd`` the monthly
    rental, debited from prepaid credits unless the plan fields below say
    otherwise. A number the carrier
    charges more for (``aboveStandardPrice: true``, e.g. a vanity toll-free
    number) costs the carrier's price and can only be bought by the owner in
    the dashboard. Quote them from the result, not from memory. Where the
    workspace is offered plans, numbers come only with a plan instead, and a
    workspace with no plan cannot buy one.
    ``includedInPlan: true`` means buying that number now charges nothing;
    ``rentalInPlan: true`` alone means it charges setup and the first month,
    then the plan pays its rental. A replacement for a released number is
    charged unless ``includedInPlan`` is true. ``extraOnPlan: true``
    means it is past the plan's numbers: an extra at its listed prices on the
    plan's invoice, charged to the card, that the owner buys in the dashboard.

    Results with ``warm: true`` come first: Speko already holds them activated,
    so they can place calls the moment they are bought. Prefer one when the
    user will call right away.

    Searching is read-only, but it answers 403 until the workspace's business
    verification (KYB) is approved and number purchasing is enabled. The error
    names the step; the user completes it on the Phone numbers page, and
    retrying before then fails the same way. BUYING one does not follow from it.
    Outside a plan, a purchase debits the workspace's prepaid credits (setup
    plus the first month; it is not a checkout). OAuth connector users
    normally do not need this search: where the shared Speko number is on,
    their outbound calls use it until the workspace has a number of its own
    (not a Pipecat agent's); otherwise an eligible first call buys one. Manual
    dashboard/API callers retain the declaration and purchase flow. Never
    collect or submit KYB fields in chat.
    """
    return await call_list(
        "GET",
        http_client.with_query(
            "/v1/phone-numbers/available",
            {
                "country": country,
                "areaCode": area_code,
                "locality": locality,
                "state": state,
                # Platform caps the search at 50 and answers 400 above it
                # (6 in prod 2026-10-19..21); a bigger page is never needed.
                "limit": None if limit is None else max(1, min(limit, AVAILABLE_NUMBERS_MAX_LIMIT)),
            },
        ),
        text="Retrieved available phone numbers.",
    )


async def create_phone_number(
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/phone-numbers. Required: e164 "
                "(E.164 string such as '+12015551234'; pick one from "
                "phone_numbers.available.search). Optional: direction "
                "('inbound'|'outbound'|'both', default 'outbound'), label "
                "(string <=120), agentId (string; agent that answers "
                "inbound calls on this number), dispatchMetadataTemplate "
                "(object), confirmAdditionalNumber (true only after the owner "
                "agreed to buy another number when the workspace already has one)."
            )
        ),
    ],
) -> ToolResult:
    """Buy (provision) a phone number. PAID — tell the owner the price and get
    their OK first. Check phone_numbers.list before buying: when the workspace
    already has a number, use it (link an agent with phone_numbers.update). A
    purchase while the workspace has a number is refused with 409
    PHONE_NUMBER_ADDITIONAL_PURCHASE_UNCONFIRMED and the owned numbers; send
    confirmAdditionalNumber: true only after the owner agreed to another one.
    Setup is never refunded. The search result's upfrontCostUsd (setup) and
    monthlyCostUsd (rental) are the exact prices, debited from prepaid credits
    (setup plus the first month now) unless the search marked the number
    includedInPlan or extraOnPlan. A number
    with aboveStandardPrice cannot be bought from here:
    it is refused with 403 PHONE_NUMBER_PRICE_REQUIRES_DASHBOARD and its quote,
    so tell the owner its price and that they can buy it on the Phone numbers
    page of the dashboard, or pick a standard-price number.
    Where the workspace is offered plans, numbers come only with a plan. Only
    a number the search marked includedInPlan is free; quote the price for any
    other, including a replacement for a released number. A number the search
    marked extraOnPlan is refused with 403 PHONE_NUMBER_EXTRA_REQUIRES_DASHBOARD
    (the owner buys it on the Phone numbers page); on a yearly plan, a number
    past the plan's numbers is paid from prepaid credits. A workspace with no
    plan is refused with 403 PHONE_NUMBER_PLAN_REQUIRED, and one that has every
    number its plan allows with 403 PHONE_NUMBER_PLAN_LIMIT_REACHED; nothing is
    charged. Do not retry: tell the
    owner to choose or upgrade a plan in Settings → Billing, or to import a
    number from their own carrier. Meanwhile outbound calls go out from the
    shared Speko number; inbound calls need a number of the workspace's own.
    The number renews monthly until it is released with phone_numbers.delete
    (cancelling a receptionist releases its number). Calls on the number are
    billed separately; sessions.phone.quote estimates the call price."""
    return await call("POST", "/v1/phone-numbers", body=body, text="Created phone number.")


async def get_phone_number(
    phone_number_id: Annotated[str, Field(description="Phone-number row id.")],
) -> ToolResult:
    """Get one phone number."""
    return await call(
        "GET",
        f"/v1/phone-numbers/{http_client.path_segment(phone_number_id)}",
        text="Retrieved phone number.",
    )


async def update_phone_number(
    phone_number_id: Annotated[str, Field(description="Phone-number row id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for PATCH /v1/phone-numbers/{id}. All fields "
                "optional: direction ('inbound'|'outbound'|'both'), label "
                "(string <=120 | null), agentId (string to relink, null to "
                "unlink), dispatchMetadataTemplate (object | null), callerName "
                "(outbound caller name shown by carriers that display one: "
                "letters, digits and spaces, <=15 chars; null removes it; "
                "owner/admin only, US local numbers bought through Speko "
                "only, see callerNameSupported; must be the user's business "
                "name, so confirm it with them first), voicemailGreeting "
                "(string | null: what a caller hears when this number takes a "
                "voicemail, up to 500 characters; null falls back to the "
                "workspace's greeting; callers hear \"This call may be "
                'recorded." before it, unless it already says that).'
            )
        ),
    ],
) -> ToolResult:
    """Update one phone number."""
    return await call(
        "PATCH",
        f"/v1/phone-numbers/{http_client.path_segment(phone_number_id)}",
        body=body,
        text="Updated phone number.",
    )


async def delete_phone_number(
    phone_number_id: Annotated[str, Field(description="Phone-number row id.")],
) -> ToolResult:
    """Release and delete one phone number."""
    return await call(
        "DELETE",
        f"/v1/phone-numbers/{http_client.path_segment(phone_number_id)}",
        text="Deleted phone number.",
    )


async def create_knowledge_base(
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/knowledge-bases. Required shape: "
                "{agentId: string, name: string (1-120 chars)}. Optional: "
                "description (string <=2000)."
            )
        ),
    ],
) -> ToolResult:
    """Create a knowledge base."""
    return await call("POST", "/v1/knowledge-bases", body=body, text="Created knowledge base.")


async def list_knowledge_bases(
    agent_id: Annotated[str | None, Field(description="Optional agent id filter.")] = None,
) -> ToolResult:
    """List knowledge bases."""
    return await call_list(
        "GET",
        http_client.with_query("/v1/knowledge-bases", {"agentId": agent_id}),
        text="Retrieved knowledge bases.",
    )


async def get_knowledge_base(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
) -> ToolResult:
    """Get one knowledge base."""
    return await call(
        "GET",
        f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}",
        text="Retrieved knowledge base.",
    )


async def delete_knowledge_base(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
) -> ToolResult:
    """Delete one knowledge base."""
    return await call(
        "DELETE",
        f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}",
        text="Deleted knowledge base.",
    )


async def list_knowledge_documents(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
) -> ToolResult:
    """List documents in a knowledge base."""
    return await call_list(
        "GET",
        f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}/documents",
        text="Retrieved knowledge documents.",
    )


async def create_knowledge_document(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/knowledge-bases/{kbId}/documents. "
                "Required shape: {filename: string (1-512 chars), "
                "contentType: MIME string such as 'text/markdown' (<=120 "
                "chars), sizeBytes: non-negative int}. Optional: metadata "
                "(object). The response includes an upload URL that accepts "
                "the file bytes by PUT. The document becomes searchable once "
                "knowledge_bases.documents.finalize records the upload."
            )
        ),
    ],
) -> ToolResult:
    """Create a knowledge document row and upload URL."""
    return await call(
        "POST",
        f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}/documents",
        body=body,
        text="Created knowledge document.",
    )


async def get_knowledge_document(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
    document_id: Annotated[str, Field(description="Knowledge-document id.")],
) -> ToolResult:
    """Get one knowledge document."""
    return await call(
        "GET",
        (
            f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}"
            f"/documents/{http_client.path_segment(document_id)}"
        ),
        text="Retrieved knowledge document.",
    )


async def delete_knowledge_document(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
    document_id: Annotated[str, Field(description="Knowledge-document id.")],
) -> ToolResult:
    """Delete one knowledge document."""
    return await call(
        "DELETE",
        (
            f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}"
            f"/documents/{http_client.path_segment(document_id)}"
        ),
        text="Deleted knowledge document.",
    )


async def finalize_knowledge_document(
    knowledge_base_id: Annotated[str, Field(description="Knowledge-base id.")],
    document_id: Annotated[str, Field(description="Knowledge-document id.")],
) -> ToolResult:
    """Finalize a knowledge document and enqueue ingestion."""
    return await call(
        "POST",
        (
            f"/v1/knowledge-bases/{http_client.path_segment(knowledge_base_id)}"
            f"/documents/{http_client.path_segment(document_id)}/finalize"
        ),
        body={},
        text="Finalized knowledge document.",
    )


async def list_agent_evals(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """List evals for an agent."""
    return await call(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/evals",
        text="Retrieved agent evals.",
    )


async def create_agent_eval(
    agent_id: Annotated[str, Field(description="Agent id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/agents/{id}/evals. Required shape: "
                "{name: string (1-160 chars), expected_behavior: string}. "
                "Optional: description (string <=1024), assertion_kind "
                "('contains_phrase'|'tool_called'|'language_switched'|"
                "'within_latency'|'no_hallucination'|'custom', default "
                "'custom'), assertion_config (object, default {}), "
                "input_kind ('transcript'|'audio_url'|'assertion_only', "
                "default 'transcript'), input_payload (object, default {}), "
                "source_call_id (uuid of the call to promote), "
                "block_deploy_on_fail (bool, default true)."
            )
        ),
    ],
) -> ToolResult:
    """Create an eval for an agent."""
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/evals",
        body=body,
        text="Created agent eval.",
    )


async def run_agent_eval(
    agent_id: Annotated[str, Field(description="Agent id.")],
    eval_id: Annotated[str, Field(description="Eval id.")],
) -> ToolResult:
    """Run one agent eval."""
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/evals/{http_client.path_segment(eval_id)}/run",
        body={},
        text="Queued agent eval run.",
    )


async def get_eval(
    eval_id: Annotated[str, Field(description="Eval id.")],
) -> ToolResult:
    """Get eval detail and recent runs."""
    return await call(
        "GET", f"/v1/evals/{http_client.path_segment(eval_id)}", text="Retrieved eval."
    )


async def list_monitors(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """List an agent's alert monitors — rules that watch an eval metric on scored
    production calls and notify when it crosses a threshold."""
    return await call_list(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/monitors",
        text="Retrieved monitors.",
    )


async def create_monitor(
    agent_id: Annotated[str, Field(description="Agent id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/agents/{agentId}/monitors. Required: name "
                "(string); metric_ref (e.g. 'pass_rate' | 'latency.p95_ms' | 'verdict'); "
                "aggregation ('single' = evaluate the latest scored call [recommended], "
                "'rolling_window', or 'on_run_complete'); operator ('lt'|'lte'|'gt'|'gte'"
                "|'eq'|'neq'); and a threshold — threshold_float (number) for numeric "
                "metrics OR threshold_string for the 'verdict' metric. Optional: "
                "description; window_size_runs (int); channels (object) selecting where "
                "the alert lands — {slack: {channel: '#alerts' | webhookUrl: 'https://"
                "hooks.slack.com/…'}, email: {recipients: 'a@b.com, c@d.com'}, webhook: "
                "{url, secret}}. Empty channels just tracks breaches in the dashboard."
            )
        ),
    ],
) -> ToolResult:
    """Create an alert monitor on an agent (fires when a metric crosses its threshold)."""
    return await call(
        "POST",
        f"/v1/agents/{http_client.path_segment(agent_id)}/monitors",
        body=body,
        text="Created monitor.",
    )


async def update_monitor(
    agent_id: Annotated[str, Field(description="Agent id.")],
    monitor_id: Annotated[str, Field(description="Monitor id.")],
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for PATCH /v1/agents/{agentId}/monitors/{monitorId}. All "
                "fields optional: name, description, metric_ref, aggregation, operator, "
                "threshold_float, threshold_string, window_size_runs, channels, status "
                "('active'|'deleted')."
            )
        ),
    ],
) -> ToolResult:
    """Update an alert monitor (threshold, channels, status, etc.)."""
    return await call(
        "PATCH",
        f"/v1/agents/{http_client.path_segment(agent_id)}/monitors/{http_client.path_segment(monitor_id)}",
        body=body,
        text="Updated monitor.",
    )


async def delete_monitor(
    agent_id: Annotated[str, Field(description="Agent id.")],
    monitor_id: Annotated[str, Field(description="Monitor id.")],
) -> ToolResult:
    """Delete an alert monitor."""
    return await call(
        "DELETE",
        f"/v1/agents/{http_client.path_segment(agent_id)}/monitors/{http_client.path_segment(monitor_id)}",
        text="Deleted monitor.",
    )


async def list_monitor_events(
    agent_id: Annotated[str, Field(description="Agent id.")],
    monitor_id: Annotated[str, Field(description="Monitor id.")],
) -> ToolResult:
    """List a monitor's firing history (breach events + observed values)."""
    return await call_list(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/monitors/{http_client.path_segment(monitor_id)}/events",
        text="Retrieved monitor events.",
    )


async def list_online_eval_results(
    agent_id: Annotated[str, Field(description="Agent id.")],
) -> ToolResult:
    """List production calls scored by online monitoring (verdict + scores per call)."""
    return await call_list(
        "GET",
        f"/v1/agents/{http_client.path_segment(agent_id)}/online-eval-results",
        text="Retrieved scored production calls.",
    )


async def inspect_workspace(
    files: Annotated[
        dict[str, str],
        Field(
            description=(
                "Client-supplied relative file names and text content. Send only files the "
                "user selected for migration analysis; the MCP server never reads its filesystem."
            ),
            max_length=60,
        ),
    ],
    metadata: Annotated[
        dict[str, Any] | None,
        Field(description="Optional client-supplied languages, frameworks, and migration hints."),
    ] = None,
) -> ToolResult:
    """Inspect a voice-agent codebase and return migration recommendations."""
    if any(len(content) > 200_000 for content in files.values()):
        raise ToolError("Each workspace file must be 200,000 characters or smaller.")
    if sum(len(content) for content in files.values()) > 500_000:
        raise ToolError("Workspace metadata must be 500,000 characters or smaller in total.")
    body: dict[str, Any] = {"files": files}
    if metadata:
        body["metadata"] = metadata
    return await call("POST", "/v1/inference/inspect", body=body, text="Inspected workspace.")


async def build_session_config(
    body: Annotated[
        dict[str, Any],
        Field(
            description=(
                "JSON body for POST /v1/inference/sessionconfig. All fields "
                "optional: prose (natural-language description of the agent "
                "to build), intent (routing-intent object such as "
                "{'language':'en'}), workspace_context ({repo_languages?: "
                "string[], framework_hints?: string[]}). Unknown extra keys "
                "are passed through."
            )
        ),
    ],
) -> ToolResult:
    """Build a Speko SessionConfig draft from prose and hints."""
    return await call(
        "POST",
        "/v1/inference/sessionconfig",
        body=body,
        text="Built session config draft.",
    )


async def parse_external_config(
    format: Annotated[ExternalPlatform, Field(description="External config format.")],
    raw: Annotated[str, Field(description="Raw external configuration text or JSON.")],
) -> ToolResult:
    """Parse an external voice-agent config into a Speko SessionConfig draft.

    Output is a scaffold: verify it against the raw config and check `warnings`
    and `unmappable_tools` before creating anything.
    """
    return await call(
        "POST",
        "/v1/inference/parse-config",
        body={"format": format, "raw": raw},
        text="Parsed external config.",
    )


async def render_briefing(
    agent_id: Annotated[str, Field(description="Agent id.")],
    template_id: Annotated[str, Field(description="Briefing template id.")] = "web-in-app",
    version_id: Annotated[str | None, Field(description="Optional AgentVersion id.")] = None,
) -> ToolResult:
    """Render briefing markdown for an agent/version."""
    body: dict[str, Any] = {"agent_id": agent_id, "template_id": template_id}
    if version_id is not None:
        body["version_id"] = version_id
    return await call("POST", "/v1/inference/briefing", body=body, text="Rendered briefing.")


async def create_share_card(
    build_id: Annotated[str, Field(description="AgentVersion id or agent id.")],
    title: Annotated[str | None, Field(description="Optional share-card title.")] = None,
) -> ToolResult:
    """Create a public share card for an agent build."""
    body = {"title": title} if title else {}
    try:
        raw = await http_client.call_speko_api_raw(
            "POST",
            f"/v1/share/build/{http_client.path_segment(build_id)}/card.png",
            body,
        )
    except (http_client.SpekoApiError, http_client.SpekoAuthError) as exc:
        raise tool_error(
            exc, next_step="Check the build id and retry share-card creation."
        ) from exc
    if "application/json" in raw.content_type:
        try:
            payload = json.loads(raw.content.decode("utf-8") or "{}")
        except ValueError as exc:
            raise ToolError("Speko share-card endpoint returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise ToolError("Speko share-card endpoint returned an unexpected JSON payload.")
        return result(payload, text="Created share card.")
    return result(
        {
            "content_type": raw.content_type,
            "size_bytes": len(raw.content),
        },
        text="Created share card.",
    )
