#!/usr/bin/env bash
# Fetch a workspace ID through the explicitly selected stateless Linear MCP server.
set -euo pipefail

if [[ $# == 1 && ($1 == --help || $1 == -h) ]]; then
    printf 'Usage: %s <host-or-service> [port]\nRequires curl and jq. Defaults to PORT (or 8000).\n' "$0"
    exit 0
fi
if [[ $# -lt 1 || $# -gt 2 ]] || [[ ! $1 =~ ^[a-z0-9][a-z0-9._-]{0,62}$ ]] || [[ $1 == *..* ]] || [[ $1 == *. ]]; then
    printf 'Usage: %s <host-or-service> [port]\nExamples: %s linear-mcp  or  %s 127.0.0.1 8000\n' "$0" "$0" "$0" >&2
    exit 2
fi
port=${2:-${PORT:-8000}}
if [[ ! $port =~ ^[1-9][0-9]{0,4}$ ]] || ((port < 1 || port > 65535)); then
    printf 'Usage: %s <host-or-service> [port]\nPort must be an integer between 1 and 65535.\n' "$0" >&2
    exit 2
fi
for tool in curl jq; do
    if ! command -v "$tool" >/dev/null; then
        printf 'ERROR: This helper requires %s.\n' "$tool" >&2
        exit 1
    fi
done

target=$1
endpoint="http://$target:$port/mcp/"
curl_args=(--silent --fail --noproxy '*' --connect-timeout 5 --max-time 40 --max-filesize 1048576
    --header 'Content-Type: application/json' --header 'Accept: application/json, text/event-stream')

request() {
    if ! curl "${curl_args[@]}" --data "$1" "$endpoint"; then
        printf 'WARNING: Cannot reach the MCP server at %s. It may be stopped, starting or unreachable.\nRun on the Docker host (with 127.0.0.1) or inside a container on the same Compose network.\n' "$endpoint" >&2
        return 1
    fi
}

# Negotiate MCP before calling the read-only identity tool. This service is stateless.
reply=$(request '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"workspace-id-helper","version":"1.0"}}}')
if ! protocol=$(jq -er '.result.protocolVersion | select(type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$"))' <<<"$reply" 2>/dev/null); then
    printf 'WARNING: MCP initialisation failed. Check the selected server and its sanitised logs.\n' >&2
    exit 1
fi
curl_args+=(--header "MCP-Protocol-Version: $protocol")
request '{"jsonrpc":"2.0","method":"notifications/initialized"}' >/dev/null
reply=$(request '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"linear_identity","arguments":{}}}')
if ! jq -e 'type == "object" and (.result | type == "object")' <<<"$reply" >/dev/null 2>&1; then
    printf 'WARNING: The MCP identity query failed. Check the server version and sanitised logs.\n' >&2
    exit 1
fi
if jq -e '.result.isError == true' <<<"$reply" >/dev/null; then
    code=$(jq -r '.result.structuredContent.error.code // empty' <<<"$reply")
    case "$code" in
    AUTH_NOT_CONFIGURED) message='Configure LINEAR_API_KEY in the container and recreate it.' ;;
    ACCESS_DENIED) message='Linear rejected the container API key or its permissions.' ;;
    IDENTITY_MISMATCH) message='The key does not match the configured workspace. Check the selected instance and workspace ID.' ;;
    RATE_LIMITED) message='Linear is rate limiting requests. Wait before running this helper again.' ;;
    *) message='The identity query failed. Check the server configuration and sanitised logs.' ;;
    esac
    printf 'WARNING: %s\n' "$message" >&2
    exit 1
fi
if ! jq -e '
    def uuid: type == "string" and test("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$");
    .result.structuredContent |
    (.workspace.id | uuid) and (.user.id | uuid) and
    (.workspace.name | type == "string") and (.user.name | type == "string")
' <<<"$reply" >/dev/null 2>&1; then
    printf 'WARNING: The server returned an invalid identity response. Check its version and configuration.\n' >&2
    exit 1
fi
workspace_id=$(jq -r '.result.structuredContent.workspace.id' <<<"$reply")
user_id=$(jq -r '.result.structuredContent.user.id' <<<"$reply")
# JSON quoting keeps display names from injecting terminal controls or output lines.
workspace_name=$(jq -ac '.result.structuredContent.workspace.name' <<<"$reply")
user_name=$(jq -ac '.result.structuredContent.user.name' <<<"$reply")
printf 'Target: %s:%s\nWorkspace: %s (%s)\nUser: %s (%s)\n' "$target" "$port" "$workspace_name" "$workspace_id" "$user_name" "$user_id"
printf '\nVerify the workspace and personal user. The container must receive:\nLINEAR_WORKSPACE_ID=%s\n' "$workspace_id"
if [[ $target == *-linear && $target =~ ^[a-z] ]]; then
    prefix=${target%-linear}
    prefix=${prefix//-/_}
    variable="${prefix^^}_LINEAR_WORKSPACE_ID"
    printf '\nWhen running multiple sidecars in one Compose stack, map a host variable such as:\n%s=%s\n' "$variable" "$workspace_id"
fi
printf '\nUpdate .env and recreate the container with docker compose up -d.\n'
