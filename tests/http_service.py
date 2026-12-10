"""Isolated HTTP fixture; no Linear credential or external request is required."""

import sys
from contextlib import asynccontextmanager

import httpx
import uvicorn
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from server import create_app
from src.linear import Linear, Settings, result


def respond(request):
    return httpx.Response(
        200,
        json={
            "data": {
                "viewer": {"id": "user", "name": "Operator"},
                "organization": {"id": "workspace", "name": "Test", "urlKey": "test"},
            }
        },
    )


@asynccontextmanager
async def upstream():
    class Session:
        async def list_tools(self, cursor=None):
            return ListToolsResult(
                tools=[
                    Tool(
                        name="mock_read",
                        inputSchema={"type": "object"},
                        annotations=ToolAnnotations(readOnlyHint=True),
                    )
                ]
            )

        async def call_tool(self, name, arguments):
            return result({"test": arguments})

    yield Session()


if __name__ == "__main__":
    port = int(sys.argv[1])
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    uvicorn.run(
        create_app(Linear(Settings("fake", "workspace"), client, upstream), port=port),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
