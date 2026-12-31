"""Deployment-bound tool profiles for the hosted MCP endpoints.

App builders (v0, Lovable, Bolt, Replit, Base44, Figma Make) let users add
remote MCP servers whose tools inform the agent DURING code generation.
The full operational surface (sessions/numbers/KBs/evals/monitors/usage)
is too broad and too write-heavy for that use case, so the server supports
a curated builder preset on a dedicated host:

    https://builder-mcp.speko.ai/mcp

Two further hosts are published in third-party assistant directories:
``anthropic.speko.ai`` (Anthropic's MCP Directory) and ``chatgpt.speko.ai``
(OpenAI's Plugin Directory). Each is shaped by that directory's policy, so
they deliberately do not serve the same tool list.

``replit.speko.ai`` is a fourth host, shaped by what a Replit builder actually
does rather than by a directory policy — see ``REPLIT_PROFILE_TOOL_NAMES``.

A profile can also be the DEPLOYMENT default, via
``SPEKOAI_MCP_DEFAULT_PROFILE`` selects the immutable surface for one
deployment. Query parameters are deliberately ignored: a host is the policy
boundary, and callers cannot switch or widen its surface.

Design constraints (see platform issue #1169):

- On a deployment that leaves ``SPEKOAI_MCP_DEFAULT_PROFILE`` unset, the
  legacy default surface stays byte-identical for local development and
  backwards-compatible self-hosting.
- Every hosted deployment sets a known profile and serves it at bare ``/mcp``.
  The same path keeps RFC 9728 discovery and OAuth resource binding uniform;
  the hostname supplies the policy boundary.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence

import mcp.types as mt
from fastmcp.exceptions import NotFoundError
from fastmcp.prompts import Prompt
from fastmcp.resources import Resource
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool

from spekoai_mcp.action_manifest import action_entries, manifest_tool_names
from spekoai_mcp.apps import AUDIO_PLAYER_LEGACY_URI, AUDIO_PLAYER_URI, TOP_UP_URI

DEFAULT_PROFILE_ENV_VAR = "SPEKOAI_MCP_DEFAULT_PROFILE"
BUILDER_PROFILE = "builder"
CONNECTOR_PROFILE = "connector"
CHATGPT_PROFILE = "chatgpt"
REPLIT_PROFILE = "replit"
MUSE_PROFILE = "muse"
GEMINI_PROFILE = "gemini"
VERCEL_PROFILE = "vercel"
DICTATOR_PROFILE = "dictator"
CUSTOMER_PROFILE = "customer"

# Every value SPEKOAI_MCP_DEFAULT_PROFILE will honour. Unknown non-empty values
# fail closed instead of silently widening a deployment.
KNOWN_PROFILES: frozenset[str] = frozenset(
    {
        BUILDER_PROFILE,
        CONNECTOR_PROFILE,
        CHATGPT_PROFILE,
        REPLIT_PROFILE,
        MUSE_PROFILE,
        GEMINI_PROFILE,
        VERCEL_PROFILE,
        DICTATOR_PROFILE,
        CUSTOMER_PROFILE,
    }
)

_MANIFEST_TOOL_NAMES = frozenset(entry["id"] for entry in action_entries())
_DEFAULT_MANIFEST_TOOL_NAMES = manifest_tool_names("default")
_CUSTOMER_MANIFEST_TOOL_NAMES = manifest_tool_names(CUSTOMER_PROFILE)
_BUILDER_MANIFEST_TOOL_NAMES = manifest_tool_names(BUILDER_PROFILE)
_CONNECTOR_MANIFEST_TOOL_NAMES = manifest_tool_names(CONNECTOR_PROFILE)
_CHATGPT_MANIFEST_TOOL_NAMES = manifest_tool_names(CHATGPT_PROFILE)
_REPLIT_MANIFEST_TOOL_NAMES = manifest_tool_names(REPLIT_PROFILE)
_MUSE_MANIFEST_TOOL_NAMES = manifest_tool_names(MUSE_PROFILE)
_GEMINI_MANIFEST_TOOL_NAMES = manifest_tool_names(GEMINI_PROFILE)
_VERCEL_MANIFEST_TOOL_NAMES = manifest_tool_names(VERCEL_PROFILE)
_DICTATOR_MANIFEST_TOOL_NAMES = manifest_tool_names(DICTATOR_PROFILE)
# Actions the server refuses to an API-key principal (credentials, billing,
# agent access). Advertising them to an API-key session only produced 403
# ACTION_PRINCIPAL_FORBIDDEN on every call.
_OAUTH_ONLY_MANIFEST_TOOL_NAMES = frozenset(
    entry["id"] for entry in action_entries() if "api-key" not in entry.get("allowedPrincipals", [])
)


def session_is_api_key() -> bool:
    """Whether the current MCP request authenticated with a Speko API key."""
    claims = getattr(get_access_token(), "claims", None)
    return isinstance(claims, dict) and claims.get("auth_method") == "api_key"


# Scopes each manifest action requires (`requiredScopes`). The Platform refuses
# a call without them (403 ACTION_SCOPE_DENIED); prod 2026-11-28..12-03 had 70
# such refusals of credits.balance.get from grants without `speko:billing`,
# agents retrying in a loop because the tool was listed.
_MANIFEST_REQUIRED_SCOPES: dict[str, frozenset[str]] = {
    entry["id"]: frozenset(entry.get("requiredScopes", [])) for entry in action_entries()
}
# A legacy grant passes every scope check (`hasRequiredScopes` in
# packages/action-contracts).
_LEGACY_FULL_SCOPE = "speko:legacy-full"


def session_granted_scopes() -> frozenset[str] | None:
    """The scopes of the current request's token, or None when they are unknown.

    OAuth tokens carry the grant's scopes and API-key tokens carry the key's
    scopes from /v1/auth/api-key-context (SpekoApiKeyVerifier), the same lists
    the Platform checks. With no token (a local stdio session), or a token whose
    scope list names no `speko:` scope (no Speko grant this server can read),
    nothing is known and nothing is hidden.
    """
    scopes = getattr(get_access_token(), "scopes", None)
    if not isinstance(scopes, list | tuple | set | frozenset):
        return None
    granted = frozenset(scope for scope in scopes if isinstance(scope, str))
    if not any(scope.startswith("speko:") for scope in granted):
        return None
    return granted


# A slow organization read must not stall tools/list; past this, Studio is hidden.
STUDIO_LOOKUP_DEADLINE_S = 2.0


async def session_has_studio() -> bool:
    """Whether Studio is on for the session's workspace.

    Studio is a per-workspace launch gate on the Platform
    (`features.studio.enabled` on `GET /v1/organization`), which refuses the
    `studio.*` actions as unknown when it is off. Fails closed: no token, a
    failed request or a missing field all hide Studio.
    """
    if get_access_token() is None:
        return False
    from spekoai_mcp.http_client import call_speko_api

    try:
        organization = await asyncio.wait_for(
            call_speko_api("GET", "/v1/organization"), STUDIO_LOOKUP_DEADLINE_S
        )
    except Exception:
        return False
    features = organization.get("features")
    studio = features.get("studio") if isinstance(features, dict) else None
    return isinstance(studio, dict) and studio.get("enabled") is True


def session_has_scopes_for(name: str) -> bool:
    """Whether the session's grant has every scope the action ``name`` requires.

    Mirrors the Platform's `hasRequiredScopes`. Tools that are not manifest
    actions pass. For Studio, an authenticated empty grant denies access
    even if the token carries only non-Speko scopes.
    """
    required = _MANIFEST_REQUIRED_SCOPES.get(name)
    if not required:
        return True
    granted = session_granted_scopes()
    if granted is None:
        if name.startswith(_STUDIO_PREFIX):
            return getattr(get_access_token(), "scopes", None) is None
        return True
    return _LEGACY_FULL_SCOPE in granted or required <= granted


# The `connector` profile is the surface published in assistant directories
# (Anthropic's MCP Directory first).
#
# It used to keep the full operational surface, including real outbound calling
# via `sessions.phone.create`, on the theory that Anthropic's Software Directory
# Policy bans only *generated audio* — so dropping `audio.synthesize` was
# enough and the outbound-calling wedge survived. The MCP Directory team
# refuted that on 2026-08-27:
#
#   "in this product, configuring is arming. A deployed agent speaks on
#    inbound traffic with no further tool call, so those tools produce
#    synthetic speech just as directly as the generation tool does."
#
# So the line is not "does this tool return audio" but:
#
#   **No tool on a directory surface may produce synthetic speech, or arm
#     something that will.**
#
# Four groups fall on the wrong side of that line. The nine names the
# directory team enumerated are marked (A); the rest are the same category
# reached by their own reasoning, cut now rather than in another round trip.
#
#   generation        audio.synthesize (A)
#                     studio.* — Studio makes synthetic speech and serves the takes
#   live call         sessions.create (A), agents.test_call (A)
#   arming            agents.create (A), agents.update (A), agents.deploy (A),
#                     agents.rollback — redeploys a prior version, so it arms
#                     agents.tools.* writes — rewire what a live agent does
#                     knowledge_bases.* writes — change what a live agent says
#   inbound capacity  phone_numbers.create (A), phone_numbers.update (A)
#
# Held from the earlier cut, for bulk/unattended rather than speech reasons:
#
#   agents.evals.*    — one `evals.run` fans out into many sessions at once
#   agents.monitors.* — scoring rules over completed runs; harmless, but the
#                       name reads as scheduled automation to a reviewer
#
# One name came back on 2026-09-04. `sessions.phone.create` — placing a real
# outbound call to a real number with an agent the customer already deployed —
# is the reason a voice platform belongs in an assistant directory at all. A
# surface that can read transcripts of calls it cannot place is a viewer, not a
# connector. It is served with server-injected AI disclosure on every directory
# profile (`apply_directory_disclosure`), so the person who answers is told
# they are speaking to an AI before anything else is said, and it creates
# exactly one call per explicit tool call — no bulk, schedule or fan-out path
# reaches it. The one second leg is `handoff`: when the callee asks for the
# account holder, the agent rings the number the USER gave for themselves and
# bridges them in on answer. No screening agent speaks to them; the calling
# agent is muted once the bridge lands (the mute request follows the move, so
# the tail of its "please hold" can reach them).
# The rest of the cut stands: nothing on this surface generates
# speech on demand, and nothing configures or deploys an agent. See
# DIRECTORY_CALLING_TOOL_NAMES.
#
# What deliberately STAYS, because the team named it explicitly:
#
#   audio.transcribe  — speech-to-text generates no audio and returns only
#                       text, so it is outside the prohibition.
#   every read        — listing agents, sessions, transcripts, recordings,
#                       phone numbers, credits and usage.
#
# Also staying, and worth naming because they are writes: `agents.delete`,
# `phone_numbers.delete` and `knowledge_bases.delete` REMOVE capability rather
# than arm it, and `share_cards.create` and the `migration.*` tools produce
# drafts and documents, never speech.
#
# Direct MCP clients (Claude Code, Codex, Cursor) keep the full surface on a
# deployment whose `SPEKOAI_MCP_DEFAULT_PROFILE` is unset. Disclosure is
# enforced separately, in action_tools.
_STUDIO_PREFIX = "studio."
CONNECTOR_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "agents.evals.",
    "agents.monitors.",
    _STUDIO_PREFIX,
)

# Tools withheld from the published directory surface by exact name. See the
# four groups above; every entry here either produces synthetic speech or arms
# something that will.
CONNECTOR_EXCLUDED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        # generation, and re-fetching what it generated
        "audio.synthesize",
        "audio.synthesis.get",
        # only audio.synthesize reads this list
        "pronunciations.list",
        "pronunciations.update",
        # live session / call creation. `sessions.phone.create` is NOT here:
        # see DIRECTORY_CALLING_TOOL_NAMES.
        "sessions.create",
        "agents.test_call",
        "agents.test_call.get",
        # agent configuration and deployment — configuring is arming
        "agents.create",
        "agents.update",
        "agents.deploy",
        "agents.rollback",
        # rewiring the tools a live agent can call is configuring it.
        # `agents.tools.list` / `.get` are reads and stay.
        "agents.tools.create",
        "agents.tools.update",
        "agents.tools.delete",
        # knowledge-base writes change what a live agent says.
        "knowledge_bases.create",
        "knowledge_bases.documents.create",
        "knowledge_bases.documents.delete",
        "knowledge_bases.documents.finalize",
        # phone number provisioning — inbound capacity for an armed agent
        "phone_numbers.create",
        "phone_numbers.update",
        # Irreversible deletes and the one outward-facing create. These are NOT
        # "arming" — they remove capability or publish a page — so the earlier
        # cut deliberately kept them. They come off anyway, for a different
        # reason: a directory listing has to be describable in one honest
        # clause, and with these present the surface could not be called a read
        # surface. `phone_numbers.delete` also releases a billed number, and
        # `share_cards.create` publishes a public page for an agent build.
        # Reads of all four resources stay.
        "agents.delete",
        "phone_numbers.delete",
        "knowledge_bases.delete",
        "share_cards.create",
        # Texting a real person is the SMS twin of an undisclosed outbound
        # call, with no disclosure path to inject. Pinning an agent to a thread
        # or enabling its automation arms auto-replies. Thread reads stay.
        "sms.messages.send",
        "sms.conversations.reply",
        "sms.conversations.update",
    }
)

# The nine names the MCP Directory team enumerated on 2026-08-27. Kept as its
# own constant so a test can assert the reply we send them is true, rather than
# re-deriving the list from the exclusion set it is meant to check.
DIRECTORY_REQUIRED_ABSENT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "audio.synthesize",
        "sessions.create",
        "sessions.phone.create",
        "agents.test_call",
        "agents.test_call.get",
        "agents.create",
        "agents.update",
        "agents.deploy",
        "phone_numbers.create",
        "phone_numbers.update",
    }
)

# Names from that enumeration we serve anyway, and why. Kept as its own
# constant so the deviation is explicit and greppable rather than an absence in
# a set, and so a test can pin the exact scope of it.
#
# `sessions.phone.create` places one outbound call, to one number, per tool
# call, using an agent the customer deployed through some other surface. It is
# the product's whole reason to exist in a directory. Disclosure is injected
# server side on this path for every profile in DIRECTORY_PROFILES, so it is
# not the undisclosed-persona case the directory team saw in review.
DIRECTORY_CALLING_TOOL_NAMES: frozenset[str] = frozenset({"sessions.phone.create"})

# What the directory surface actually withholds today: their enumeration minus
# the calling path we reinstated. Assertions about the published surface use
# this; DIRECTORY_REQUIRED_ABSENT_TOOL_NAMES stays a verbatim record of the ask.
DIRECTORY_WITHHELD_TOOL_NAMES: frozenset[str] = (
    DIRECTORY_REQUIRED_ABSENT_TOOL_NAMES - DIRECTORY_CALLING_TOOL_NAMES
)

# The curated ChatGPT preset, published to OpenAI's Plugin Directory as
# `https://chatgpt.speko.ai/mcp`.
#
# This is a SEPARATE profile from `connector`, not a reuse of it, because the
# two directories forbid different things:
#
#   - Anthropic bans AI-generated audio, so `connector` drops audio.synthesize.
#     OpenAI has no such rule, so ChatGPT KEEPS it — synthesizing speech in a
#     voice and language ChatGPT cannot produce itself is half the offer.
#   - OpenAI bans selling digital goods, subscriptions, credits and tokens
#     through a plugin, and bans checkout or upgrade-initiation paths. That
#     removes phone_numbers.create / .available.search / .update (provisioning
#     a number is a paid purchase) and every credits.* and usage.* read.
#
# What is left is one consumer workflow — create an agent, edit it, place a
# call, watch it, read what was said — plus the two one-shot audio tools.
# `agents.update` is kept so an agent created here can be edited here,
# including its run mode. Everything that is account
# administration, agent dev-ops, document ingestion, vendor migration, or
# destructive is out: not because OpenAI forbids it, but because a focused tool
# set is what the review gate scores and what the model routes well over. No
# delete or rollback is kept. The tools that carry destructiveHint here are the
# overwrite and the sends OpenAI's guidelines (6.3) also count: agents.update,
# sessions.phone.create, sessions.end (a call the plugin places needs a way to
# hang it up) and the support-ticket create, reply and rate.
#
# Same referenced-tool rule as the builder preset: every tool a KEPT tool's
# description names must itself be kept. That pulls in agents.preview_stacks
# (named by agents.create as the source of stack tiers) and the
# agents.test_call review path (calls.get + sessions.transcript.get +
# calls.recording.get). agents.create names migration.external_config.parse
# only on profiles that serve it (`create_agent_body_doc` in action_tools), and
# tests/test_profile_text.py checks the rule on every profile.
#
# Two builder-only tools are borrowed. `audio.synthesize` routes by intent and
# will pick a voice on its own, so the profile is not dead-ended without them —
# but a plugin that can speak in hundreds of voices and a hundred-odd languages
# and cannot tell you which ones exist is answering half the question. Speaking
# is the differentiator here (ChatGPT cannot produce these voices itself), so
# `voices.list` and `models.list` come with it. They are pure reads.
#
# Reads first, writes last, in the order clients see them.
CHATGPT_PROFILE_TOOL_NAMES: list[str] = [
    "docs.search",
    "docs.get",
    "voices.list",
    "models.list",
    "agents.list",
    "agents.get",
    "agents.preview_stacks",
    "phone_numbers.list",
    "sessions.list",
    "sessions.get",
    "sessions.transcript.get",
    "sessions.recording.get",
    "agents.calls.list",
    "calls.get",
    "calls.recording.get",
    "agents.test_call.get",
    "phone_numbers.kyb.get",
    "audio.transcribe",
    "audio.synthesize",
    "audio.synthesis.get",
    "pronunciations.list",
    "pronunciations.update",
    "agents.create",
    "agents.update",
    "agents.test_call",
    "sessions.phone.create",
    "sessions.end",
    # Asking a person for help, from any surface a user can reach.
    "support.ticket.create",
    "support.ticket.list",
    "support.ticket.get",
    "support.ticket.reply",
    "support.ticket.rate",
]

# Manifest-generated actions that appear on the DEFAULT surface and have no
# hand-written Python twin in `action_tools.py`, in registration order. Every
# other manifest id on `default` shares a name with a legacy tool and so is
# already counted in `ACTION_TOOL_NAMES`. Kept explicit rather than derived:
# these tests exist to make an accidental change to the bare `/mcp` surface
# fail, and a derived expectation could never do that.
DEFAULT_MANIFEST_ONLY_TOOL_NAMES: list[str] = [
    "phone_numbers.kyb.get",
    "sessions.end",
    "sessions.phone.quote",
    "support.ticket.create",
    "support.ticket.list",
    "support.ticket.get",
    "support.ticket.reply",
    "support.ticket.rate",
    "sms.conversations.list",
    "sms.conversations.get",
    "sms.conversations.messages.list",
    "sms.conversations.update",
    "sms.conversations.reply",
    "sms.messages.list",
    "sms.messages.get",
    "sms.messages.send",
    "pronunciations.list",
    "pronunciations.update",
]

_CHATGPT_PROFILE_TOOL_SET = frozenset(CHATGPT_PROFILE_TOOL_NAMES) | _CHATGPT_MANIFEST_TOOL_NAMES

# The Meta Muse preset, published to Muse's connector directory as
# `https://muse.speko.ai/mcp`.
#
# Muse is a consumer assistant (US + Canada, 18+), but the person we build
# this surface for is the small-business owner inside it: someone who wants
# an AI receptionist on their business line and will never open the
# dashboard. So it starts from the ChatGPT preset (the call / watch / read
# workflow OpenAI already reviewed) and adds what that owner needs to finish
# the job from chat:
#
#   - setting up and going live: agents.update / agents.deploy, knowledge-base
#     writes, and buying and wiring a number. Muse's directory takes payments
#     (Stripe Link is Meta's stated partner), so unlike OpenAI there is no
#     purchase ban to design around.
#   - paying: the Stripe handoffs and the balance read. Each returns a
#     short-lived hosted URL; no tool on this surface moves money itself.
#
# Inbound is the product; outbound stays on. Both run with server-injected AI
# disclosure because this profile is in DIRECTORY_PROFILES.
#
# Manifest actions tagged `muse` (receptionist setup, integrations, support
# tickets, billing) join through `_MUSE_MANIFEST_TOOL_NAMES`.
MUSE_PROFILE_TOOL_NAMES: list[str] = [
    *CHATGPT_PROFILE_TOOL_NAMES[: CHATGPT_PROFILE_TOOL_NAMES.index("audio.transcribe")],
    "agents.tools.list",
    "agents.tools.get",
    "phone_numbers.get",
    "phone_numbers.available.search",
    "knowledge_bases.list",
    "knowledge_bases.get",
    "knowledge_bases.documents.list",
    "knowledge_bases.documents.get",
    "credits.balance.get",
    "billing.top_up_link.create",
    *CHATGPT_PROFILE_TOOL_NAMES[CHATGPT_PROFILE_TOOL_NAMES.index("audio.transcribe") :],
    "agents.deploy",
    "knowledge_bases.create",
    "knowledge_bases.documents.create",
    "knowledge_bases.documents.finalize",
    "phone_numbers.create",
    "phone_numbers.update",
    # Everything else an owner can do in the dashboard, so nobody is sent
    # there to finish a job: account and usage reads, agent versions and
    # tools, evals and monitors, sessions, sharing, vendor migration, and the
    # deletes. Deletes matter most: releasing a number is the only way to stop
    # its monthly charge. They carry the destructive hint, so Muse asks the
    # owner to confirm each one.
    "organization.get",
    "credits.ledger.list",
    "usage.summary.get",
    "agents.versions.list",
    "agents.rollback",
    "agents.tools.create",
    "agents.tools.update",
    "agents.tools.delete",
    "agents.evals.list",
    "agents.evals.create",
    "agents.evals.run",
    "evals.get",
    "agents.monitors.list",
    "agents.monitors.create",
    "agents.monitors.update",
    "agents.monitors.delete",
    "agents.monitors.events.list",
    "agents.monitoring.results.list",
    "sessions.create",
    "share_cards.create",
    "migration.workspace.inspect",
    "migration.session_config.build",
    "migration.external_config.parse",
    "migration.briefing.render",
    "knowledge_bases.documents.delete",
    "knowledge_bases.delete",
    "agents.delete",
    "phone_numbers.delete",
]

_MUSE_PROFILE_TOOL_SET = frozenset(MUSE_PROFILE_TOOL_NAMES) | _MUSE_MANIFEST_TOOL_NAMES

# The Google Gemini preset, published to Google's Connected Apps Platform as
# `https://gemini.speko.ai/mcp`.
#
# Google's Connected Apps policy ("Integration integrity") says a connected
# app "must not act as a proxy for, connect to, or facilitate communication
# with other AI agents that can perform actions autonomously. All
# agent-to-agent interactions are strictly prohibited." So this surface
# builds and tests no agents: agents.create, agents.update, agents.deploy and
# agents.test_call stay out, and with them agents.test_call.get and
# agents.preview_stacks, which only agents.create names.
#
# What is left are the three consumer journeys the listing promises:
#
#   - place one phone call per request, after the user has seen the price
#     (sessions.phone.quote), from a number the account already owns. The AI
#     disclosure opener is injected server side because this profile is in
#     DIRECTORY_PROFILES.
#   - read back what was said on a past call.
#   - narrate text to an audio file link, and transcribe an audio link.
#
# No purchase, billing, credentials, deletes, knowledge bases or SMS: account
# administration is review surface the three journeys do not need.
# agents.list / agents.get stay because sessions.phone.create takes an
# agentId, phone_numbers.kyb.get because a call needs the business
# declaration, calls.get / calls.recording.get because sessions.phone.create
# and audio.transcribe name them, and the support-ticket follow-ups because
# support.ticket.create names them.
#
# Reads first, writes last, in the order clients see them.
GEMINI_PROFILE_TOOL_NAMES: list[str] = [
    "voices.list",
    "models.list",
    "agents.list",
    "agents.get",
    "phone_numbers.list",
    "phone_numbers.kyb.get",
    "sessions.list",
    "sessions.get",
    "sessions.transcript.get",
    "sessions.recording.get",
    "calls.get",
    "calls.recording.get",
    "sessions.phone.quote",
    "audio.synthesis.get",
    "pronunciations.list",
    "pronunciations.update",
    "support.ticket.list",
    "support.ticket.get",
    "audio.transcribe",
    "audio.synthesize",
    "sessions.phone.create",
    "sessions.end",
    "support.ticket.create",
    "support.ticket.reply",
    "support.ticket.rate",
]

_GEMINI_PROFILE_TOOL_SET = frozenset(GEMINI_PROFILE_TOOL_NAMES) | _GEMINI_MANIFEST_TOOL_NAMES

# The Vercel Connect preset, published as `https://vercel.speko.ai/mcp`. Vercel's
# eve agent framework reaches outside services through Connect, and eve has no
# live phone voice of its own (its Twilio channel takes one spoken message and
# replies by SMS). The listing leads with phone calls, so this serves the Gemini
# surface: quoted calls with an agent the account already deployed, call
# read-backs, narration and transcription, and support tickets. Fork the list
# when the two listings need different tools.
#
# Connect authenticates with the user's Speko API key, so tools the server
# refuses to API keys are dropped by ToolProfileMiddleware on top of this list.
# The AI disclosure opener is injected server side because this profile is in
# DIRECTORY_PROFILES.
VERCEL_PROFILE_TOOL_NAMES: list[str] = GEMINI_PROFILE_TOOL_NAMES

_VERCEL_PROFILE_TOOL_SET = frozenset(VERCEL_PROFILE_TOOL_NAMES) | _VERCEL_MANIFEST_TOOL_NAMES

# The Dictator preset, served as `https://dictator.speko.ai/mcp`. Dictator is
# Telegram's assistant for the Mac (bundle `org.telegram.agent-harness`). It
# adds an online MCP server by its URL, signs the user in through the browser,
# and asks before each tool runs until the user allows that tool. It already
# has dictation, on-device speech-to-text and a basic offline voice, and it
# sends files and voice messages into Telegram chats. It has no phone line.
#
# So the surface is shaped by what a Telegram user asks their assistant to do
# that it cannot do alone, in this order:
#
#   - call someone for them: quote the price, place one call per request,
#     bring the user in when the other side asks for the account holder, and
#     read back the transcript and recording when it ends. Calls abroad need a
#     top-up, so the one-tap top-up link is served (this profile is in
#     payment.LINK_PROFILES). Auto top-up is served whole: the page that
#     saves a card, then read, resume, change or turn off. The paused notice
#     names the last three, and turning it on without a saved card cannot
#     charge, so the card page comes with them.
#   - call from a number that is theirs, so the person called sees a number
#     that can call back: verify the user's own mobile number as caller ID, or
#     buy a number, and release it to stop its monthly charge.
#   - answer their business line: the receptionist setup, its facts and
#     settings, a rehearsal call against a simulated caller before go live
#     (agents.test_call, where no phone rings), the forwarding check, go live,
#     pause, resume and cancel, and deleting the agent cancel leaves behind.
#   - say something in a voice Dictator does not have: narrate text to an
#     audio file it can send as a voice message, and transcribe an audio link.
#
# Telegram publishes no review rule for MCP servers, but this is a third-party
# assistant that calls real people for a consumer, so the profile is in
# DIRECTORY_PROFILES: every outbound call opens with the AI disclosure line,
# injected server side. For the same reason nothing here builds, edits or
# deploys a free-form voice agent, writes a knowledge base, sends an SMS
# (no disclosure path), or touches API keys, the gateway, evals, monitors or
# migrations. The receptionist tools configure one agent from the owner's own
# facts and answer only the owner's line.
#
# Reads first, writes last, in the order clients see them.
DICTATOR_PROFILE_TOOL_NAMES: list[str] = [
    # Voices for a voice message or a call.
    "voices.list",
    "voices.search",
    "models.list",
    # Who calls, from which number, and at what price.
    "agents.list",
    "agents.get",
    "phone_numbers.list",
    "phone_numbers.get",
    "phone_numbers.kyb.get",
    "phone_numbers.verified_caller_ids.list",
    "phone_numbers.available.search",
    "sessions.phone.quote",
    "credits.balance.get",
    "billing.auto_topup.get",
    # Reading back what was said.
    "sessions.list",
    "sessions.get",
    "sessions.transcript.get",
    "sessions.recording.get",
    "calls.get",
    "calls.recording.get",
    "agents.test_call.get",
    "agents.calls.list",
    "audio.synthesis.get",
    "pronunciations.list",
    "pronunciations.update",
    "support.ticket.list",
    "support.ticket.get",
    # One-shot audio.
    "audio.transcribe",
    "audio.synthesize",
    # Writes last.
    "sessions.phone.create",
    "sessions.end",
    "billing.top_up_link.create",
    "billing.checkout.create",
    "billing.auto_topup.setup",
    "billing.auto_topup.resume",
    "billing.auto_topup.update",
    "phone_numbers.verified_caller_ids.start",
    "phone_numbers.verified_caller_ids.confirm",
    "phone_numbers.verified_caller_ids.release",
    "phone_numbers.create",
    "phone_numbers.update",
    "phone_numbers.delete",
    "receptionist.setup",
    "receptionist.update_facts",
    "receptionist.settings.update",
    "agents.test_call",
    "receptionist.verify_forwarding",
    "receptionist.go_live",
    "receptionist.pause",
    "receptionist.resume",
    "receptionist.cancel",
    "agents.delete",
    "support.ticket.create",
    "support.ticket.reply",
    "support.ticket.rate",
]

_DICTATOR_PROFILE_TOOL_SET = frozenset(DICTATOR_PROFILE_TOOL_NAMES) | _DICTATOR_MANIFEST_TOOL_NAMES

# Profiles published in a third-party assistant directory. Every outbound call
# created through one of these MUST disclose that the caller is an AI (see
# `apply_directory_disclosure` in action_tools) — direct MCP clients on the
# default path are not rewritten.
DIRECTORY_PROFILES: frozenset[str] = frozenset(
    {
        CONNECTOR_PROFILE,
        CHATGPT_PROFILE,
        MUSE_PROFILE,
        GEMINI_PROFILE,
        VERCEL_PROFILE,
        DICTATOR_PROFILE,
    }
)

# The curated builder preset, in the order clients see it. Reads first,
# the sanctioned writes last (builder platforms default writes to
# ask-approval).
#
# Rule: every tool an INCLUDED tool's description REFERS to must itself be
# included, or builder agents dead-end on "Unknown tool". That pulls in
# `agents.preview_stacks` (named by agents.create as the source of stack
# tiers) and the agents.test_call review path (`calls.get` +
# `sessions.transcript.get` + `calls.recording.get`). agents.create names
# migration.external_config.parse only where it is served, so it stays out.
# The server instructions and `support_handoff` name support.ticket.create, so
# it is served here too.
#
# Descriptions state facts and never direct the model — see the directory
# policy acknowledgement on tool descriptions. Sequencing that used to live
# in descriptions is enforced by validate_create_agent_body instead, which
# returns next_step= guidance in its error.
BUILDER_PROFILE_TOOL_NAMES: list[str] = [
    "docs.search",
    "docs.get",
    "voices.list",
    "voices.search",
    "models.list",
    "agents.list",
    "agents.get",
    "agents.preview_stacks",
    "agents.calls.list",
    "calls.get",
    "sessions.transcript.get",
    "calls.recording.get",
    "agents.test_call.get",
    "code_snippets.get",
    "agents.create",
    "agents.test_call",
    "support.ticket.create",
    "support.ticket.list",
    "support.ticket.get",
    "support.ticket.reply",
    "support.ticket.rate",
]

# The Replit preset, published as `https://replit.speko.ai/mcp`.
#
# A separate profile from `builder`, not a reuse of it, for one measured
# reason. On 2026-09-08 a Replit user typed "i wanna build a page which has in
# app voice assistant to answer FAQ" and Replit Agent answered "I'll start with
# browser-native voice so there's no API-key setup just to get the first
# version working" — then shipped a page whose deployed bundle contains
# `webkitSpeechRecognition`, `speechSynthesis`, five hardcoded answers and zero
# calls to any voice provider. Agent never evaluated Speko. It ranked options
# by SETUP COST.
#
# Two things follow, and this list is shaped by both.
#
# 1. ORDER IS LOAD-BEARING. The `builder` preset serves `agents.list` and
#    `agents.get` early, and their output schemas alone are ~27.9k of a
#    42.3k-character `tools/list` payload, which pushes `code_snippets.get` —
#    the one tool that answers "build me a voice page" — past 38k. Here the
#    build-time tools come FIRST and the account reads come after them, so the
#    tool that answers the prompt is in the first few hundred characters.
#
# 2. THE PRESET HAS TO REACH THE SECOND QUESTION. `builder` has no phone
#    tools and no knowledge-base tools, so a builder who ships a voice FAQ and
#    then asks for a knowledge base or a phone number dead-ends. Both are the
#    obvious next asks on this surface, so both are served.
#
# What stays out, and why: gateway ops, evals, monitors, scenarios, billing,
# api keys, migrations and every destructive delete. Not because Replit
# forbids them — Replit has no review gate at all — but because a focused tool
# set is what a code-generating agent routes well over, and the measurement
# above is what happens when it is not focused.
#
# Same referenced-tool rule as the other presets: every tool a KEPT tool's
# description names must itself be kept. That pulls in `agents.preview_stacks`
# (named by agents.create) and the agents.test_call review path (`calls.get`,
# `sessions.transcript.get`, `calls.recording.get`). agents.create names
# migration.external_config.parse only where it is served.
#
# NOT in DIRECTORY_PROFILES, deliberately. Replit publishes no AI-disclosure
# policy for integrations, and `apply_directory_disclosure` overwrites
# `firstMessage` — which would silently replace a builder's own greeting on an
# in-app session where nobody is being cold-called. `builder` is excluded for
# the same reason. Revisit if Replit publishes a rule.
#
# Build-time first, reads next, writes last.
REPLIT_PROFILE_TOOL_NAMES: list[str] = [
    # Build time: what an agent needs while it is writing the app.
    "code_snippets.get",
    "voices.list",
    "voices.search",
    "models.list",
    "docs.search",
    "docs.get",
    "agents.preview_stacks",
    # Grounding the answers.
    "knowledge_bases.list",
    "knowledge_bases.get",
    "knowledge_bases.documents.list",
    "knowledge_bases.documents.get",
    # Agent and number reads.
    "agents.list",
    "agents.get",
    "phone_numbers.list",
    "phone_numbers.kyb.get",
    # Reviewing what was actually said.
    "agents.test_call.get",
    "agents.calls.list",
    "calls.get",
    "sessions.transcript.get",
    "calls.recording.get",
    # One-shot audio. Replit bans neither generated speech nor transcription.
    "audio.transcribe",
    "audio.synthesize",
    "audio.synthesis.get",
    "pronunciations.list",
    "support.ticket.list",
    "support.ticket.get",
    # Writes last.
    "knowledge_bases.create",
    "knowledge_bases.documents.create",
    "knowledge_bases.documents.finalize",
    "agents.create",
    "agents.update",
    "agents.deploy",
    "agents.test_call",
    "sessions.create",
    "sessions.phone.create",
    "sessions.end",
    "pronunciations.update",
    "support.ticket.create",
    "support.ticket.reply",
    "support.ticket.rate",
]

_REPLIT_PROFILE_TOOL_SET = frozenset(REPLIT_PROFILE_TOOL_NAMES) | _REPLIT_MANIFEST_TOOL_NAMES

# Tools that exist ONLY in the builder profile. These are registered on
# the shared server but must never leak into the default surface.
BUILDER_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "voices.list",
        "voices.search",
        "models.list",
        "code_snippets.get",
    }
)

# Keep Studio off the builder host even if a manifest action gains the builder tag.
_BUILDER_PROFILE_TOOL_SET = frozenset(
    name
    for name in (*BUILDER_PROFILE_TOOL_NAMES, *_BUILDER_MANIFEST_TOOL_NAMES)
    if not name.startswith(_STUDIO_PREFIX)
)


def default_profile() -> str | None:
    """Return the immutable tool profile configured for this deployment.

    Read from ``SPEKOAI_MCP_DEFAULT_PROFILE`` on every call rather than at
    import, so tests can set it without reloading the module. Unset returns
    ``None`` for backwards-compatible self-hosting and local development.

    This exists because a query parameter turned out to be the wrong place to
    put a policy boundary. The measurement in :func:`current_profile` was
    right about the transport: a real streamable-http client does repeat the
    whole URL on every request. What it could not cover is the directory
    *record*. Anthropic's MCP Directory listed us as
    ``https://mcp.speko.ai/mcp`` and scanned that, so ``?profile=connector``
    was never in play, and their review found the full surface behind a
    listing that said otherwise (2026-08-27):

        "The restricted profile does not resolve this, because the directory
         listing points at the base endpoint … The tools below need to come
         off that surface itself."

    A host-bound profile is the fix, because it cannot be dropped by a URL
    rewrite, a CDN rule, or a listing field somebody retyped. A deployment
    that sets ``SPEKOAI_MCP_DEFAULT_PROFILE=connector`` serves the connector
    surface at bare ``/mcp``, with no query string anywhere in the contract.

    Query parameters never participate in selection. On a restricted
    deployment the restriction is a property of the host, not a default a
    caller can opt out of. An unknown non-empty environment value raises rather
    than silently exposing the legacy surface.
    """
    value = (os.environ.get(DEFAULT_PROFILE_ENV_VAR) or "").strip()
    if not value:
        return None
    if value not in KNOWN_PROFILES:
        known = ", ".join(sorted(KNOWN_PROFILES))
        raise RuntimeError(f"{DEFAULT_PROFILE_ENV_VAR} must be one of: {known}")
    return value


def current_profile() -> str | None:
    """Return the deployment profile; request input can never override it.

    The name is kept because action relays and disclosure policy ask for the
    profile serving the current call. It is intentionally independent of the
    HTTP request: ``?profile=builder`` and every other query value are inert.
    """
    return default_profile()


# A `ui://` app renders one tool's result, so it is listed and readable only
# where that tool is served. The docs resources are served everywhere.
APP_RESOURCE_TOOLS: dict[str, str] = {
    AUDIO_PLAYER_URI: "audio.synthesize",
    AUDIO_PLAYER_LEGACY_URI: "audio.synthesize",
    TOP_UP_URI: "billing.top_up_link.create",
}

# The tools each prompt sends the model to. A prompt is listed and gettable
# only where its profile serves all of them.
PROMPT_REQUIRED_TOOLS: dict[str, tuple[str, ...]] = {
    "ticket": ("support.ticket.list", "support.ticket.get", "support.ticket.reply"),
    "scaffold_project": ("docs.search",),
    "migrate_voice_agent": (
        "migration.workspace.inspect",
        "migration.external_config.parse",
        "sessions.create",
        "agents.calls.list",
        "calls.get",
        "agents.evals.create",
        "agents.deploy",
    ),
}

# Prompts withheld by profile where the tool rule alone keeps them. ChatGPT has
# no project for scaffold_project to write into, and OpenAI's review reads a
# code-scaffolding command on a calling plugin as a listing that does not match
# what the plugin does (plugin guidelines 6.1).
PROMPT_WITHHELD_PROFILES: dict[str, frozenset[str]] = {
    "scaffold_project": frozenset({CHATGPT_PROFILE}),
    # Its published listing has no such command, and ChatGPT shows no prompts.
    "ticket": frozenset({CHATGPT_PROFILE}),
}


def profile_serves_resource(uri: str, profile: str | None) -> bool:
    """Whether ``profile`` lists and reads the resource at ``uri``."""
    tool = APP_RESOURCE_TOOLS.get(uri)
    return tool is None or profile_serves_tool(tool, profile)


def profile_serves_prompt(name: str, profile: str | None) -> bool:
    """Whether ``profile`` lists and renders the prompt ``name``."""
    if profile in PROMPT_WITHHELD_PROFILES.get(name, frozenset()):
        return False
    return all(profile_serves_tool(tool, profile) for tool in PROMPT_REQUIRED_TOOLS.get(name, ()))


class ToolProfileMiddleware(Middleware):
    """Filter the tool surface based on the deployment's configured profile.

    - default profile: hide (and refuse calls to) builder-only tools, so
      the advertised list and callable set are exactly the pre-profile
      surface.
    - builder profile: advertise exactly ``BUILDER_PROFILE_TOOL_NAMES``
      and refuse calls to anything else.
    - chatgpt profile: advertise exactly ``CHATGPT_PROFILE_TOOL_NAMES``
      and refuse calls to anything else.
    - replit profile: advertise exactly ``REPLIT_PROFILE_TOOL_NAMES``
      and refuse calls to anything else.

    Refusals raise the same ``NotFoundError("Unknown tool: ...")`` the
    FastMCP core raises for unregistered names, so a hidden tool is
    indistinguishable from a nonexistent one.

    Resources and prompts follow the tools they depend on
    (``profile_serves_resource`` / ``profile_serves_prompt``).
    """

    async def on_list_resources(
        self,
        context: MiddlewareContext[mt.ListResourcesRequest],
        call_next: CallNext[mt.ListResourcesRequest, Sequence[Resource]],
    ) -> Sequence[Resource]:
        profile = current_profile()
        resources = await call_next(context)
        return [r for r in resources if profile_serves_resource(str(r.uri), profile)]

    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, object],
    ) -> object:
        uri = str(context.message.uri)
        if not profile_serves_resource(uri, current_profile()):
            raise NotFoundError(f"Unknown resource: {uri!r}")
        return await call_next(context)

    async def on_list_prompts(
        self,
        context: MiddlewareContext[mt.ListPromptsRequest],
        call_next: CallNext[mt.ListPromptsRequest, Sequence[Prompt]],
    ) -> Sequence[Prompt]:
        profile = current_profile()
        prompts = await call_next(context)
        return [p for p in prompts if profile_serves_prompt(p.name, profile)]

    async def on_get_prompt(
        self,
        context: MiddlewareContext[mt.GetPromptRequestParams],
        call_next: CallNext[mt.GetPromptRequestParams, object],
    ) -> object:
        name = context.message.name
        if not profile_serves_prompt(name, current_profile()):
            raise NotFoundError(f"Unknown prompt: {name!r}")
        return await call_next(context)

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = _for_profile(await call_next(context), current_profile())
        if session_is_api_key():
            tools = [tool for tool in tools if tool.name not in _OAUTH_ONLY_MANIFEST_TOOL_NAMES]
        # A tool whose action needs a scope the grant lacks only answers 403, so
        # it is not listed. A call still reaches the Platform, whose refusal
        # says which scope to grant.
        tools = [tool for tool in tools if session_has_scopes_for(tool.name)]
        # Studio tools are listed only where the workspace has Studio; the
        # Platform answers them as unknown elsewhere. One request, and only
        # when a Studio tool would otherwise be listed.
        if any(tool.name.startswith(_STUDIO_PREFIX) for tool in tools):
            if not await session_has_studio():
                tools = [tool for tool in tools if not tool.name.startswith(_STUDIO_PREFIX)]
        return tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, object],
    ) -> object:
        name = context.message.name
        if name.startswith(_STUDIO_PREFIX) and not session_has_scopes_for(name):
            raise NotFoundError(f"Unknown tool: {name!r}")
        if session_is_api_key() and name in _OAUTH_ONLY_MANIFEST_TOOL_NAMES:
            raise NotFoundError(f"Unknown tool: {name!r}")
        profile = current_profile()
        if profile == CUSTOMER_PROFILE:
            if name in _MANIFEST_TOOL_NAMES and name not in _CUSTOMER_MANIFEST_TOOL_NAMES:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == BUILDER_PROFILE:
            if name not in _BUILDER_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == CHATGPT_PROFILE:
            if name not in _CHATGPT_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == REPLIT_PROFILE:
            if name not in _REPLIT_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == MUSE_PROFILE:
            if name not in _MUSE_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == GEMINI_PROFILE:
            if name not in _GEMINI_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == VERCEL_PROFILE:
            if name not in _VERCEL_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == DICTATOR_PROFILE:
            if name not in _DICTATOR_PROFILE_TOOL_SET:
                raise NotFoundError(f"Unknown tool: {name!r}")
        elif name in BUILDER_ONLY_TOOL_NAMES or (
            name in _MANIFEST_TOOL_NAMES and name not in _DEFAULT_MANIFEST_TOOL_NAMES
        ):
            raise NotFoundError(f"Unknown tool: {name!r}")
        elif profile == CONNECTOR_PROFILE and (
            _is_connector_excluded(name)
            or (name in _MANIFEST_TOOL_NAMES and name not in _CONNECTOR_MANIFEST_TOOL_NAMES)
        ):
            raise NotFoundError(f"Unknown tool: {name!r}")
        return await call_next(context)


def _for_profile(tools: Sequence[Tool], profile: str | None) -> Sequence[Tool]:
    if profile == CUSTOMER_PROFILE:
        return [
            tool
            for tool in tools
            if tool.name not in _MANIFEST_TOOL_NAMES or tool.name in _CUSTOMER_MANIFEST_TOOL_NAMES
        ]
    if profile == BUILDER_PROFILE:
        filtered = [tool for tool in tools if tool.name in _BUILDER_PROFILE_TOOL_SET]
        # Present the preset in its documented order: reads first,
        # the sanctioned writes last.
        filtered.sort(
            key=lambda tool: (
                (
                    0,
                    BUILDER_PROFILE_TOOL_NAMES.index(tool.name),
                )
                if tool.name in BUILDER_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == CHATGPT_PROFILE:
        filtered = [tool for tool in tools if tool.name in _CHATGPT_PROFILE_TOOL_SET]
        filtered.sort(
            key=lambda tool: (
                (
                    0,
                    CHATGPT_PROFILE_TOOL_NAMES.index(tool.name),
                )
                if tool.name in CHATGPT_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == MUSE_PROFILE:
        filtered = [tool for tool in tools if tool.name in _MUSE_PROFILE_TOOL_SET]
        filtered.sort(
            key=lambda tool: (
                (0, MUSE_PROFILE_TOOL_NAMES.index(tool.name))
                if tool.name in MUSE_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == GEMINI_PROFILE:
        filtered = [tool for tool in tools if tool.name in _GEMINI_PROFILE_TOOL_SET]
        filtered.sort(
            key=lambda tool: (
                (0, GEMINI_PROFILE_TOOL_NAMES.index(tool.name))
                if tool.name in GEMINI_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == VERCEL_PROFILE:
        filtered = [tool for tool in tools if tool.name in _VERCEL_PROFILE_TOOL_SET]
        filtered.sort(
            key=lambda tool: (
                (0, VERCEL_PROFILE_TOOL_NAMES.index(tool.name))
                if tool.name in VERCEL_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == DICTATOR_PROFILE:
        filtered = [tool for tool in tools if tool.name in _DICTATOR_PROFILE_TOOL_SET]
        filtered.sort(
            key=lambda tool: (
                (0, DICTATOR_PROFILE_TOOL_NAMES.index(tool.name))
                if tool.name in DICTATOR_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    if profile == REPLIT_PROFILE:
        filtered = [tool for tool in tools if tool.name in _REPLIT_PROFILE_TOOL_SET]
        # Build-time tools first; the order is the whole point of this
        # preset, so it is asserted in tests rather than left to registration.
        filtered.sort(
            key=lambda tool: (
                (
                    0,
                    REPLIT_PROFILE_TOOL_NAMES.index(tool.name),
                )
                if tool.name in REPLIT_PROFILE_TOOL_NAMES
                else (1, tool.name)
            )
        )
        return filtered
    visible = [
        tool
        for tool in tools
        if tool.name not in BUILDER_ONLY_TOOL_NAMES
        and (tool.name not in _MANIFEST_TOOL_NAMES or tool.name in _DEFAULT_MANIFEST_TOOL_NAMES)
    ]
    if profile == CONNECTOR_PROFILE:
        return [tool for tool in visible if not _is_connector_excluded(tool.name)]
    return visible


PHONE_CALLING_TOOL_NAME = "sessions.phone.create"


def profile_takes_search_ref(profile: str | None) -> bool:
    """Whether audio.synthesize takes a voices.search row's `search_ref` on ``profile``.

    Only where both tools are served. Elsewhere no row can supply one, so the
    parameter would only add text for the model to read.
    """
    return profile_serves_tool("voices.search", profile) and profile_serves_tool(
        "audio.synthesize", profile
    )


def profile_serves_tool(name: str, profile: str | None) -> bool:
    """Whether ``profile`` advertises ``name``.

    Mirrors ``ToolProfileMiddleware.on_list_tools`` branch for branch, and is
    asserted against it in tests, so a profile that gains or loses a tool
    changes this answer with it rather than drifting from a second list.
    """
    if profile == CUSTOMER_PROFILE:
        return name not in _MANIFEST_TOOL_NAMES or name in _CUSTOMER_MANIFEST_TOOL_NAMES
    if profile == BUILDER_PROFILE:
        return name in _BUILDER_PROFILE_TOOL_SET
    if profile == CHATGPT_PROFILE:
        return name in _CHATGPT_PROFILE_TOOL_SET
    if profile == MUSE_PROFILE:
        return name in _MUSE_PROFILE_TOOL_SET
    if profile == GEMINI_PROFILE:
        return name in _GEMINI_PROFILE_TOOL_SET
    if profile == VERCEL_PROFILE:
        return name in _VERCEL_PROFILE_TOOL_SET
    if profile == DICTATOR_PROFILE:
        return name in _DICTATOR_PROFILE_TOOL_SET
    if profile == REPLIT_PROFILE:
        return name in _REPLIT_PROFILE_TOOL_SET
    visible = name not in BUILDER_ONLY_TOOL_NAMES and (
        name not in _MANIFEST_TOOL_NAMES or name in _DEFAULT_MANIFEST_TOOL_NAMES
    )
    if profile == CONNECTOR_PROFILE:
        return visible and not _is_connector_excluded(name)
    return visible


def session_can_call(name: str) -> bool:
    """Whether the current request's session can call ``name``.

    The deployment's profile must serve it, an action the server refuses to
    API keys must not be offered to an API-key session, and the session's
    grant must have the scopes the action requires. Mirrors the checks in
    ``ToolProfileMiddleware.on_list_tools``, so an error message never points
    the model at a tool this session cannot call.
    """
    if not profile_serves_tool(name, current_profile()):
        return False
    if session_is_api_key() and name in _OAUTH_ONLY_MANIFEST_TOOL_NAMES:
        return False
    return session_has_scopes_for(name)


def profile_serves_phone_calls(profile: str | None) -> bool:
    """Whether this deployment's surface can actually place a call.

    Gates whether `speko:phone` is advertised. The `builder` preset serves no
    calling tool, so advertising it there would ask a v0/Lovable/Bolt user to
    approve phone access and then route them through the attestation and
    pricing clickwrap for a capability that surface does not expose.
    """
    return profile_serves_tool(PHONE_CALLING_TOOL_NAME, profile)


def _is_connector_excluded(name: str) -> bool:
    """True when a tool is hidden from the directory-published surface."""
    return name in CONNECTOR_EXCLUDED_TOOL_NAMES or name.startswith(CONNECTOR_EXCLUDED_PREFIXES)
