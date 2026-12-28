"""Read-only MCP over stdio and stateless Streamable HTTP (both protocol eras)."""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Protocol

import anyio
from mcp import MCPError, stdio_server, types
from mcp.server import Server, ServerRequestContext
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fel_mcp.admission import Admission
from fel_retrieval.evidence.interfaces import EvidenceReadError

_LOG = logging.getLogger(__name__)
# Every open HTTP request, from its headers to the end of its response. These only stop
# abuse. They sit far above admission (§7.4), whose refusals tell the client when to
# retry, because many users share the few addresses of a hosted MCP client.
_MAX_OPEN = 256
_MAX_OPEN_PER_IP = 128
_MAX_BODY_BYTES = 256 * 1024  # the largest valid call, with every character escaped, fits


class _UploadTimeout(Exception):
    pass


class _ResponseTimeout(Exception):
    pass


class _Adapter(Protocol):
    @property
    def tools(self) -> list[types.Tool]: ...

    @property
    def templates(self) -> list[types.ResourceTemplate]: ...

    def call(
        self, name: str, arguments: dict[str, Any], deadline: float, arrived: datetime
    ) -> types.CallToolResult: ...

    def read(self, uri: str, deadline: float, arrived: datetime) -> types.ReadResourceResult: ...


def _error(exc: EvidenceReadError) -> dict[str, Any]:
    # Only contract fields cross the wire. Never format a driver exception or traceback.
    detail: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "retryable": exc.retryable,
        "recovery": exc.recovery,
    }
    if exc.field is not None:
        detail["field"] = exc.field
    if exc.retry_after_seconds is not None:
        detail["retry_after_seconds"] = exc.retry_after_seconds
    elif exc.code == "deadline_exceeded":
        detail["retry_after_seconds"] = 1
    return {"error": detail}


@contextmanager
def _logged(name: str) -> Iterator[dict[str, Any]]:
    """One line per call: name, status, latency and pins (§8). Never the arguments."""
    began = monotonic()
    status = "cancelled"
    pins: dict[str, Any] = {}
    try:
        yield pins
        status = "ok"
    except EvidenceReadError as exc:
        status = exc.code
        raise
    except MCPError:
        status = "protocol_error"
        raise
    finally:
        _LOG.info(
            "mcp %s %s in %d ms, as_of=%s corpus=%s index=%s",
            name,
            status,
            (monotonic() - began) * 1000,
            pins.get("effective_as_of"),
            pins.get("corpus_version_id"),
            pins.get("index_version_id"),
        )


def _peer(ctx: ServerRequestContext) -> tuple[str, float, datetime]:
    """The client, and when its request arrived on both clocks: the deadline and the cutoff."""
    # Trust the ASGI peer only, never request-supplied forwarding headers.
    request = ctx.request
    if isinstance(request, Request):
        return _ip(request.scope), *request.scope["fel.arrived"]
    return "stdio", monotonic(), datetime.now(UTC)


def _ip(scope: Scope) -> str:
    return scope["client"][0] if scope.get("client") else "unknown"


def create_server(adapter: _Adapter, *, admission: Admission) -> Server:
    schemas = {tool.name: tool.input_schema for tool in adapter.tools}

    async def tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=adapter.tools)

    async def resources(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[])

    async def templates(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(resource_templates=adapter.templates)

    async def call(
        ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        ip, started_at, arrived = _peer(ctx)
        try:
            if params.name not in schemas:
                # §7.4 counts every tools/call. Never log the name: the caller chose it.
                with _logged("unknown tool"):
                    await admission.run(ip, lambda deadline: None, started_at=started_at)
                    raise MCPError(types.INVALID_PARAMS, "Unknown tool.")
            with _logged(params.name) as pins:
                result = await admission.run(
                    ip,
                    lambda deadline: adapter.call(
                        params.name, params.arguments or {}, deadline, arrived
                    ),
                    started_at=started_at,
                )
                pins.update((result.structured_content or {}).get("evidence_context", {}))
            return result
        except EvidenceReadError as exc:
            body = _error(exc)
            return types.CallToolResult(
                is_error=True,
                structured_content=body,
                content=[types.TextContent(text=json.dumps(body, separators=(",", ":")))],
            )

    async def read(
        ctx: ServerRequestContext, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        ip, started_at, arrived = _peer(ctx)
        try:
            with _logged("resources/read") as pins:
                result = await admission.run(
                    ip,
                    lambda deadline: adapter.read(params.uri, deadline, arrived),
                    started_at=started_at,
                )
                body = result.contents[0]
                if isinstance(body, types.TextResourceContents):
                    pins.update(json.loads(body.text).get("evidence_context", {}))
            return result
        except EvidenceReadError as exc:
            # ReadResourceResult has no isError flag. Preserve the envelope in error.data.
            codes = {"invalid_input": types.INVALID_PARAMS, "not_found": -32002}
            code = codes.get(exc.code, -32000)
            raise MCPError(code, exc.message, data=_error(exc)) from None

    return Server(
        "fel",
        version="0.0.0",
        get_tool_input_schema=schemas.get,
        on_list_tools=tools,
        on_list_resources=resources,
        on_list_resource_templates=templates,
        on_call_tool=call,
        on_read_resource=read,
    )


def _allowed(value: str, allowed: list[str]) -> bool:
    # The SDK treats ":*" as an arbitrary suffix. Restrict it to a numeric port.
    host, _, port = value.rpartition(":")
    return (value in allowed and not value.endswith(":*")) or (
        f"{host}:*" in allowed
        and port.isascii()
        and port.isdecimal()
        and len(port) <= 5
        and 0 < int(port) <= 65535
    )


class _RequestGuard:
    def __init__(self, app: ASGIApp, security: TransportSecuritySettings, timeout: float) -> None:
        self.app = app
        self.security = security
        self.timeout = timeout
        self.open: Counter[str] = Counter()  # event loop only, so it needs no lock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started_at = monotonic()
        scope["fel.arrived"] = (started_at, datetime.now(UTC))
        # Reject ambiguous headers before the SDK reads the body or logs rejected values.
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        origins = headers.getlist("origin")
        if len(hosts) != 1 or not _allowed(hosts[0], self.security.allowed_hosts):
            return await Response(status_code=421)(scope, receive, send)
        if len(origins) > 1 or (
            origins and not _allowed(origins[0], self.security.allowed_origins)
        ):
            return await Response(status_code=403)(scope, receive, send)
        # A stateless server has no messages to push. An idle GET stream would hold a
        # connection outside every §7.4 budget.
        if scope["method"] != "POST":
            refusal = Response(status_code=405, headers={"Allow": "POST"})
            return await refusal(scope, receive, send)

        # SDK 2.3's legacy envelope errors include Pydantic's input_value. Scrub only
        # these pre-dispatch JSON responses, leaving protocol codes and IDs intact.
        bad_request = False
        abandoned = False

        async def safe_send(message: Message) -> None:
            nonlocal bad_request, abandoned
            if message["type"] == "http.response.start" and message["status"] == 400:
                response_headers = MutableHeaders(scope=message)
                bad_request = response_headers.get("content-type") == "application/json"
                if bad_request:
                    del response_headers["content-length"]
            elif bad_request and message["type"] == "http.response.body":
                payload = json.loads(message["body"])
                if payload["error"]["code"] == types.INVALID_PARAMS:
                    payload["error"]["message"] = "Invalid request parameters"
                    message["body"] = json.dumps(payload).encode()
            if abandoned:
                raise _ResponseTimeout
            try:
                with anyio.fail_after(self.timeout):  # the client may have stopped reading
                    await send(message)
            except TimeoutError:
                abandoned = True
                raise _ResponseTimeout from None

        ip = _ip(scope)
        if self.open[ip] >= _MAX_OPEN_PER_IP or self.open.total() >= _MAX_OPEN:
            busy = Response(status_code=503, headers={"Retry-After": "1", "Connection": "close"})
            return await busy(scope, receive, send)
        uploading = True

        async def timed_receive() -> Message:
            # The SDK reads the whole body before it calls a handler, so a client that
            # stops sending would otherwise hold a connection outside every budget.
            nonlocal uploading
            if not uploading:
                return await receive()
            try:
                with anyio.fail_after(started_at + self.timeout - monotonic()):
                    message = await receive()
            except TimeoutError:
                raise _UploadTimeout from None
            uploading = message["type"] == "http.request" and message.get("more_body", False)
            return message

        self.open[ip] += 1
        try:
            await self.app(scope, timed_receive, safe_send)
        except _UploadTimeout:
            late = Response(status_code=408, headers={"Connection": "close"})
            await late(scope, receive, safe_send)
        except Exception:
            # Returning with the response unfinished makes the server close the connection.
            if not abandoned:
                raise
        finally:
            self.open[ip] -= 1
            if not self.open[ip]:
                del self.open[ip]


def create_app(
    adapter: _Adapter, *, allowed_hosts: list[str], allowed_origins: list[str], admission: Admission
) -> Starlette:
    """The host must enter the returned app's lifespan when mounting it as a subapp."""
    server = create_server(adapter, admission=admission)
    security = TransportSecuritySettings(
        allowed_hosts=allowed_hosts, allowed_origins=allowed_origins
    )
    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=security,
        max_request_body_size=_MAX_BODY_BYTES,
    )
    app.router.routes.append(Route("/mcp", endpoint=server.session_manager.asgi_app))
    app.add_middleware(_RequestGuard, security=security, timeout=admission.timeout)
    return app


async def run_stdio(adapter: _Adapter, *, admission: Admission) -> None:
    server = create_server(adapter, admission=admission)
    async with stdio_server() as (receive, send):
        await server.run(receive, send, server.create_initialization_options())
