"""Hosted MCP admission follows the legacy API, including direct Router tools."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import Context, ContextVar
from time import monotonic

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp import types as mt
from starlette.requests import Request
from starlette.responses import JSONResponse

from spekoai_mcp.http_client import SpekoApiError, get_api_base

CODE = "PLATFORM_MAINTENANCE"
# Match the server's legacy-cutover-reader.
REFRESH_SECONDS = 2.0
READ_TIMEOUT = 2.0
MAX_AGE_MS = 60_000
TOOL_MESSAGE = (
    "Speko is moving. This request was not started. Please try again in a few minutes. "
    "Do not retry automatically."
)
# MultiAuth can collapse verifier failures into an ordinary challenge. Carry the
# lookup outcome through its task boundary, scoped to this HTTP request only.
lookup_unavailable: ContextVar[asyncio.Event | None] = ContextVar(
    "lookup_unavailable", default=None
)


async def read_status(client: httpx.AsyncClient | None = None) -> dict[str, object] | None:
    if client is not None:
        return await _read_status(client)
    # An explicit public probe is independent of admission.
    async with httpx.AsyncClient(timeout=READ_TIMEOUT, follow_redirects=False) as probe:
        return await _read_status(probe)


async def _read_status(client: httpx.AsyncClient) -> dict[str, object] | None:
    try:
        response = await client.get(
            f"{get_api_base()}/maintenance", headers={"Cache-Control": "no-cache"}
        )
        # During the first parallel rollout or an API rollback the old API
        # redirects or returns 404. Without the route there is no freeze.
        if response.status_code == 404 or 300 <= response.status_code < 400:
            return {"phase": "open", "generation": None, "accepting": True, "ageMs": 0}
        if response.status_code != 200:
            return None
        data = response.json()
        if not isinstance(data, dict):
            return None
        phase = data.get("phase")
        if phase not in ("open", "draining", "held"):
            return None
        if data.get("accepting") is not (phase == "open"):
            return None
        for key in ("generation", "ageMs"):
            if type(data.get(key)) is not int or data[key] < 0:
                return None
        return {key: data[key] for key in ("phase", "generation", "accepting", "ageMs")}
    except (httpx.HTTPError, ValueError, RecursionError):
        return None


class PhaseReader:
    """Requests drive one shared refresh, even with CPU suspended between calls."""

    def __init__(self) -> None:
        self._until = 0.0
        self._started = 0.0
        self._inflight: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None

    async def accepting(self) -> bool:
        now = monotonic()
        fresh = now < self._until
        if fresh and now - self._started < REFRESH_SECONDS:
            return True

        # No await between checking and publishing the task on the ASGI loop.
        task = self._inflight
        if task is not None and not task.done() and now - self._started >= READ_TIMEOUT:
            # A warm instance can suspend mid-refresh, including its timeout.
            task.cancel()
            task = None
        if task is None or task.done():
            self._started = now
            # The shared read must not inherit the initiating caller's auth context.
            task = Context().run(asyncio.create_task, self._refresh(now))
            self._inflight = task
        if fresh:
            return True
        try:
            # One disconnected caller must not cancel everyone else's read.
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                return False
            raise
        return monotonic() < self._until

    async def _refresh(self, started: float) -> None:
        try:
            status = await asyncio.wait_for(read_status(self._client), timeout=READ_TIMEOUT)
        except asyncio.TimeoutError:
            return
        if not status or self._started != started:
            return
        if status["phase"] != "open":
            self._until = 0.0
            return
        # Include the GET. An older snapshot cannot extend the last fresh open.
        age = status["ageMs"]
        if isinstance(age, int) and 0 <= age < MAX_AGE_MS:
            self._until = max(self._until, started + (MAX_AGE_MS - age) / 1000)

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with httpx.AsyncClient(timeout=READ_TIMEOUT, follow_redirects=False) as client:
            self._client = client
            try:
                yield
            finally:
                if self._inflight is not None:
                    self._inflight.cancel()
                    with suppress(asyncio.CancelledError):
                        await self._inflight
                self._inflight = None
                self._client = None
                self._until = 0.0


reader = PhaseReader()


async def require_open() -> None:
    if not await reader.accepting():
        raise ToolError(TOOL_MESSAGE)


class MaintenanceMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, object],
    ) -> object:
        await require_open()
        try:
            return await call_next(context)
        except Exception as exc:
            # Both relays retain the API error as a cause. Only an explicit
            # refusal means the request did not start. Never infer it on timeout.
            cause: BaseException | None = exc
            seen: set[int] = set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, SpekoApiError):
                    if cause.status_code == 503 and cause.code == CODE:
                        raise ToolError(TOOL_MESSAGE) from exc
                    break
                cause = cause.__cause__ or cause.__context__
            raise


def unavailable() -> JSONResponse:
    return JSONResponse(
        {"code": CODE, "error": "Speko is moving. Please try again in a few minutes."},
        status_code=503,
        headers={"Cache-Control": "no-store", "Retry-After": "60"},
    )


async def refuse(request: Request) -> JSONResponse:
    # Only parse the body on closed transports. No account data, tool lookup,
    # argument validation or dispatch is needed to answer a JSON-RPC call.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            return unavailable()
        body.extend(chunk)
    try:
        rpc = json.loads(body)
        if (
            isinstance(rpc, dict)
            and rpc.get("jsonrpc") == "2.0"
            and rpc.get("method") == "tools/call"
            and isinstance(rpc.get("params"), dict)
            and isinstance(rpc["params"].get("name"), str)
            and type(rpc.get("id")) in (int, str)
        ):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": TOOL_MESSAGE}],
                    },
                },
                headers={"Cache-Control": "no-store"},
            )
    except (ValueError, RecursionError):
        pass
    return unavailable()
