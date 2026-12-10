import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp.types import Tool, ToolAnnotations

from server import parse_port
from src.linear import Linear, Settings
from src.security import Redactor, configure_logging

IDENTITY = {
    "viewer": {"id": "user", "name": "Operator"},
    "organization": {"id": "workspace", "name": "Example", "urlKey": "example"},
}
PAGE = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}


def client(handler, settings=None, upstream=None):
    async def respond(request):
        assert request.url.host == "api.linear.app"
        assert request.headers["Authorization"] == "private-key"
        return handler(json.loads(request.content))

    return Linear(
        settings or Settings("private-key", "workspace"),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        upstream,
    )


def api(data):
    return httpx.Response(200, json={"data": data})


@pytest.mark.parametrize(
    "raw,expected", [("8000", 8000), (" 7014 ", 7014), ("1", 1), ("65535", 65535)]
)
def test_parse_port_accepts_valid_ports(raw, expected):
    assert parse_port(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "65536", "-1", "abc", "8000.0"])
def test_parse_port_rejects_invalid_ports(raw):
    with pytest.raises(ValueError, match="PORT"):
        parse_port(raw)


async def test_explicit_identity_and_no_fallback(monkeypatch):
    monkeypatch.setenv("LINEAR_API_KEY", "ambient-key")
    missing = client(lambda _: pytest.fail("No HTTP call without configured key"), Settings(""))
    response = await missing.call("linear_identity", {})
    assert response.structuredContent["error"]["code"] == "AUTH_NOT_CONFIGURED"
    mismatch = client(lambda _: api(IDENTITY), Settings("private-key", "other-workspace"))
    response = await mismatch.call("linear_inbox", {})
    assert response.structuredContent["error"]["code"] == "IDENTITY_MISMATCH"
    bootstrap = client(lambda _: api(IDENTITY), Settings("private-key"))
    assert not (await bootstrap.call("linear_identity", {})).isError
    assert (await bootstrap.call("linear_inbox", {})).structuredContent["error"][
        "code"
    ] == "IDENTITY_NOT_CONFIGURED"


async def test_inbox_pagination_and_read_state():
    calls = []

    def handler(body):
        calls.append(body)
        if "notifications(" not in body["query"]:
            return api(IDENTITY)
        return api(
            {
                "notifications": {
                    "nodes": [
                        {
                            "id": "n",
                            "user": {"id": "user"},
                            "readAt": "2026-01-01T00:00:00Z",
                            "subtitle": "private-key",
                        }
                    ],
                    "pageInfo": {"hasNextPage": True, "endCursor": "cursor-token"},
                }
            }
        )

    service = client(handler)
    response = await service.call(
        "linear_inbox", {"first": 100, "after": "opaque-cursor", "since": "2026-01-01T00:00:00Z"}
    )
    assert not response.isError
    assert response.structuredContent["pageInfo"]["endCursor"] == "cursor-token"
    assert response.structuredContent["nodes"][0]["subtitle"] == "[REDACTED]"
    assert calls[-1]["variables"]["after"] == "opaque-cursor"
    assert calls[-1]["variables"]["filter"] == {"updatedAt": {"gte": "2026-01-01T00:00:00Z"}}
    assert "readAt" not in calls[-1]["variables"]["filter"]
    assert all("mutation" not in call["query"] for call in calls)
    for args in ({"first": 101}, {"since": "2026-01-01"}, {"unknown": True}):
        assert (await service.call("linear_inbox", args)).isError


@pytest.mark.parametrize("user_id", ["user", "another-user-in-the-same-workspace"])
async def test_workspace_guard_derives_query_user_from_the_key(user_id):
    identity = json.loads(json.dumps(IDENTITY))
    identity["viewer"]["id"] = user_id
    recipient = user_id
    calls = []

    def handler(body):
        calls.append(body)
        if "notifications(" in body["query"]:
            return api(
                {"notifications": {**PAGE, "nodes": [{"id": "n", "user": {"id": recipient}}]}}
            )
        if "query Assigned" in body["query"]:
            return api({"user": {"assignedIssues": PAGE}})
        return api(identity)

    service = client(handler)
    inbox = await service.call("linear_inbox", {})
    assert not inbox.isError and inbox.structuredContent["identity"]["user"]["id"] == user_id
    assert not (await service.call("linear_assigned_issues", {})).isError
    assert calls[-1]["variables"]["user"] == user_id
    recipient = "a-different-recipient"
    mismatch = await service.call("linear_inbox", {})
    assert mismatch.structuredContent["error"]["code"] == "IDENTITY_MISMATCH"
    assert (await service.call("linear_inbox", {"user_id": "injected-user"})).isError


async def test_api_denials_and_graphql_partial_failure():
    for payload, expected in (
        (httpx.Response(403), "ACCESS_DENIED"),
        (httpx.Response(429), "RATE_LIMITED"),
        (
            httpx.Response(
                200, json={"data": IDENTITY, "errors": [{"extensions": {"code": "RATELIMITED"}}]}
            ),
            "RATE_LIMITED",
        ),
    ):
        response = await client(lambda _, response=payload: response).call("linear_identity", {})
        assert response.structuredContent["error"]["code"] == expected


async def test_current_state_history_paginates_without_inferring_age():
    issue = {
        "id": "i",
        "assignee": {"id": "user"},
        "state": {"id": "started", "type": "started"},
        "stateHistory": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "next"}},
    }

    def handler(body):
        if "query Assigned" in body["query"]:
            return api(
                {"user": {"assignedIssues": {**PAGE, "nodes": [json.loads(json.dumps(issue))]}}}
            )
        if "query StateHistory" in body["query"]:
            return api(
                {
                    "issue": {
                        "stateHistory": {
                            **PAGE,
                            "nodes": [
                                {
                                    "stateId": "started",
                                    "endedAt": None,
                                    "startedAt": "2026-01-01T00:00:00Z",
                                }
                            ],
                        }
                    }
                }
            )
        return api(IDENTITY)

    response = await client(handler).call("linear_assigned_issues", {})
    assert response.structuredContent["nodes"][0]["status_entered_at"] == "2026-01-01T00:00:00Z"
    issue["stateHistory"]["pageInfo"]["hasNextPage"] = False
    assert (await client(handler).call("linear_assigned_issues", {})).structuredContent["error"][
        "code"
    ] == "STATUS_HISTORY_UNAVAILABLE"


async def test_preserves_official_tools_and_never_replays_uncertain_write():
    calls = []
    tool = Tool(
        name="save_issue",
        description="Official schema",
        inputSchema={
            "type": "object",
            "required": ["title"],
            "properties": {"title": {"type": "string"}},
        },
        annotations=ToolAnnotations(readOnlyHint=False),
    )

    class Session:
        async def list_tools(self, cursor=None):
            from mcp.types import ListToolsResult

            return ListToolsResult(tools=[tool])

        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            raise TimeoutError("private-key")

    @asynccontextmanager
    async def upstream():
        yield Session()

    service = client(lambda _: api(IDENTITY), upstream=upstream)
    assert (await service.list_tools())[-1] == tool
    response = await service.call("save_issue", {"title": "Investigate"})
    assert len(calls) == 1
    assert "uncertain" in response.structuredContent["error"]["execution_status"]
    assert "private-key" not in response.model_dump_json()
    assert (await service.call("save_issue", {})).isError
    assert len(calls) == 1


async def test_two_services_concurrently_keep_identity_separate():
    async def invoke(workspace):
        identity = json.loads(json.dumps(IDENTITY))
        identity["organization"]["id"] = workspace
        service = client(lambda _: api(identity), Settings("private-key", workspace))
        return (await service.call("linear_identity", {})).structuredContent

    responses = await asyncio.gather(invoke("one"), invoke("two"))
    assert [response["workspace"]["id"] for response in responses] == ["one", "two"]


async def test_oversized_acknowledged_write_is_not_reported_as_failed(monkeypatch):
    from mcp.types import ListToolsResult

    from src import linear

    tool = Tool(
        name="save_issue",
        inputSchema={"type": "object"},
        outputSchema={
            "type": "object",
            "$defs": {"Identifier": {"type": "string"}},
            "properties": {"id": {"$ref": "#/$defs/Identifier"}},
            "required": ["id"],
        },
        annotations=ToolAnnotations(readOnlyHint=False),
    )
    calls = []

    class Session:
        async def list_tools(self, cursor=None):
            return ListToolsResult(tools=[tool])

        async def call_tool(self, name, arguments):
            calls.append(name)
            return linear.result({"id": "created-issue", "body": "x" * 10000})

    @asynccontextmanager
    async def upstream():
        yield Session()

    monkeypatch.setattr(linear, "MAX_BYTES", 500)
    service = client(lambda _: api(IDENTITY), upstream=upstream)
    schema = (await service.list_tools())[-1].outputSchema
    response = await service.call("save_issue", {})
    assert not response.isError
    assert response.structuredContent["execution_status"] == "completed"
    assert response.structuredContent["references"]["id"] == "created-issue"
    assert calls == ["save_issue"]
    import jsonschema

    jsonschema.validate(response.structuredContent, schema)
    jsonschema.validate({"id": "created-issue"}, schema)


def test_credential_fields_values_and_logging(capsys):
    redactor = Redactor("private-key")
    assert redactor.data(
        {"authorization": "secret", "cursor": "page-token", "body": "private-key"}
    ) == {"authorization": "[REDACTED]", "cursor": "page-token", "body": "[REDACTED]"}
    assert redactor.text('{"access_token": "unknown-secret", "cursor": "page-token"}') == (
        '{"access_token": "[REDACTED]", "cursor": "page-token"}'
    )
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    try:
        configure_logging(redactor)
        logging.warning("Failed: %s", "private-key")
        assert "private-key" not in capsys.readouterr().out
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
