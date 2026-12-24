import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from src import linear
from src.linear import BACKOFF_MAX_SECONDS, TOOL_CACHE_SECONDS, Linear, RateLimitGate, Settings

IDENTITY = {
    "viewer": {"id": "user", "name": "Operator"},
    "organization": {"id": "workspace", "name": "Example", "urlKey": "example"},
}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def read_tool(name):
    return Tool(
        name=name,
        inputSchema={"type": "object"},
        annotations=ToolAnnotations(readOnlyHint=True),
    )


class Upstream:
    """Hosted MCP stand-in that counts sessions and catalogue discoveries."""

    def __init__(self, *names):
        self.names = list(names)
        self.sessions = 0
        self.discoveries = 0
        self.calls = []
        self.failure = None

    @asynccontextmanager
    async def __call__(self):
        if self.failure:
            raise self.failure
        self.sessions += 1
        upstream = self

        class Session:
            async def list_tools(self, cursor=None):
                upstream.discoveries += 1
                return ListToolsResult(tools=[read_tool(name) for name in upstream.names])

            async def call_tool(self, name, arguments):
                upstream.calls.append(name)
                return linear.result({"ok": name})

        yield Session()


def service(handler=None, upstream=None, clock=None):
    graphql = handler or (lambda _: httpx.Response(200, json={"data": IDENTITY}))
    requests = []

    async def respond(request):
        requests.append(request)
        return graphql(json.loads(request.content))

    instance = Linear(
        Settings("private-key", "workspace"),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        upstream,
        clock or Clock(),
    )
    instance.requests = requests
    return instance


def error_of(response):
    assert response.isError
    return response.structuredContent["error"]


def test_pause_follows_retry_after_and_doubles_only_after_a_failed_retry():
    clock = Clock()
    gate = RateLimitGate("test", clock)
    assert gate.trip("20").details["retry_after_seconds"] == 20
    clock.now += 5
    # A response to a request sent before the pause does not extend it.
    assert gate.trip(None).details["retry_after_seconds"] == 15
    clock.now += 16
    assert gate.remaining() == 0
    assert gate.trip(None).details["retry_after_seconds"] == 20
    clock.now += 21
    assert gate.trip(None).details["retry_after_seconds"] == 40
    gate.succeed()
    clock.now += 41
    assert gate.trip(None).details["retry_after_seconds"] == 10


def test_pause_is_capped_and_ignores_unusable_retry_after():
    clock = Clock()
    gate = RateLimitGate("test", clock)
    assert gate.trip("999999").details["retry_after_seconds"] == BACKOFF_MAX_SECONDS
    for header in ("0", "soon", "Wed, 21 Oct 2026 07:28:00 GMT", ""):
        clock.now += BACKOFF_MAX_SECONDS + 1
        gate.failures = 0
        seconds = gate.trip(header).details["retry_after_seconds"]
        assert seconds == (1 if header == "0" else 10)
    for _ in range(40):
        clock.now += BACKOFF_MAX_SECONDS + 1
        seconds = gate.trip(None).details["retry_after_seconds"]
    assert seconds == BACKOFF_MAX_SECONDS


async def test_graphql_rate_limit_pauses_requests_without_calling_linear():
    clock = Clock()
    responses = [
        httpx.Response(429, headers={"retry-after": "20"}),
        httpx.Response(200, json={"data": IDENTITY}),
    ]
    linear_service = service(lambda _: responses.pop(0), clock=clock)

    first = error_of(await linear_service.call("linear_identity", {}))
    assert first["code"] == "RATE_LIMITED" and first["retry_after_seconds"] == 20
    clock.now += 5
    paused = error_of(await linear_service.call("linear_identity", {}))
    assert paused["code"] == "RATE_LIMITED" and paused["retry_after_seconds"] == 15
    assert len(linear_service.requests) == 1
    clock.now += 16
    assert not (await linear_service.call("linear_identity", {})).isError
    assert len(linear_service.requests) == 2


async def test_graphql_rate_limit_error_code_pauses_requests():
    body = {"data": IDENTITY, "errors": [{"extensions": {"code": "RATELIMITED"}}]}
    linear_service = service(lambda _: httpx.Response(200, json=body))
    assert error_of(await linear_service.call("linear_identity", {}))["code"] == "RATE_LIMITED"
    assert error_of(await linear_service.call("linear_identity", {}))["retry_after_seconds"] > 0
    assert len(linear_service.requests) == 1


async def test_catalogue_is_discovered_once_and_reused_by_listing_and_calls():
    clock = Clock()
    upstream = Upstream("get_issue")
    linear_service = service(upstream=upstream, clock=clock)

    assert "get_issue" in {tool.name for tool in await linear_service.list_tools()}
    assert "get_issue" in {tool.name for tool in await linear_service.list_tools()}
    assert not (await linear_service.call("get_issue", {})).isError
    assert not (await linear_service.call("get_issue", {})).isError
    # One session for the cold listing, then one per call; only the first lists tools.
    assert (upstream.discoveries, upstream.sessions, upstream.calls) == (
        1,
        3,
        ["get_issue", "get_issue"],
    )

    clock.now += TOOL_CACHE_SECONDS + 1
    await linear_service.list_tools()
    assert upstream.discoveries == 2


async def test_listing_with_a_current_catalogue_makes_no_hosted_mcp_request():
    upstream = Upstream("get_issue")
    linear_service = service(upstream=upstream)
    await linear_service.list_tools()
    sessions = upstream.sessions
    await asyncio.gather(*(linear_service.list_tools() for _ in range(5)))
    assert upstream.sessions == sessions


async def test_concurrent_cold_listings_share_one_discovery():
    upstream = Upstream("get_issue")
    linear_service = service(upstream=upstream)
    await asyncio.gather(*(linear_service.list_tools() for _ in range(4)))
    assert upstream.discoveries == 1


async def test_unknown_tool_rediscovers_once_before_failing():
    upstream = Upstream("get_issue")
    linear_service = service(upstream=upstream)
    await linear_service.list_tools()

    upstream.names.append("new_tool")
    assert not (await linear_service.call("new_tool", {})).isError
    assert upstream.discoveries == 2

    missing = error_of(await linear_service.call("absent_tool", {}))
    assert missing["code"] == "UNKNOWN_TOOL"
    assert upstream.discoveries == 3


async def test_capabilities_probe_always_rediscovers():
    upstream = Upstream("get_issue")
    linear_service = service(
        lambda body: httpx.Response(
            200,
            json={
                "data": IDENTITY
                if "viewer" in body["query"]
                else {
                    "notifications": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                    "user": {
                        "assignedIssues": {
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    },
                }
            },
        ),
        upstream=upstream,
    )
    await linear_service.list_tools()
    response = await linear_service.call("linear_capabilities", {})
    assert not response.isError and response.structuredContent["tools"] == ["get_issue"]
    assert upstream.discoveries == 2


async def test_hosted_mcp_failure_pauses_requests_and_keeps_the_last_catalogue():
    clock = Clock()
    upstream = Upstream("get_issue")
    linear_service = service(upstream=upstream, clock=clock)
    await linear_service.list_tools()
    clock.now += TOOL_CACHE_SECONDS + 1

    upstream.failure = RuntimeError("private-key")
    assert "get_issue" in {tool.name for tool in await linear_service.list_tools()}

    # A 429 seen while a session was open is reported as a rate limit, not a transport failure.
    linear_service.mcp_gate.trip("30")
    sessions = upstream.sessions
    upstream.failure = None
    limited = error_of(await linear_service.call("get_issue", {}))
    assert limited["code"] == "RATE_LIMITED" and limited["execution_status"] == "no_write_started"
    assert "get_issue" in {tool.name for tool in await linear_service.list_tools()}
    assert upstream.sessions == sessions

    # GraphQL helper reads are unaffected by a hosted MCP pause.
    assert not (await linear_service.call("linear_identity", {})).isError

    clock.now += 31
    assert not (await linear_service.call("get_issue", {})).isError


async def test_rate_limit_during_a_session_is_reported_as_rate_limited():
    linear_service = service()

    @asynccontextmanager
    async def upstream():
        linear_service.mcp_gate.trip("30")
        raise RuntimeError("Connection closed")
        yield

    linear_service.upstream = upstream
    assert error_of(await linear_service.call("get_issue", {}))["code"] == "RATE_LIMITED"


async def test_listing_during_graphql_pause_keeps_discovered_tools():
    upstream = Upstream("get_issue")
    responses = [httpx.Response(200, json={"data": IDENTITY}), httpx.Response(429)]
    linear_service = service(lambda _: responses.pop(0), upstream=upstream)
    await linear_service.list_tools()
    assert "get_issue" in {tool.name for tool in await linear_service.list_tools()}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_real_hosted_mcp_429_stops_further_requests(monkeypatch):
    hits = []

    async def limited(scope, receive, send):
        if scope["type"] != "http":
            return
        hits.append(scope["method"])
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [(b"retry-after", b"30"), (b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"Too Many Requests"})

    port = free_port()
    monkeypatch.setattr(linear, "MCP_URL", f"http://127.0.0.1:{port}/mcp")
    server = uvicorn.Server(
        uvicorn.Config(limited, host="127.0.0.1", port=port, log_level="critical", lifespan="off")
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        linear_service = service()
        first = error_of(await linear_service.call("get_issue", {}))
        assert first["code"] == "RATE_LIMITED"
        assert 0 < first["retry_after_seconds"] <= 30
        requests = len(hits)
        assert requests >= 1

        assert error_of(await linear_service.call("get_issue", {}))["code"] == "RATE_LIMITED"
        assert "linear_identity" in {tool.name for tool in await linear_service.list_tools()}
        assert len(hits) == requests
    finally:
        server.should_exit = True
        await task


@pytest.fixture(autouse=True)
def quiet_client_library_errors(caplog):
    # The MCP client library logs a traceback for every limited request.
    caplog.set_level("CRITICAL", logger="mcp.client.streamable_http")
