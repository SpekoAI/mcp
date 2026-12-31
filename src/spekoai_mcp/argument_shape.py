"""Repair tool arguments whose meaning is unambiguous but whose shape is wrong.

Prod 2026-10-19..21 logged 218 "Invalid arguments for tool" rejections before
any request left this server, plus 30 Platform 400s for the same mistakes on
manifest tools. Nearly all were one of a few shapes:

- the fields of a ``body`` tool sent at the top level (``audio.synthesize``
  with ``text``/``intent``, ``sessions.phone.create`` with ``to``/``agentId``:
  ~90),
- the neighbouring naming convention (``agentId`` on ``sessions.list``,
  ``sessionId`` where the tool says ``session_id``: ~60),
- a wrapper the tool does not have (``audio.transcribe`` given
  ``body: '{"audio_url": ...}'``, ``sessions.get`` given ``path: {id}``),
- a bare ``id`` for the tool's one required ``*_id`` argument.

Each repair only fills a DECLARED argument the caller did not send, from a key
the tool does NOT declare, so anything genuinely ambiguous or conflicting still
reaches validation unchanged and fails with its own message.
"""

from __future__ import annotations

import json
import re
from typing import Any

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

BODY = "body"
# Wrappers models invent around a flat argument list.
_WRAPPER_KEYS = ("body", "path", "params", "arguments", "input", "query_params")

# Names models reach for instead of the declared one, per tool. camelCase /
# snake_case twins are handled generically and are not listed here.
_ALIASES: dict[str, dict[str, str]] = {
    "capabilities.describe": {"name": "actionId", "id": "actionId", "action": "actionId"},
    "operations.get": {"id": "operationId"},
    "operations.wait": {"id": "operationId"},
    "operations.cancel": {"id": "operationId"},
    "agents.duplicate": {"agent_id": "source_agent_id", "agentId": "source_agent_id"},
    "sessions.list": {
        "createdAfter": "from_",
        "created_after": "from_",
        "since": "from_",
        "from": "from_",
        "createdBefore": "to",
        "created_before": "to",
    },
    "phone_numbers.available.search": {"countryCode": "country", "country_code": "country"},
    # Models search a voice by its name: 264 calls in the week to 2026-11-20
    # sent `query` ('Charon') and were rejected before any request.
    "voices.search": {"query": "name"},
}

# `sessions.list` status words models use for the five the API accepts. One
# looping agent sent `in_progress` 242 times in a week.
_SESSION_STATUS_ALIASES = {
    "in_progress": "active",
    "in-progress": "active",
    "live": "active",
    "running": "active",
    "ringing": "connecting",
    "started": "connecting",
}
_SESSION_STATUSES = frozenset({"created", "connecting", "active", "ended", "failed"})

_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)")
# 'en', 'en-US', 'yue': a bare language a model put where the intent object goes.
_UNDERSCORE_LANGUAGE = re.compile(r"([A-Za-z]{2,3})_([A-Za-z]{2})")
# A BCP-47-shaped tag: a 2-3 letter language and optional subtags such as a
# script (zh-Hans), a region (pt-BR, es-419) or both. `_` is read as `-`.
_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*")

# Language NAMES models put where a code goes (`intent: "English"`: 37 Platform
# 400s in prod 2026-11-28..12-03). Only names with one clear code, in English
# and in the language itself; anything else gets _intent_language_message.
_LANGUAGE_NAMES = {
    "english": "en",
    "spanish": "es",
    "español": "es",
    "espanol": "es",
    "french": "fr",
    "français": "fr",
    "francais": "fr",
    "german": "de",
    "deutsch": "de",
    "italian": "it",
    "italiano": "it",
    "portuguese": "pt",
    "português": "pt",
    "portugues": "pt",
    "dutch": "nl",
    "nederlands": "nl",
    "japanese": "ja",
    "日本語": "ja",
    "korean": "ko",
    "한국어": "ko",
    "hindi": "hi",
    "हिन्दी": "hi",
    "arabic": "ar",
    "العربية": "ar",
    "russian": "ru",
    "русский": "ru",
    "polish": "pl",
    "polski": "pl",
    "turkish": "tr",
    "türkçe": "tr",
}


def _intent_language_message(value: str) -> str:
    return (
        "intent.language must be a BCP-47 language code such as 'en', 'es' or 'pt-BR', "
        f'sent as intent: {{"language": "en"}}. {value.strip()[:40]!r} is neither a '
        "language code nor a language name this server knows."
    )


def _language_code(value: str) -> str | None:
    """The code for a language name such as 'English' or 'Português', else None."""
    return _LANGUAGE_NAMES.get(value.strip().casefold())


def _language_from_string(value: str) -> str | None:
    """A language code for an intent sent as a bare string, else None.

    A tag passes through (`en_US` becomes `en-US`); a known name becomes its
    code ('English' becomes 'en').
    """
    text = value.strip()
    match = _UNDERSCORE_LANGUAGE.fullmatch(text)
    if match is not None:
        return f"{match.group(1).lower()}-{match.group(2).upper()}"
    if _LANGUAGE_TAG.fullmatch(text):
        return text.replace("_", "-")
    return _language_code(text)


# `phone_numbers.available.search` takes 'US' | 'CA'; models send the name.
_COUNTRY_NAMES = {
    "US": "US",
    "USA": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "CA": "CA",
    "CAN": "CA",
    "CANADA": "CA",
}


def _snake_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _camel_case(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _as_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _target_for(tool: str, key: str, declared: set[str], required: list[str]) -> str | None:
    target = _ALIASES.get(tool, {}).get(key)
    if target is None:
        twins = {_snake_case(key), _camel_case(key)} - {key}
        target = next((twin for twin in twins if twin in declared), None)
    if target is None and key == "id":
        ids = [name for name in required if name.endswith("_id") or name.endswith("Id")]
        target = ids[0] if len(ids) == 1 else None
    return target if target in declared else None


def normalize_arguments(
    tool: str, input_schema: dict[str, Any], arguments: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Return ``arguments`` reshaped to ``input_schema`` where that is unambiguous."""
    properties = input_schema.get("properties")
    if not isinstance(properties, dict) or not arguments:
        return arguments
    declared = set(properties)
    required = [name for name in input_schema.get("required", []) if isinstance(name, str)]
    args = dict(arguments)

    # 1. A wrapper the tool does not have: lift its fields to the top level.
    if BODY in declared:
        body = _as_object(args.get(BODY))
        if body is not None:
            args[BODY] = body
    else:
        for wrapper in _WRAPPER_KEYS:
            if wrapper in declared or wrapper not in args:
                continue
            inner = _as_object(args[wrapper])
            if inner is None:
                continue
            # A wrapper that disagrees with a top-level argument is ambiguous
            # (which agent should agents.delete remove?): leave it for
            # validation to reject rather than pick one.
            if any(key in args and args[key] != value for key, value in inner.items()):
                continue
            del args[wrapper]
            args.update(inner)

    # 2. A declared argument under another name.
    for key in list(args):
        if key in declared:
            continue
        target = _target_for(tool, key, declared, required)
        if target is not None and target not in args:
            args[target] = args.pop(key)

    # 3. Body fields sent at the top level: everything the tool still does not
    #    declare belongs in the body.
    if BODY in declared and BODY not in args:
        stray = {key: value for key, value in args.items() if key not in declared}
        if stray:
            args = {key: value for key, value in args.items() if key in declared}
            args[BODY] = stray

    if tool == "phone_numbers.available.search" and isinstance(args.get("country"), str):
        args["country"] = _COUNTRY_NAMES.get(args["country"].strip().upper(), args["country"])
    if tool == "audio.transcribe":
        _lift_transcribe_intent(args)
    if tool == "audio.synthesize" and isinstance(args.get(BODY), dict):
        args[BODY] = _repair_synthesize_body(args[BODY])
        # `search_ref` sits beside `body`, not in it. The API would drop it there.
        if "search_ref" in declared and "search_ref" in args[BODY]:
            args.setdefault("search_ref", args[BODY].pop("search_ref"))
    if tool == "sessions.list" and isinstance(args.get("status"), str):
        status = args["status"].strip().lower()
        status = _SESSION_STATUS_ALIASES.get(status, status)
        if status in _SESSION_STATUSES:
            args["status"] = status
    return args


def _lift_transcribe_intent(args: dict[str, Any]) -> None:
    """`audio.transcribe` given `intent: {language}` the way audio.synthesize takes it.

    227 "Invalid arguments" a week. Lifted only when `intent` holds nothing but
    a language that agrees with any `language` already sent; an intent with
    other keys (optimizeFor, region) is left for validation, so no preference
    is dropped without the caller hearing about it.
    """
    raw = args.get("intent")
    intent = _as_object(raw)
    if intent is None and isinstance(raw, str):
        # `intent: "English"`, `intent: "en"` or `intent: "zh-Hans"`.
        code = _language_from_string(raw)
        if code is None:
            raise ToolError(_intent_language_message(raw))
        intent = {"language": code}
    if intent is None or set(intent) != {"language"}:
        return
    language = intent.get("language")
    if not isinstance(language, str) or not language.strip():
        return
    language = _language_code(language) or language
    if "language" in args and args["language"] != language:
        return
    args["language"] = language
    del args["intent"]


def _repair_synthesize_body(body: dict[str, Any]) -> dict[str, Any]:
    """Fix nested `audio.synthesize` body shapes whose meaning is unambiguous.

    About 270 Platform 400s a week were one of these. Anything else is left for
    the API to reject with its own message.
    """
    body = dict(body)
    speed = body.get("speed")
    if isinstance(speed, str) and _NUMBER.fullmatch(speed.strip()):
        body["speed"] = float(speed)
    for flag in ("spokenForm", "speakBracketedText", "useSavedPronunciations"):
        value = body.get(flag)
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            body[flag] = value.strip().lower() == "true"
    intent = body.get("intent")
    if isinstance(intent, str):
        parsed = _as_object(intent)
        if parsed is not None:
            intent = parsed
        elif (code := _language_from_string(intent)) is not None:
            intent = {"language": code}
        else:
            raise ToolError(_intent_language_message(intent))
    if isinstance(intent, dict):
        intent = dict(intent)
        language = intent.get("language")
        match = _UNDERSCORE_LANGUAGE.fullmatch(language) if isinstance(language, str) else None
        if match is not None:
            intent["language"] = f"{match.group(1).lower()}-{match.group(2).upper()}"
        elif isinstance(language, str) and (code := _language_code(language)) is not None:
            intent["language"] = code
    if intent is not None:
        body["intent"] = intent
    constraints = body.get("constraints")
    if isinstance(constraints, dict) and isinstance(constraints.get("allowedProviders"), list):
        body["constraints"] = {
            **constraints,
            "allowedProviders": {"tts": constraints["allowedProviders"]},
        }
    return body


class ArgumentShapeMiddleware(Middleware):
    """Apply :func:`normalize_arguments` before FastMCP validates a call."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, object],
    ) -> object:
        server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
        arguments = context.message.arguments
        if server is None or not arguments:
            return await call_next(context)
        tool = await server.get_tool(context.message.name)
        if tool is None:
            return await call_next(context)
        reshaped = normalize_arguments(context.message.name, tool.parameters, arguments)
        if reshaped != arguments:
            message = context.message.model_copy(update={"arguments": reshaped})
            context = context.copy(message=message)
        return await call_next(context)
