import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

# Allow for QEMU overhead when building and testing ARM64 images on AMD64 runners.
STARTUP_TIMEOUT = 90.0
SHUTDOWN_TIMEOUT = 30.0
SSE_HEADER_TIMEOUT = 20.0


def _stop_fixture(process: subprocess.Popen):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=SHUTDOWN_TIMEOUT)


async def _start_fixture(port: int):
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [sys.executable, "tests/http_service.py", str(port)],
        env={**os.environ, "PYTHONPATH": str(Path.cwd())},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + STARTUP_TIMEOUT
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    if (await client.get(url + "/health")).status_code == 200:
                        return process
                except httpx.HTTPError:
                    pass
                if process.poll() is not None:
                    raise AssertionError("HTTP fixture exited")
                await asyncio.sleep(0.05)
        raise AssertionError("HTTP fixture failed to start")
    except BaseException:
        _stop_fixture(process)
        raise


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
async def test_existing_http_client_reconnects_after_actual_service_restart(path):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    process = await _start_fixture(port)
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            response = await client.post(
                url + path,
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            assert response.status_code == 200, response.headers
            assert "result" in response.json()
        async with (
            streamable_http_client(url + path) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            before = await session.call_tool("linear_identity", {})
            before_proxy = await session.call_tool("mock_read", {"page": 1})
            _stop_fixture(process)
            process = await _start_fixture(port)
            after = await session.call_tool("linear_identity", {})
            assert before.structuredContent == after.structuredContent
            assert not after.isError
            after_proxy = await session.call_tool("mock_read", {"page": 1})
            assert before_proxy.structuredContent == after_proxy.structuredContent
    finally:
        _stop_fixture(process)


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
async def test_streamable_http_get_sse_and_notifications_do_not_hang(path):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    process = await _start_fixture(port)
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            init = await client.post(
                url + path,
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            assert init.status_code == 200
            protocol = init.json()["result"]["protocolVersion"]

            for method in ("notifications/initialized", "notifications/roots/list_changed"):
                note = await client.post(
                    url + path,
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": protocol,
                    },
                    json={"jsonrpc": "2.0", "method": method, "params": {}},
                )
                assert note.status_code == 202

            # Clients such as Antigravity open a standalone GET SSE stream during connect.
            async with (
                asyncio.timeout(SSE_HEADER_TIMEOUT),
                client.stream(
                    "GET",
                    url + path,
                    headers={
                        "Accept": "text/event-stream",
                        "MCP-Protocol-Version": protocol,
                    },
                ) as stream,
            ):
                assert stream.status_code == 200
                assert stream.headers.get("content-type", "").startswith("text/event-stream")
    finally:
        _stop_fixture(process)
