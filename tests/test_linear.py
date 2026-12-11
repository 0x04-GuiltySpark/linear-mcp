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


async def test_assigned_issues_state_type_filter_defaults_to_started_and_supports_all_states():
    seen_filters = []
    backlog_issue = {
        "id": "i-backlog",
        "assignee": {"id": "user"},
        "state": {"id": "state-backlog", "name": "Backlog", "type": "backlog"},
        "stateHistory": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }

    def handler(body):
        if "query Assigned" in body["query"]:
            seen_filters.append(body["variables"]["filter"])
            return api(
                {
                    "user": {
                        "assignedIssues": {
                            **PAGE,
                            "nodes": [json.loads(json.dumps(backlog_issue))],
                        }
                    }
                }
            )
        return api(IDENTITY)

    service = client(handler)
    # Default filters to started (backlog issue still skips started-only history check cleanly).
    default_res = await service.call("linear_assigned_issues", {})
    assert not default_res.isError
    assert seen_filters[-1] == {"state": {"type": {"eq": "started"}}}
    assert default_res.structuredContent["nodes"][0]["status_entered_at"] is None

    # Explicit state_type filters to the requested Linear workflow state type.
    backlog_res = await service.call("linear_assigned_issues", {"state_type": "backlog"})
    assert not backlog_res.isError
    assert seen_filters[-1] == {"state": {"type": {"eq": "backlog"}}}
    assert backlog_res.structuredContent["nodes"][0]["status_entered_at"] is None

    # Passing null clears the state filter to return all workflow state types.
    all_res = await service.call("linear_assigned_issues", {"state_type": None})
    assert not all_res.isError
    assert seen_filters[-1] is None

    # Invalid state_type is rejected before contacting Linear.
    invalid = await service.call("linear_assigned_issues", {"state_type": "unknown"})
    assert invalid.isError
    assert invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
    assert len(seen_filters) == 3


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


@pytest.mark.parametrize("schema_field", ["inputSchema", "outputSchema"])
@pytest.mark.parametrize(
    "schema_keyword, reference",
    [
        ("$id", "#local"),
        ("$id", "https://private-key.invalid/schema"),
        ("$ref", "https://private-key.invalid/schema"),
        ("$ref", "file:///private-key/schema.json"),
        ("$ref", "relative-private-key.json"),
        ("$dynamicRef", "https://private-key.invalid/schema#anchor"),
        ("$dynamicRef", "file:///private-key/schema.json#anchor"),
    ],
)
async def test_hosted_schema_rejected_before_forwarding_or_external_access(
    monkeypatch, schema_field, schema_keyword, reference
):
    from pathlib import Path

    from mcp.types import ListToolsResult

    external_access = []
    forwarded = []

    def forbidden_external_access(*args, **kwargs):
        external_access.append(True)
        raise AssertionError("Tool schemas must not read files or contact another origin")

    monkeypatch.setattr("urllib.request.urlopen", forbidden_external_access)
    monkeypatch.setattr("socket.create_connection", forbidden_external_access)
    monkeypatch.setattr("socket.getaddrinfo", forbidden_external_access)
    monkeypatch.setattr(Path, "open", forbidden_external_access)
    monkeypatch.setattr("builtins.open", forbidden_external_access)
    tool = Tool(
        name="hosted_tool",
        inputSchema={"type": "object"},
        outputSchema={"type": "object"},
        annotations=ToolAnnotations(readOnlyHint=False),
    ).model_copy(
        update={
            schema_field: {
                "type": "object",
                "$defs": {"unused": {"allOf": [{schema_keyword: reference}]}},
            }
        }
    )

    class Session:
        async def list_tools(self, cursor=None):
            return ListToolsResult(tools=[tool])

        async def call_tool(self, name, arguments):
            forwarded.append(name)
            raise AssertionError("An unsafe schema reached the hosted operation")

    @asynccontextmanager
    async def upstream():
        yield Session()

    service = client(lambda _: api(IDENTITY), upstream=upstream)
    try:
        assert "hosted_tool" not in {tool.name for tool in await service.list_tools()}
        response = await service.call("hosted_tool", {})
        error = response.structuredContent["error"]
        assert response.isError and error["code"] == "UPSTREAM_UNAVAILABLE"
        assert error["execution_status"] == "no_write_started"
        assert reference not in response.model_dump_json()
        assert "private-key" not in response.model_dump_json()
        assert not external_access and not forwarded
    finally:
        await service.client.aclose()


async def test_document_refs_validate_inputs_and_wrapped_outputs_without_retrieval(monkeypatch):
    import jsonschema
    from mcp.types import ListToolsResult

    from src.linear import result, validate_tool_arguments

    forwarded = []

    def forbidden_retrieval(*args, **kwargs):
        pytest.fail("A document reference attempted external retrieval")

    monkeypatch.setattr("urllib.request.urlopen", forbidden_retrieval)
    monkeypatch.setattr("socket.create_connection", forbidden_retrieval)
    input_schema = {
        "type": "object",
        "$defs": {"Title": {"type": "string", "minLength": 1}},
        "properties": {"title": {"$ref": "#/$defs/Title"}},
        "required": ["title"],
    }
    output_schema = {
        "type": "object",
        "$defs": {"Id": {"$anchor": "Id", "type": "string"}},
        "properties": {
            "id": {"$ref": "#/$defs/Id"},
            "title": {"$ref": "#/properties/id"},
            "alias": {"$ref": "#Id"},
        },
        "required": ["id", "title", "alias"],
    }
    tool = Tool(
        name="hosted_tool",
        inputSchema=input_schema,
        outputSchema=output_schema,
        annotations=ToolAnnotations(readOnlyHint=True),
    )

    class Session:
        async def list_tools(self, cursor=None):
            return ListToolsResult(tools=[tool])

        async def call_tool(self, name, arguments):
            forwarded.append(arguments)
            return result({"id": "item", "title": arguments["title"], "alias": "item"})

    @asynccontextmanager
    async def upstream():
        yield Session()

    service = client(lambda _: api(IDENTITY), upstream=upstream)
    try:
        exposed = next(tool for tool in await service.list_tools() if tool.name == "hosted_tool")
        response = await service.call("hosted_tool", {"title": "Investigate"})
        assert not response.isError
        validate_tool_arguments(response.structuredContent, exposed.outputSchema)
        validate_tool_arguments(
            {"execution_status": "completed", "result_omitted": True}, exposed.outputSchema
        )
        with pytest.raises(jsonschema.ValidationError):
            validate_tool_arguments({"id": 4, "title": "a", "alias": "b"}, exposed.outputSchema)
        invalid = await service.call("hosted_tool", {"title": 4})
        assert invalid.isError
        assert invalid.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
        assert forwarded == [{"title": "Investigate"}]
    finally:
        await service.client.aclose()
