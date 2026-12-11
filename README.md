# Streaming Tech Linear MCP

Connect an MCP client to Linear over stateless Streamable HTTP. One container serves one personal Linear API key locked to an explicitly verified workspace, exposing [Linear's official hosted MCP](https://linear.app/docs/mcp) tools alongside read-only personal Inbox, assigned-issue and capability diagnostics.

Deploy the same image once per workspace when working across multiple Linear organisations; credentials stay inside each container and are never exposed to the client. It runs in Docker as a non-root user and requires no persistent storage.

## Requirements

- Docker Engine with Docker Compose.
- A Linear workspace and a personal Linear API key.
- An MCP client supporting Streamable HTTP.
- Outbound HTTPS access to `api.linear.app` and `mcp.linear.app`, plus GHCR (or PyPI for source builds).

## Create a Linear API key

Create a personal API key in the Linear workspace you want to connect to and save it as `LINEAR_API_KEY`.

1. Open Linear and switch to the intended workspace.
2. Open **Settings → Security & access → Personal API keys** and select **New API key**.
3. Give it a descriptive label, such as `Linear MCP`, and select **Create**.
4. Copy the generated key (`lin_api_...`) to your secret store.

Personal API keys act as the user who created them and inherit that user's workspace permissions. Every call verifies the workspace against `LINEAR_WORKSPACE_ID` and derives the authenticated user from the key; a different user's key in the same workspace still passes the workspace check, so verify the returned user whenever provisioning or rotating a key.

## Configure Docker

Use the image `ghcr.io/streaming-tech/linear-mcp:latest`, published from [Streaming-Tech/linear-mcp](https://github.com/Streaming-Tech/linear-mcp).

Create a `.env` file next to your Compose file. Start with `LINEAR_API_KEY` set and `LINEAR_WORKSPACE_ID` blank so you can read and verify the workspace UUID first:

```dotenv
LINEAR_API_KEY=lin_api_your_generated_key
LINEAR_WORKSPACE_ID=
```

Keep `.env` private and outside source control. On Linux, use `chmod 600 .env`. Docker Compose reads it automatically and supplies the key only to the container.

### Run on a Docker host

Use [docker-compose.yml](docker-compose.yml) when your MCP client runs on the host. It publishes the port on loopback so your host client can connect to **`http://127.0.0.1:8000/mcp`**.

```bash
docker compose up -d
```

### Run as a sidecar

Use [docker-compose.sidecar.yml](docker-compose.sidecar.yml) when your MCP client runs in a Docker stack. Attach the client to the template's private `mcp` network and connect to **`http://linear-mcp:8000/mcp`**. This template keeps the MCP port on that network and sets `hostname: linear-mcp` so DNS rebinding protection accepts the service DNS name.

```bash
docker compose -f docker-compose.sidecar.yml up -d
```

When deploying multiple Linear instances in one Compose stack, give each service its own name, matching `hostname`, and dedicated `LINEAR_API_KEY` and `LINEAR_WORKSPACE_ID` environment variables.

The endpoint trusts connected clients. Keep access on loopback or a private agent network; use an authenticated TLS gateway for access from another host.

### Verify and lock the workspace ID

Until `LINEAR_WORKSPACE_ID` is configured, only the four local diagnostic helper tools are advertised and account/upstream tools remain gated. Read the verified workspace and user with [get_workspace_id.sh](get_workspace_id.sh) (requires `curl` and `jq`):

```bash
# Host deployment (loopback):
./get_workspace_id.sh 127.0.0.1

# Sidecar deployment (from a container on the same Compose network):
./get_workspace_id.sh linear-mcp
```

Confirm the printed workspace name, workspace UUID and personal user, add `LINEAR_WORKSPACE_ID=<uuid>` to `.env`, recreate the container with `docker compose up -d`, and reconnect your MCP client so it discovers the full upstream Linear tool catalogue.

## Configuration

Configuration is read at startup. Recreate the container after changing its environment. Add settings to `.env` and run the selected Compose template.

| Variable              | Default  | Meaning                                                                                        |
| --------------------- | -------- | ---------------------------------------------------------------------------------------------- |
| `LINEAR_API_KEY`      | Required | Personal Linear API key (`lin_api_...`)                                                        |
| `LINEAR_WORKSPACE_ID` | Unset    | Expected Linear workspace UUID; required to enable Inbox, assigned-issue and upstream tools    |
| `PORT`                | `8000`   | HTTP listening port (`1`–`65535`); the Compose templates use it for host mapping and health    |

### Workspace verification and safety boundaries

Every tool call validates `LINEAR_API_KEY` and checks the live workspace returned by Linear's GraphQL API against `LINEAR_WORKSPACE_ID`. Mismatched credentials fail closed with `IDENTITY_MISMATCH` without falling back to another workspace or key.

The server enforces a 30-second per-call timeout, four concurrent calls and a 16 MiB response ceiling. Outbound HTTP requests disable ambient proxy configuration and reject redirects so credentials are never forwarded elsewhere. Responses and logs pass through credential redaction, including protocol and validation error bodies at the HTTP boundary.

A failed or timed-out write is never replayed automatically; inspect the affected Linear item with a read before deciding whether to retry. If an upstream mutation succeeds with a result exceeding 16 MiB, the server returns a bounded completion notice with available references (`id`, `url`, `identifier`) instead of reporting a failure.

## Connect and verify

Add the appropriate `/mcp` URL to your client's Streamable HTTP configuration. For a client running on the Docker host, a typical entry is:

```json
{
  "mcpServers": {
    "linear": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

Client configuration formats vary; use the sidecar URL (`http://linear-mcp:8000/mcp`) when the client runs on its Docker network. The sidecar is stateless, so clients can continue working across container recreations without retaining a session ID.

1. Check container status with `docker compose ps` and request `curl --fail http://127.0.0.1:8000/health`. HTTP 200 reports `{"status": "ok", "configured": true}` once both `LINEAR_API_KEY` and `LINEAR_WORKSPACE_ID` are set.
2. Connect through your MCP client and list tools. Call `linear_identity` to confirm the authenticated user and workspace.
3. Call `linear_capabilities` to run read-only probes against identity, official Linear MCP tool discovery, Inbox reads and assigned-issue queries.

For a sidecar deployment, check `/health` from the shared client network; the example also provides a Docker health check. To inspect startup errors, use `docker compose logs --tail 50 linear-mcp`. Redact any sensitive workspace text before sharing logs.

## Tools and troubleshooting

Connected MCP clients receive server instructions, the four local helper tools and Linear's official hosted MCP tool catalogue with upstream names, schemas and annotations preserved. See the [tools guide](docs/tools.md) for local helper contracts, upstream proxy behaviour and error codes.

| Symptom                                | Check                                                                                                  |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| Only 4 helper tools appear             | Set `LINEAR_WORKSPACE_ID`, recreate the container, and reconnect your client                           |
| `AUTH_NOT_CONFIGURED`                  | Set `LINEAR_API_KEY` in `.env` and recreate the container                                              |
| `IDENTITY_NOT_CONFIGURED`              | Run `linear_identity` or `./get_workspace_id.sh`, set `LINEAR_WORKSPACE_ID`, and recreate              |
| `IDENTITY_MISMATCH`                    | Confirm the API key belongs to the workspace UUID configured in `LINEAR_WORKSPACE_ID`                  |
| `ACCESS_DENIED`                        | Verify the personal API key has not been revoked and retains workspace access                          |
| `421 Misdirected Request` / Host error | Set the container `hostname` to match the Compose service DNS name (for example `hostname: linear-mcp`) |
| Client cannot connect                  | Verify the `/mcp` URL, service DNS, shared network, `PORT` value and loopback port binding             |
| `RESPONSE_LIMIT`                       | Request a smaller `first` page size or narrower query filter                                           |

## Build and development

Docker is the development environment. Run these commands from the project directory:

```bash
docker build --target test -t linear-mcp:test .
docker build --target runtime -t ghcr.io/streaming-tech/linear-mcp:latest .
```

The test target runs Ruff formatting, Ruff linting and pytest (including mocked GraphQL, HTTP boundary, restart and shell helper tests) as the non-root runtime user. The runtime target verifies the application imports cleanly as that user.

For local Python iteration with `uv`:

```bash
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked pytest -q
```

## Licence

Copyright 2026 Streaming Tech. Licensed under the [Functional Source License, Version 1.1, Apache 2.0 Future License](LICENSE.md). Each version becomes available under Apache 2.0 two years after its release. Dependencies retain their respective licences.
