"""Authenticated Linear access; credentials and upstream endpoints stay inside the sidecar."""

import asyncio
import json
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import jsonschema
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from referencing import Registry
from referencing.exceptions import NoSuchResource

from src.security import Redactor

LOG = logging.getLogger("linear_mcp")
GRAPHQL_URL = "https://api.linear.app/graphql"
MCP_URL = "https://mcp.linear.app/mcp"
MAX_BYTES = 16 * 1024 * 1024
TIMEOUT = 30
TOOL_CACHE_SECONDS = 300
BACKOFF_MIN_SECONDS = 10
BACKOFF_MAX_SECONDS = 900
PAGE_INFO = "pageInfo { hasNextPage endCursor }"
ASSIGNED_STATE_TYPES = ("triage", "backlog", "unstarted", "started", "completed", "canceled")
COMPLETION_SCHEMA = {
    "type": "object",
    "properties": {"execution_status": {"const": "completed"}, "result_omitted": {"const": True}},
    "required": ["execution_status", "result_omitted"],
}


class ServiceError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details


class RateLimitGate:
    """Refuse requests to one Linear endpoint while it is rate limiting this key.

    The first 429 pauses requests for the Retry-After period, or 10 seconds without one. If the
    first request after a pause is limited again, the pause doubles up to 15 minutes. Any
    successful request resets the sequence.
    """

    def __init__(self, name: str, clock=time.monotonic):
        self.name = name
        self.clock = clock
        self.blocked_until = 0.0
        self.failures = 0

    def remaining(self) -> int:
        return max(0, math.ceil(self.blocked_until - self.clock()))

    def error(self, seconds: int) -> ServiceError:
        return ServiceError(
            "RATE_LIMITED",
            "Linear rate limit reached; retry after backoff.",
            retry_after_seconds=seconds,
        )

    def check(self) -> None:
        if seconds := self.remaining():
            raise self.error(seconds)

    def trip(self, retry_after: str | None = None) -> ServiceError:
        now = self.clock()
        if now < self.blocked_until:
            # A response to a request sent before the current pause began.
            return self.error(self.remaining())
        if retry_after and retry_after.strip().isdigit():
            seconds = int(retry_after)
        else:
            seconds = BACKOFF_MIN_SECONDS * 2 ** min(self.failures, 10)
        seconds = max(1, min(seconds, BACKOFF_MAX_SECONDS))
        self.failures += 1
        self.blocked_until = now + seconds
        LOG.warning("%s rate limited; pausing requests for %d seconds", self.name, seconds)
        return self.error(seconds)

    def succeed(self) -> None:
        self.failures = 0


def deny_remote_schema(uri: str):
    raise NoSuchResource(ref=uri)


def inspect_tool_schema(schema: dict) -> None:
    pending: list[object] = [schema]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "$id" or (
                    key in {"$ref", "$dynamicRef"}
                    and (not isinstance(child, str) or not child.startswith("#"))
                ):
                    raise ServiceError(
                        "UPSTREAM_UNAVAILABLE",
                        "Upstream tool schema is unavailable; no operation was started.",
                    )
                pending.append(child)
        elif isinstance(value, list):
            pending.extend(value)


def validate_tool_arguments(arguments: dict, schema: dict) -> None:
    inspect_tool_schema(schema)
    validator_type = jsonschema.validators.validator_for(
        schema, default=jsonschema.Draft202012Validator
    )
    validator_type.check_schema(schema)
    validator_type(schema, registry=Registry(retrieve=deny_remote_schema)).validate(arguments)


def completion_output_schema(schema: dict) -> dict:
    # Wrapping changes JSON pointer locations within the same schema document.
    def relocate(value: object) -> object:
        if isinstance(value, list):
            return [relocate(item) for item in value]
        if isinstance(value, dict):
            relocated = {}
            for key, child in value.items():
                if (
                    key in {"$ref", "$dynamicRef"}
                    and isinstance(child, str)
                    and (child == "#" or child.startswith("#/"))
                ):
                    child = "#/anyOf/0" + child[1:]
                relocated[key] = relocate(child)
            return relocated
        return value

    return {"type": "object", "anyOf": [relocate(schema), COMPLETION_SCHEMA]}


@dataclass(frozen=True)
class Settings:
    api_key: str = field(repr=False)
    workspace_id: str = ""

    @classmethod
    def from_env(cls):
        return cls(
            os.environ.get("LINEAR_API_KEY", "").strip(),
            os.environ.get("LINEAR_WORKSPACE_ID", "").strip(),
        )


def result(value, error=False):
    return CallToolResult(
        isError=error,
        content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structuredContent=value,
    )


def helper_tools():
    inspection = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    page = {
        "type": "object",
        "properties": {
            "first": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            "after": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    }
    inbox = json.loads(json.dumps(page))
    inbox["properties"]["since"] = {"type": ["string", "null"]}
    assigned = json.loads(json.dumps(page))
    assigned["properties"]["state_type"] = {
        "type": ["string", "null"],
        "enum": [*ASSIGNED_STATE_TYPES, None],
        "default": "started",
        "description": "Optional Linear workflow state type filter (defaults to 'started'). Pass null to include assigned issues across all state types.",
    }
    return [
        Tool(
            name="linear_identity",
            description="Read the authenticated user and workspace for this API key. Always available, including before LINEAR_WORKSPACE_ID is set; all other tools require a matching LINEAR_WORKSPACE_ID.",
            inputSchema=empty,
            annotations=inspection,
        ),
        Tool(
            name="linear_inbox",
            description="Read one page of the verified user's Inbox notifications, including read and unread entries, without modifying read or snooze state. Optional since filters updatedAt inclusively using a timezone-aware ISO-8601 timestamp. Pass pageInfo.endCursor as after to read the next page.",
            inputSchema=inbox,
            annotations=inspection,
        ),
        Tool(
            name="linear_assigned_issues",
            description="Read one page of the verified user's assigned issues. Optional state_type filters Linear's workflow state type and defaults to 'started'; pass null to include all state types, or choose triage, backlog, unstarted, started, completed or canceled. Started issues include status_entered_at timestamps showing when each issue entered its current state; non-started issues return status_entered_at as null. Pass pageInfo.endCursor as after to read the next page.",
            inputSchema=assigned,
            annotations=inspection,
        ),
        Tool(
            name="linear_capabilities",
            description="Verify workspace identity, official Linear hosted MCP discovery, Inbox access and assigned-issue access using read-only probes. Reports any missing permissions or discovery gaps explicitly.",
            inputSchema=empty,
            annotations=inspection,
        ),
    ]


class Linear:
    def __init__(
        self, settings: Settings, client: httpx.AsyncClient, upstream=None, clock=time.monotonic
    ):
        self.settings = settings
        self.client = client
        self.redactor = Redactor(settings.api_key)
        self.upstream = upstream or self.connect_upstream
        self.capacity = asyncio.Semaphore(4)
        self.clock = clock
        self.graphql_gate = RateLimitGate("Linear GraphQL API", clock)
        self.mcp_gate = RateLimitGate("Linear hosted MCP", clock)
        self.tools_cache: tuple[float, list[Tool]] | None = None
        self.discovery = asyncio.Lock()

    def require_key(self):
        if not self.settings.api_key:
            raise ServiceError("AUTH_NOT_CONFIGURED", "Set this sidecar's LINEAR_API_KEY.")

    async def graphql(self, query: str, variables: dict | None = None):
        self.require_key()
        self.graphql_gate.check()
        # Personal API keys use the raw key here; hosted MCP uses Bearer below.
        async with self.client.stream(
            "POST",
            GRAPHQL_URL,
            headers={"Authorization": self.settings.api_key},
            json={"query": query, "variables": variables or {}},
        ) as response:
            if response.status_code in {401, 403}:
                raise ServiceError(
                    "ACCESS_DENIED",
                    "Linear rejected this installation's credential or permissions.",
                )
            retry_after = response.headers.get("retry-after")
            if response.status_code == 429:
                raise self.graphql_gate.trip(retry_after)
            if response.status_code != 200:
                raise ServiceError(
                    "UPSTREAM_ERROR", "Linear API request failed.", http_status=response.status_code
                )
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise ServiceError(
                        "RESPONSE_LIMIT",
                        "API page exceeds 16 MiB; retry with a smaller first value.",
                    )
        payload = json.loads(body)
        if payload.get("errors"):
            codes = {
                str(item.get("extensions", {}).get("code", "GRAPHQL_ERROR"))
                for item in payload["errors"]
            }
            if "RATELIMITED" in codes:
                raise self.graphql_gate.trip(retry_after)
            raise ServiceError(
                "GRAPHQL_ERROR",
                "Linear returned GraphQL errors; this read is incomplete.",
                upstream_codes=sorted(codes),
                upstream_messages=[
                    self.redactor.text(str(item.get("message", "GraphQL error")))[:1000]
                    for item in payload["errors"][:10]
                ],
            )
        if not isinstance(payload.get("data"), dict):
            raise ServiceError("UPSTREAM_ERROR", "Linear returned no query data.")
        self.graphql_gate.succeed()
        return payload["data"]

    async def identity(self, require_expected=True):
        data = await self.graphql("query { viewer { id name } organization { id name urlKey } }")
        identity = {"user": data["viewer"], "workspace": data["organization"]}
        if require_expected and not self.settings.workspace_id:
            raise ServiceError(
                "IDENTITY_NOT_CONFIGURED",
                "Inspect linear_identity, then configure LINEAR_WORKSPACE_ID before using account tools.",
            )
        if self.settings.workspace_id and identity["workspace"]["id"] != self.settings.workspace_id:
            raise ServiceError(
                "IDENTITY_MISMATCH",
                "Credential does not match this installation's configured workspace. No fallback attempted.",
            )
        return identity

    async def note_upstream_status(self, response: httpx.Response):
        # The MCP client library only logs a 429 and closes the session, so record it here.
        if response.status_code == 429:
            self.mcp_gate.trip(response.headers.get("retry-after"))

    @asynccontextmanager
    async def open_upstream(self):
        """Open a hosted MCP session unless Linear is currently limiting this key."""
        self.mcp_gate.check()
        try:
            async with self.upstream() as session:
                self.mcp_gate.succeed()
                yield session
        except ServiceError:
            raise
        except Exception:
            if seconds := self.mcp_gate.remaining():
                raise self.mcp_gate.error(seconds) from None
            raise

    @asynccontextmanager
    async def connect_upstream(self):
        self.require_key()

        async with (
            httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self.settings.api_key}"},
                timeout=TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                event_hooks={"response": [self.note_upstream_status]},
            ) as client,
            streamable_http_client(MCP_URL, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session

    def cached_tools(self, stale: bool = False) -> list[Tool] | None:
        if self.tools_cache is None:
            return None
        fetched, tools = self.tools_cache
        if stale or self.clock() - fetched < TOOL_CACHE_SECONDS:
            return tools
        return None

    async def upstream_tools(self, session, refresh: bool = False):
        if not refresh and (cached := self.cached_tools()) is not None:
            return cached
        tools = []
        cursor = None
        for _ in range(100):
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                inspect_tool_schema(tool.inputSchema)
                if tool.outputSchema is not None:
                    inspect_tool_schema(tool.outputSchema)
            tools.extend(page.tools)
            if not page.nextCursor:
                break
            if cursor == page.nextCursor:
                raise ServiceError("UPSTREAM_ERROR", "Upstream tool discovery repeated its cursor.")
            cursor = page.nextCursor
        else:
            raise ServiceError(
                "RESPONSE_LIMIT", "Upstream tool discovery exceeded its page budget."
            )
        names = [tool.name for tool in tools]
        if len(set(names)) != len(names) or set(names) & {tool.name for tool in helper_tools()}:
            raise ServiceError(
                "CAPABILITY_CHANGED",
                "Upstream tool names conflict with local helpers or each other.",
            )
        # Preserve local schema references when adding the bounded completion alternative.
        exposed = []
        for tool in tools:
            if tool.outputSchema:
                tool = tool.model_copy(
                    update={"outputSchema": completion_output_schema(tool.outputSchema)}
                )
            exposed.append(tool)
        self.tools_cache = (self.clock(), exposed)
        return exposed

    async def list_tools(self):
        helpers = helper_tools()
        if not all((self.settings.api_key, self.settings.workspace_id)):
            return helpers
        try:
            async with asyncio.timeout(TIMEOUT), self.capacity:
                await self.identity()
        except ServiceError as error:
            if error.code == "RATE_LIMITED":
                # The workspace was verified when these tools were discovered.
                return helpers + (self.cached_tools(stale=True) or [])
            # Keep bootstrap/diagnostic tools discoverable during auth outages.
            return helpers
        except Exception:
            return helpers
        try:
            async with self.discovery:
                tools = self.cached_tools()
                if tools is None:
                    async with (
                        asyncio.timeout(TIMEOUT),
                        self.capacity,
                        self.open_upstream() as session,
                    ):
                        tools = await self.upstream_tools(session)
        except Exception:
            # Keep the last discovered catalogue stable through upstream outages and backoff.
            tools = self.cached_tools(stale=True) or []
        return helpers + tools

    async def inbox(self, user_id: str, first=50, after=None, since=None):
        if since is not None:
            stamp = datetime.fromisoformat(since.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ServiceError("INVALID_ARGUMENT", "since must include a timezone.")
        query = (
            """query Inbox($first:Int!, $after:String, $filter:NotificationFilter) {
          notifications(first:$first, after:$after, filter:$filter, orderBy:createdAt) {
            nodes { id type createdAt updatedAt readAt snoozedUntilAt title subtitle url
              user { id } actor { name }
              ... on IssueNotification { issue { id identifier title url } comment { body } }
            }
        """
            + PAGE_INFO
            + " } }"
        )
        data = await self.graphql(
            query,
            {
                "first": first,
                "after": after,
                "filter": {"updatedAt": {"gte": since}} if since else None,
            },
        )
        notifications = data["notifications"]
        if any(item["user"]["id"] != user_id for item in notifications["nodes"]):
            raise ServiceError("IDENTITY_MISMATCH", "Inbox returned a different recipient.")
        return notifications

    async def assigned_issues(
        self, user_id: str, first=50, after=None, state_type: str | None = "started"
    ):
        if state_type is not None and state_type not in ASSIGNED_STATE_TYPES:
            raise ServiceError(
                "INVALID_ARGUMENT",
                "state_type must be null or one of triage, backlog, unstarted, started, completed or canceled.",
            )
        query = (
            """query Assigned($first:Int!, $after:String, $user:String!, $filter:IssueFilter) {
          user(id:$user) { assignedIssues(first:$first, after:$after, filter:$filter) {
            nodes { id identifier title url assignee { id } state { id name type }
              stateHistory(first:1) { nodes { id startedAt endedAt stateId } pageInfo { hasNextPage endCursor } }
            }
        """
            + PAGE_INFO
            + " } } }"
        )
        issue_filter = {"state": {"type": {"eq": state_type}}} if state_type is not None else None
        data = await self.graphql(
            query, {"first": first, "after": after, "user": user_id, "filter": issue_filter}
        )
        issues = data["user"]["assignedIssues"]
        for issue in issues["nodes"]:
            if issue["assignee"] is None or issue["assignee"]["id"] != user_id:
                raise ServiceError(
                    "IDENTITY_MISMATCH", "Assigned issue returned a different assignee."
                )
            history = issue.pop("stateHistory")
            issue["status_entered_at"] = None
            if issue["state"]["type"] != "started":
                continue
            seen = set()
            for _ in range(100):
                current = [
                    span
                    for span in history["nodes"]
                    if span["endedAt"] is None and span["stateId"] == issue["state"]["id"]
                ]
                if len(current) == 1:
                    issue["status_entered_at"] = current[0]["startedAt"]
                    break
                cursor = history["pageInfo"]["endCursor"]
                if (
                    current
                    or not history["pageInfo"]["hasNextPage"]
                    or not cursor
                    or cursor in seen
                ):
                    raise ServiceError(
                        "STATUS_HISTORY_UNAVAILABLE",
                        "Cannot establish when an in-progress issue entered its current state.",
                    )
                seen.add(cursor)
                page = await self.graphql(
                    "query StateHistory($id:String!, $after:String!) { issue(id:$id) { stateHistory(first:100, after:$after) { nodes { id startedAt endedAt stateId } "
                    + PAGE_INFO
                    + " } } }",
                    {"id": issue["id"], "after": cursor},
                )
                history = page["issue"]["stateHistory"]
            else:
                raise ServiceError(
                    "RESPONSE_LIMIT",
                    "Issue state history exceeds the read budget; cannot establish status_entered_at.",
                )
        return issues

    async def call(self, name: str, arguments: dict):
        mutation = False
        try:
            async with asyncio.timeout(TIMEOUT), self.capacity:
                helpers = {tool.name: tool for tool in helper_tools()}
                if name in helpers:
                    validate_tool_arguments(arguments, helpers[name].inputSchema)
                if name == "linear_identity":
                    response = result(await self.identity(False))
                else:
                    identity = await self.identity()
                    if name in {"linear_inbox", "linear_assigned_issues"}:
                        page = await (
                            self.inbox(identity["user"]["id"], **arguments)
                            if name == "linear_inbox"
                            else self.assigned_issues(identity["user"]["id"], **arguments)
                        )
                        response = result({"identity": identity, **page})
                    else:
                        async with self.open_upstream() as session:
                            discovered = self.cached_tools() is None
                            refresh = name == "linear_capabilities"
                            tools = await self.upstream_tools(session, refresh=refresh)
                            discovered = discovered or refresh
                            if name == "linear_capabilities":
                                await self.inbox(identity["user"]["id"], first=1)
                                await self.assigned_issues(identity["user"]["id"], first=1)
                                response = result(
                                    {
                                        "identity": identity,
                                        "inbox": True,
                                        "assigned_issues": True,
                                        "tools": [tool.name for tool in tools],
                                    }
                                )
                            else:
                                selected = next((tool for tool in tools if tool.name == name), None)
                                if selected is None and not discovered:
                                    # The cached catalogue may predate this tool.
                                    tools = await self.upstream_tools(session, refresh=True)
                                    selected = next(
                                        (tool for tool in tools if tool.name == name), None
                                    )
                                if selected is None:
                                    raise ServiceError(
                                        "UNKNOWN_TOOL",
                                        "Rediscover this installation's tools before retrying.",
                                    )
                                validate_tool_arguments(arguments, selected.inputSchema)
                                mutation = not (
                                    selected.annotations
                                    and selected.annotations.readOnlyHint is True
                                )
                                # One attempt only. A transport failure after this point may mean a write completed.
                                response = await session.call_tool(name, arguments)
            safe = self.redactor.data(
                response.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
            if len(self.redactor.encode(safe)) > MAX_BYTES:
                if mutation and not response.isError:
                    data = safe.get("structuredContent") or {}
                    references = {
                        key: data[key]
                        for key in ("id", "url", "identifier")
                        if isinstance(data.get(key), str) and len(data[key]) < 1000
                    }
                    return result(
                        {
                            "tool": name,
                            "execution_status": "completed",
                            "references": references,
                            "result_omitted": True,
                            "message": "Linear acknowledged the write, but its result exceeds 16 MiB. Do not repeat it; inspect the affected item with a bounded read.",
                        }
                    )
                raise ServiceError(
                    "RESPONSE_LIMIT",
                    "Tool response exceeds 16 MiB. Request smaller pages. If this was a write, reconcile it through a read before another attempt.",
                    execution_status="uncertain" if mutation else "read_only",
                )
            return CallToolResult.model_validate(safe)
        except ServiceError as error:
            details = {"code": error.code, "message": str(error), **error.details}
        except (jsonschema.ValidationError, ValueError, TypeError):
            details = {
                "code": "INVALID_ARGUMENT",
                "message": "Invalid tool arguments or timestamp; inspect the tool schema.",
            }
        except (httpx.HTTPError, TimeoutError):
            details = {
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "Linear request failed or timed out. No operation was replayed.",
            }
        except Exception:
            details = {
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "Linear transport or response failed. No operation was replayed.",
            }
        details["execution_status"] = (
            "uncertain; reconcile before another write" if mutation else "no_write_started"
        )
        return result(self.redactor.data({"error": details}), True)
