"""Exercise the directly executable Bash helper with mocked MCP HTTP replies."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "get_workspace_id.sh"
IDENTITY = {
    "workspace": {"id": "00000000-0000-0000-0000-000000000001", "name": "Example"},
    "user": {"id": "00000000-0000-0000-0000-000000000002", "name": "Human"},
}


@pytest.fixture
def cli(tmp_path):
    response = tmp_path / "response.json"
    response.write_text(
        json.dumps(
            {"jsonrpc": "2.0", "id": 2, "result": {"isError": False, "structuredContent": IDENTITY}}
        )
    )
    calls = tmp_path / "calls.jsonl"
    curl = tmp_path / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
from pathlib import Path
if os.environ.get("CURL_FAILURE"):
    sys.exit(7)
arguments = sys.argv[1:]
request = json.loads(arguments[arguments.index("--data") + 1])
with Path(os.environ["CURL_CALLS"]).open("a") as output:
    output.write(json.dumps({"url": arguments[-1], "request": request}) + "\\n")
if request["method"] == "initialize":
    print(json.dumps({"jsonrpc":"2.0", "id":1, "result":{"protocolVersion":"2025-03-26"}}))
elif request["method"] == "tools/call":
    print(Path(os.environ["CURL_RESPONSE"]).read_text())
"""
    )
    curl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "CURL_CALLS": str(calls),
        "CURL_RESPONSE": str(response),
    }

    def run(*arguments):
        return subprocess.run(
            [str(SCRIPT), *arguments], text=True, capture_output=True, env=env, timeout=10
        )

    return run, response, calls, env


@pytest.mark.parametrize("service", ["example-linear", "another-linear"])
def test_direct_execution_negotiates_mcp_and_prints_settings(cli, service):
    run, _, calls, _ = cli
    result = run(service)
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [item["request"]["method"] for item in records] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert records[0]["url"] == f"http://{service}:8000/mcp/"
    assert records[-1]["request"]["params"] == {"name": "linear_identity", "arguments": {}}
    assert "LINEAR_WORKSPACE_ID=" + IDENTITY["workspace"]["id"] in result.stdout
    assert service.removesuffix("-linear").upper() + "_LINEAR_WORKSPACE_ID=" in result.stdout
    assert "USER_ID=" not in result.stdout


def test_accepts_loopback_target_and_custom_port(cli):
    run, _, calls, _ = cli
    result = run("127.0.0.1", "8010")
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert records[0]["url"] == "http://127.0.0.1:8010/mcp/"
    assert "LINEAR_WORKSPACE_ID=" + IDENTITY["workspace"]["id"] in result.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["../wrong"],
        ["a..b"],
        ["host."],
        ["https://key@host/mcp"],
        ["linear-mcp", "0"],
        ["linear-mcp", "99999"],
        ["linear-mcp", "abc"],
    ],
)
def test_requires_explicit_safe_target_and_port(cli, arguments):
    run, _, calls, _ = cli
    result = run(*arguments)
    assert result.returncode == 2
    assert "Usage:" in result.stderr and not calls.exists()


def test_unavailable_sidecar_has_clear_warning(cli):
    run, _, _, env = cli
    env["CURL_FAILURE"] = "1"
    result = run("example-linear")
    assert result.returncode == 1
    assert "WARNING:" in result.stderr and "may be stopped" in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("code", ["AUTH_NOT_CONFIGURED", "ACCESS_DENIED", "IDENTITY_MISMATCH"])
def test_errors_do_not_echo_upstream_bodies(cli, code):
    run, response, _, _ = cli
    response.write_text(
        json.dumps(
            {
                "result": {
                    "isError": True,
                    "structuredContent": {"error": {"code": code, "message": "lin_api_private"}},
                }
            }
        )
    )
    result = run("example-linear")
    assert result.returncode == 1 and "WARNING:" in result.stderr
    assert "lin_api_private" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        {"error": {"message": "private detail"}},
        {"result": {"structuredContent": {"workspace": {"id": "invalid"}}}},
    ],
)
def test_malformed_identity_does_not_print_configuration(cli, payload):
    run, response, _, _ = cli
    response.write_text(json.dumps(payload))
    result = run("example-linear")
    assert result.returncode == 1 and "WARNING:" in result.stderr
    assert not result.stdout and "private detail" not in result.stderr
