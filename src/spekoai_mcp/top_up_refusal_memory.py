"""Stop repeats of a payment refusal that cannot pass.

Agents that narrate a long script split it into parts and send each part to
audio.synthesize. In simulations (2026-12-20) Sonnet and Haiku sent up to 8
parts after the first refusal. Two refusals repeat for every part:
402 PROVIDER_REQUIRES_TOP_UP for requests pinned to a gated provider
(ElevenLabs), and 402 INSUFFICIENT_CREDITS for every request. This module
remembers each refusal per workspace for WINDOW_S seconds. A later request in
that window that the same refusal covers is not sent: the tool returns the
first refusal again, with one sentence that says it was not sent.

The window is short on purpose. A burst of parts arrives within seconds, and
a person who pays needs more than a minute (sign-in, checkout, and about a
minute before the credit counts), so a paid workspace is not held back.

The server is stateless HTTP (no MCP session id), so the key is the
organization id from the access token. The memory is per process: another
instance sends the request and gets the refusal from the API.

The match follows the server's order. After PROVIDER_REQUIRES_TOP_UP, an
explicit pin (TTS allowlist or `provider:model`) decides: held back when every
pinned vendor was refused. Without one, a voice decides: held back only when a
refused request used that voice with no other pin, which shows the voice is
the gated vendor's. Without a voice, a bare model of a refused vendor
(`eleven_v3`) is held back. Anything else is sent.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError

from spekoai_mcp import http_client, payment

logger = logging.getLogger(__name__)

WINDOW_S = 90.0
MAX_ENTRIES = 10_000

# The refusal message starts "<Names> needs one top-up of the workspace"
# (`topUpRefusalMessage` in apps/server/src/services/top-up-gated-providers.ts).
_NAMES_RE = re.compile(r"^(.+?) needs one top-up\b")
_DISPLAY_NAMES = {"elevenlabs": "ElevenLabs"}


# Bare model ids each gated vendor uses (the server reads `eleven_v3` as an
# ElevenLabs pin: `ttsProvidersOfferingModel`).
_BARE_MODEL_PREFIXES = {"elevenlabs": ("eleven_",)}


@dataclass(frozen=True)
class _Refusal:
    code: str
    # Gated providers for PROVIDER_REQUIRES_TOP_UP; empty for INSUFFICIENT_CREDITS,
    # which covers every request.
    providers: frozenset[str]
    # Voice ids the refused requests used; a later request with one of them
    # and no other pin routes to the same refused vendor.
    voices: frozenset[str]
    names: str
    text: str
    at: float


_lock = threading.Lock()
_refusals: OrderedDict[tuple[str, str], _Refusal] = OrderedDict()


def _now() -> float:
    return time.monotonic()


def clear() -> None:
    with _lock:
        _refusals.clear()


def _organization_id() -> str | None:
    from spekoai_mcp.profiles import get_access_token

    claims = getattr(get_access_token(), "claims", None)
    if not isinstance(claims, dict):
        return None
    value = claims.get("organization_id")
    return value if isinstance(value, str) and value else None


def _vendor(pin: str) -> str:
    return re.split(r"[:/]", pin.strip().lower(), maxsplit=1)[0]


def pinned_vendors(body: Any) -> frozenset[str]:
    """Vendors the request pins: TTS allowlist entries and a `provider:model` prefix."""
    if not isinstance(body, dict):
        return frozenset()
    vendors: set[str] = set()
    constraints = body.get("constraints")
    allowed = constraints.get("allowedProviders") if isinstance(constraints, dict) else None
    tts = allowed.get("tts") if isinstance(allowed, dict) else None
    if isinstance(tts, list):
        for entry in tts:
            if not isinstance(entry, str) or not entry.strip():
                # An entry this module cannot read: do not claim a match.
                return frozenset()
            vendors.add(_vendor(entry))
    model = body.get("model")
    if isinstance(model, str) and (":" in model or "/" in model):
        vendors.add(_vendor(model))
    vendors.discard("")
    return frozenset(vendors)


def _voice(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    voice = body.get("voice")
    return voice.strip() if isinstance(voice, str) and voice.strip() else None


def _bare_model(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    model = body.get("model")
    if isinstance(model, str) and model.strip() and ":" not in model and "/" not in model:
        return model.strip().lower()
    return None


def _covered_by(refusal: _Refusal, body: Any) -> bool:
    """Whether the server would refuse ``body`` for the same providers.

    Follows the server's order (`askedFor` in routes/synthesize.ts): an
    explicit pin (a `provider:model` model or the TTS allowlist) decides
    first; without one, the voice decides; without a voice, a bare model.
    """
    explicit = pinned_vendors(body)
    if explicit:
        return explicit <= refusal.providers
    voice = _voice(body)
    if voice is not None:
        # Only a voice that a refusal showed to be the gated vendor's.
        return voice in refusal.voices
    bare = _bare_model(body)
    if bare is not None:
        return any(
            bare.startswith(prefixes)
            for vendor, prefixes in _BARE_MODEL_PREFIXES.items()
            if vendor in refusal.providers
        )
    return False


def _refused_providers(exc: http_client.SpekoApiError, body: Any) -> frozenset[str]:
    match = _NAMES_RE.match(str(exc.message or "").strip())
    if match:
        names = {name.strip().lower().replace(" ", "") for name in match.group(1).split(",")}
        names.discard("")
        if names:
            return frozenset(names)
    return pinned_vendors(body)


def _display(providers: frozenset[str]) -> str:
    return ", ".join(_DISPLAY_NAMES.get(p, p) for p in sorted(providers))


def remember(body: Any, error: ToolError) -> None:
    """Record a payment refusal that repeats for later parts, and the text the model read."""
    exc = error.__cause__
    if not isinstance(exc, http_client.SpekoApiError):
        return
    organization_id = _organization_id()
    if organization_id is None:
        return
    if exc.code == payment.PROVIDER_REQUIRES_TOP_UP_CODE:
        code = exc.code
        providers = _refused_providers(exc, body)
        if not providers:
            return
        names = _display(providers)
    elif exc.credit_exhausted:
        code = payment.INSUFFICIENT_CREDITS_CODE
        providers = frozenset()
        names = ""
    else:
        return
    key = (organization_id, code)
    voice = _voice(body)
    # A voice proves its owner only when nothing else pinned the request: with
    # an explicit pin, the voice may belong to another vendor.
    voice_decided = bool(
        code == payment.PROVIDER_REQUIRES_TOP_UP_CODE and voice and not pinned_vendors(body)
    )
    voices = frozenset({voice}) if voice and voice_decided else frozenset()
    with _lock:
        previous = _refusals.get(key)
        if previous is not None and previous.providers == providers:
            voices |= previous.voices
    refusal = _Refusal(code, providers, voices, names, str(error), _now())
    with _lock:
        _refusals[key] = refusal
        _refusals.move_to_end(key)
        while len(_refusals) > MAX_ENTRIES:
            _refusals.popitem(last=False)


def _live(key: tuple[str, str], now: float) -> _Refusal | None:
    with _lock:
        refusal = _refusals.get(key)
        if refusal is None:
            return None
        if now - refusal.at >= WINDOW_S:
            del _refusals[key]
            return None
        return refusal


def repeat_refusal(body: Any, *, tool: str) -> str | None:
    """The refusal text to return instead of sending ``body``, or None to send it."""
    organization_id = _organization_id()
    if organization_id is None:
        return None
    now = _now()
    refusal = _live((organization_id, payment.INSUFFICIENT_CREDITS_CODE), now)
    if refusal is None:
        gated = _live((organization_id, payment.PROVIDER_REQUIRES_TOP_UP_CODE), now)
        if gated is not None and _covered_by(gated, body):
            refusal = gated
    if refusal is None:
        return None
    seconds = max(0, int(now - refusal.at))
    subject = f" for {refusal.names}" if refusal.names else ""
    fact = (
        f"Not sent: this workspace got the same refusal{subject} {seconds} seconds ago, "
        "and a repeat within "
        f"{int(WINDOW_S)} seconds returns it again."
    )
    logger.info(
        "%s not sent: repeat of %s for organization %s",
        tool,
        refusal.code,
        organization_id,
    )
    return f"{fact} {refusal.text}"
