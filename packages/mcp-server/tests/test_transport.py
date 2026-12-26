"""Offline protocol checks against the pinned SDK, without a live database."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from functools import partial
from io import StringIO
from time import monotonic
from typing import Any

import anyio
import httpx2
import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from mcp import Client, ClientSession, MCPError, stdio_server, types
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette

from fel_mcp import transport
from fel_mcp.admission import Admission
from fel_mcp.contracts import SCHEMAS
from fel_mcp.transport import create_app, create_server
from fel_retrieval.evidence.interfaces import ERROR_RULES, EvidenceReadError
from fel_retrieval.evidence.limits import invalid_input

pytestmark = pytest.mark.anyio
URL = "https://host.test/mcp"
URIS = ("fel://filings/A", "fel://spans/B")
PINS = {"effective_as_of": "2024-03-07T00:00:00Z", "corpus_version_id": "corpus-pin"}


class Stub:
    tools = [
        types.Tool(name="get_citation", input_schema={"type": "object", "required": ["span_id"]})
    ]
    templates = [
        types.ResourceTemplate(name=name, uri_template=f"fel://{name}/{{id}}")
        for name in ("filings", "spans")
    ]

    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    def _check(self, deadline: float) -> None:
        assert 0 < deadline - monotonic() <= 10
        self.calls += 1
        if self.error is not None:
            raise self.error

    def call(
        self, name: str, arguments: dict[str, Any], deadline: float, arrived: datetime
    ) -> types.CallToolResult:
        self._check(deadline)
        self.arrived = arrived
        return types.CallToolResult(content=[], structured_content={"name": name, **arguments})

    def read(self, uri: str, deadline: float, arrived: datetime) -> types.ReadResourceResult:
        self._check(deadline)
        self.arrived = arrived
        return types.ReadResourceResult(contents=[types.TextResourceContents(uri=uri, text="{}")])


def _app(stub: Stub, gate: Admission) -> Starlette:
    return create_app(
        stub, admission=gate, allowed_hosts=["host.test"], allowed_origins=["https://host.test"]
    )


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_http_sdk_tool_and_both_templates_share_budget(version: str) -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=3))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
        streamable_http_client(URL, http_client=http) as streams,
        ClientSession(*streams) as client,
    ):
        result = await (client.initialize() if version == "2025-11-25" else client.discover())
        assert client.protocol_version == version
        assert result.capabilities.resources and result.capabilities.tools
        assert (await client.list_resources()).resources == []
        assert (await client.list_tools()).tools == stub.tools
        assert (await client.list_resource_templates()).resource_templates == stub.templates
        for uri in URIS:
            assert (await client.read_resource(uri)).contents[0].uri == uri
        call = await client.call_tool("get_citation", {"span_id": "B"})
        assert call.structured_content == {"name": "get_citation", "span_id": "B"}
        limited = await client.call_tool("get_citation")
        assert limited.is_error and limited.structured_content["error"]["code"] == "rate_limited"
        Draft202012Validator(SCHEMAS["mcp-error"]).validate(limited.structured_content)
        with pytest.raises(MCPError) as error:
            await client.read_resource(URIS[0])
        assert error.value.error.data == limited.structured_content
        assert stub.calls == 3


async def test_safe_failures_and_unknown_tool(caplog: pytest.LogCaptureFixture) -> None:
    stub = Stub()
    caplog.set_level(logging.DEBUG)
    validator = Draft202012Validator(SCHEMAS["mcp-error"])
    async with Client(create_server(stub, admission=Admission(rpm=60))) as client:
        with pytest.raises(MCPError) as error:
            await client.call_tool("private prompt", {})
        assert error.value.error.code == types.INVALID_PARAMS
        assert "private prompt" not in str(error.value)
        assert stub.calls == 0
        for code, (retryable, wait, field) in ERROR_RULES.items():
            if code == "not_found":
                stub.error = EvidenceReadError.not_found()
            elif code == "invalid_input":
                stub.error = invalid_input("query", "must be at most 500 characters")
            elif code == "unavailable":
                stub.error = RuntimeError("private prompt")
            else:
                stub.error = EvidenceReadError(
                    code,
                    "Read failed.",
                    recovery="Check the request.",
                    retryable=retryable,
                    retry_after_seconds=30 if wait else None,
                    field="corpus_version_id" if field else None,
                )
            call = await client.call_tool("get_citation", {"query": "private prompt"})
            assert call.is_error and call.structured_content["error"]["code"] == code
            validator.validate(call.structured_content)
            assert call.structured_content["error"]["retryable"] is retryable
            if retryable:
                assert call.structured_content["error"]["retry_after_seconds"] > 0
            assert isinstance(call.content[0], types.TextContent)
            assert json.loads(call.content[0].text) == call.structured_content
            assert "private prompt" not in call.model_dump_json()
            with pytest.raises(MCPError) as error:
                await client.read_resource(URIS[0])
            assert error.value.error.data == call.structured_content
    assert "private prompt" not in caplog.text


async def test_a_call_to_an_unknown_tool_uses_the_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="fel_mcp")
    async with Client(create_server(Stub(), admission=Admission(rpm=1))) as client:
        with pytest.raises(MCPError, match="Unknown tool"):
            await client.call_tool("private prompt", {})
        for name in ("private prompt", "get_citation"):
            limited = await client.call_tool(name, {"span_id": "B"})
            assert limited.structured_content["error"]["code"] == "rate_limited"
    assert "unknown tool protocol_error" in caplog.text
    assert "private prompt" not in caplog.text


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_reject_wrong_host_and_origin_before_lookup(version: str) -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=60))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
    ):
        headers = {"MCP-Protocol-Version": version, "Accept": "application/json, text/event-stream"}
        for name, value, status in [
            ("Host", "evil.test", 421),
            ("Origin", "https://evil.test", 403),
            ("Origin", "null", 403),
            ("Origin", "", 403),
        ]:
            response = await http.post(URL, headers={**headers, name: value}, json={})
            assert response.status_code == status
        for name, status in [("Host", 421), ("Origin", 403)]:
            duplicates = [*headers.items(), (name, "host.test"), (name, "other.test")]
            assert (await http.post(URL, headers=duplicates, json={})).status_code == status
        assert stub.calls == 0


async def test_malformed_legacy_envelope_stays_a_protocol_error_without_input_text() -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=1))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
    ):
        headers = {"MCP-Protocol-Version": "2025-11-25", "Accept": "application/json"}
        response = await http.post(
            URL,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": "private prompt"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == types.INVALID_PARAMS
        assert "private prompt" not in response.text
        assert stub.calls == 0


async def test_peer_budget_uses_asgi_ip_across_sessions_and_methods() -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=3, per_ip_rpm=1))
    async with app.router.lifespan_context(app):
        for n, peer in enumerate(("192.0.2.1", "192.0.2.1", "192.0.2.2")):
            asgi = httpx2.ASGITransport(app, client=(peer, 1234))
            async with (
                httpx2.AsyncClient(
                    transport=asgi, headers={"X-Forwarded-For": f"192.0.2.{n + 1}"}
                ) as http,
                streamable_http_client(URL, http_client=http) as streams,
                ClientSession(*streams) as client,
            ):
                if n == 0:
                    await client.initialize()
                    assert not (await client.call_tool("get_citation")).is_error
                else:
                    await client.discover()
                    if n == 1:
                        with pytest.raises(MCPError) as error:
                            await client.read_resource(URIS[1])
                        assert error.value.error.data["error"]["code"] == "rate_limited"
                    else:
                        assert (await client.read_resource(URIS[1])).contents[0].uri == URIS[1]
    assert stub.calls == 2


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_stdio_discovery_writes_one_protocol_message(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    client = {"name": "client", "version": "1"}
    if version == "2025-11-25":
        method = "initialize"
        params = {"protocolVersion": version, "clientInfo": client, "capabilities": {}}
    else:
        method = "server/discover"
        params = {
            "_meta": {
                types.PROTOCOL_VERSION_META_KEY: version,
                types.CLIENT_INFO_META_KEY: client,
                types.CLIENT_CAPABILITIES_META_KEY: {},
            }
        }
    request = json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
    output = StringIO()
    streams = partial(
        stdio_server,
        stdin=anyio.wrap_file(StringIO(request + "\n")),
        stdout=anyio.wrap_file(output),
    )
    monkeypatch.setattr(transport, "stdio_server", streams)
    await transport.run_stdio(Stub(), admission=Admission(rpm=1))
    response = json.loads(output.getvalue())
    assert response["id"] == 7
    assert set(response["result"]["capabilities"]) == {"resources", "tools"}


async def test_host_and_origin_wildcard_accepts_only_real_ports() -> None:
    app = create_app(
        Stub(),
        admission=Admission(rpm=1),
        allowed_hosts=["host.test:*"],
        allowed_origins=["https://host.test:*"],
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
    ):
        assert (await http.post(URL, headers={"Host": "wrong.test"})).status_code == 421
        headers = {"Host": "host.test:8000", "Origin": "https://host.test:8000"}
        for name, status in [("Host", 421), ("Origin", 403)]:
            bad = {**headers, name: headers[name] + "@wrong.test"}
            assert (await http.post(URL, headers=bad, json={})).status_code == status
        headers["Accept"] = "application/json"
        req = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        assert (await http.post(URL, headers=headers, json=req)).status_code == 200


async def test_resource_in_progress_sheds_tool_call_before_lookup() -> None:
    entered, release = threading.Event(), threading.Event()

    class Blocking(Stub):
        def _check(self, deadline: float) -> None:
            super()._check(deadline)
            entered.set()
            release.wait(3)

    stub = Blocking()
    server = create_server(stub, admission=Admission(rpm=2, per_ip=1))
    async with Client(server) as client, anyio.create_task_group() as group:
        group.start_soon(client.read_resource, URIS[0])
        try:
            assert await anyio.to_thread.run_sync(entered.wait, 2)
            result = await client.call_tool("get_citation")
            assert result.is_error and result.structured_content["error"]["code"] == "overloaded"
            assert stub.calls == 1
        finally:
            release.set()


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT"])
async def test_only_post_is_served(method: str) -> None:
    # A stateless server never pushes messages. An open GET stream would hold a
    # connection for as long as the client likes, outside every budget.
    app = _app(Stub(), Admission(rpm=1))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
    ):
        with anyio.fail_after(2):
            response = await http.request(method, URL, headers={"Accept": "text/event-stream"})
        assert response.status_code == 405 and response.headers["allow"] == "POST"
        refused = await http.request(method, URL, headers={"Host": "evil.test"})
        assert refused.status_code == 421


async def test_each_call_is_logged_without_its_arguments(caplog: pytest.LogCaptureFixture) -> None:
    class Pinned(Stub):
        def call(
            self, name: str, arguments: dict[str, Any], deadline: float, arrived: datetime
        ) -> types.CallToolResult:
            self._check(deadline)
            return types.CallToolResult(content=[], structured_content={"evidence_context": PINS})

        def read(self, uri: str, deadline: float, arrived: datetime) -> types.ReadResourceResult:
            self._check(deadline)
            text = json.dumps({"evidence_context": PINS})
            return types.ReadResourceResult(
                contents=[types.TextResourceContents(uri=uri, text=text)]
            )

    stub = Pinned()
    caplog.set_level(logging.INFO, logger="fel_mcp")
    async with Client(create_server(stub, admission=Admission(rpm=60))) as client:
        await client.call_tool("get_citation", {"query": "private prompt"})
        await client.read_resource(URIS[0])
        stub.error = EvidenceReadError.not_found()
        await client.call_tool("get_citation", {"query": "private prompt"})
    lines = [r.getMessage() for r in caplog.records if r.name == "fel_mcp.transport"]
    assert len(lines) == 3
    assert "get_citation ok" in lines[0] and "corpus-pin" in lines[0]
    assert "resources/read ok" in lines[1] and "corpus-pin" in lines[1]
    assert "get_citation not_found" in lines[2]
    assert "private prompt" not in caplog.text and URIS[0] not in caplog.text


HEADERS = [
    (b"host", b"host.test"),
    (b"accept", b"application/json, text/event-stream"),
    (b"content-type", b"application/json"),
    (b"mcp-protocol-version", b"2025-11-25"),
]
CALL = {"name": "get_citation", "arguments": {}}
BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": CALL}).encode()


class Upload:
    """One raw POST whose body arrives only when the test sends it."""

    def __init__(self, app: Starlette, ip: str = "192.0.2.1") -> None:
        self.app, self.ip = app, ip
        self.feed, self._body = anyio.create_memory_object_stream[dict[str, Any]](10)
        self.started = anyio.Event()
        self.done = anyio.Event()
        self.status = 0

    async def _receive(self) -> dict[str, Any]:
        self.started.set()
        return await self._body.receive()

    async def _send(self, message: Any) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = dict(message["headers"])

    async def run(self) -> None:
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "root_path": "",
            "query_string": b"",
            "http_version": "1.1",
            "scheme": "https",
            "server": ("host.test", 443),
            "client": (self.ip, 1234),
            "headers": HEADERS,
        }
        await self.app(scope, self._receive, self._send)
        self.done.set()

    async def finish(self) -> int:
        await self.feed.send({"type": "http.request", "body": BODY, "more_body": False})
        await self.done.wait()
        return self.status


async def test_an_upload_that_stalls_is_refused_at_the_deadline() -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=60, timeout=0.2))
    async with app.router.lifespan_context(app):
        stalled = Upload(app)
        await stalled.feed.send({"type": "http.request", "body": BODY[:5], "more_body": True})
        with anyio.fail_after(2):
            await stalled.run()
        assert stalled.status == 408 and stalled.headers[b"connection"] == b"close"
        assert stub.calls == 0


async def test_open_requests_are_capped_and_give_their_place_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(transport, "_MAX_OPEN_PER_IP", 2)
    monkeypatch.setattr(transport, "_MAX_OPEN", 3)
    stub = Stub()
    app = _app(stub, Admission(rpm=60))
    async with app.router.lifespan_context(app), anyio.create_task_group() as group:

        async def start(ip: str) -> Upload:
            upload = Upload(app, ip)
            group.start_soon(upload.run)
            await upload.started.wait()
            return upload

        async def refused(ip: str) -> None:
            upload = Upload(app, ip)
            await upload.run()
            assert upload.status == 503 and upload.headers[b"retry-after"] == b"1"
            assert not upload.started.is_set()

        with anyio.fail_after(5):
            first, second = await start("192.0.2.1"), await start("192.0.2.1")
            await refused("192.0.2.1")  # this client's share
            third = await start("192.0.2.2")
            await refused("192.0.2.3")  # the server's share
            assert await first.finish() == 200
            await second.feed.send({"type": "http.disconnect"})
            await second.done.wait()
            assert await (await start("192.0.2.1")).finish() == 200
            assert await (await start("192.0.2.3")).finish() == 200
            assert await third.finish() == 200
    assert stub.calls == 4


async def test_the_cutoff_is_when_the_request_arrived_not_when_its_body_did() -> None:
    stub = Stub()
    app = _app(stub, Admission(rpm=60))
    async with app.router.lifespan_context(app), anyio.create_task_group() as group:
        upload = Upload(app)
        group.start_soon(upload.run)
        await upload.started.wait()
        started = datetime.now(UTC)
        await anyio.sleep(0.05)
        assert await upload.finish() == 200
    assert stub.arrived <= started


async def test_a_client_that_stops_reading_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "_MAX_OPEN_PER_IP", 2)
    app = _app(Stub(), Admission(rpm=60, timeout=0.2))

    class Unread(Upload):
        async def _send(self, message: Any) -> None:
            await super()._send(message)
            await anyio.sleep_forever()

    async with app.router.lifespan_context(app):
        for _ in range(3):  # each one gives its place back
            upload = Unread(app)
            await upload.feed.send({"type": "http.request", "body": BODY, "more_body": False})
            with anyio.fail_after(2):
                await upload.run()
            assert upload.status == 200


async def test_a_request_body_has_a_size_limit() -> None:
    app = _app(Stub(), Admission(rpm=60))
    quotes = [{"span_id": "x" * 36, "quote": "\U0001f600" * 1000}] * 10
    arguments = {"claim": "\U0001f600" * 2000, "citations": quotes}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app)) as http,
    ):
        headers = {k.decode(): v.decode() for k, v in HEADERS}
        largest = json.dumps(request | {"params": CALL | {"arguments": arguments}})
        assert (await http.post(URL, headers=headers, content=largest)).status_code == 200
        padded = largest.ljust(transport._MAX_BODY_BYTES + 1)
        assert (await http.post(URL, headers=headers, content=padded)).status_code == 413
