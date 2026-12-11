# Streaming Tech Linear MCP development

This Python service exposes Linear over stateless Streamable HTTP, combining workspace-verified local GraphQL helpers with Linear's official hosted MCP catalogue. `server.py` starts the ASGI service; `src/linear.py` implements workspace verification, GraphQL helpers and upstream MCP proxying; `src/http_boundary.py` provides the shared `SanitisedHTTP` ASGI middleware; and `src/security.py` owns credential redaction and sanitised logging. `get_workspace_id.sh` queries `linear_identity` over HTTP to verify `LINEAR_WORKSPACE_ID`. See [README.md](README.md) for setup and [docs/tools.md](docs/tools.md) for tool contracts.

Use Docker from the repository root:

```bash
docker build --target test -t linear-mcp:test .
docker build --target runtime -t ghcr.io/streaming-tech/linear-mcp:latest .
```

The test target runs Ruff formatting, Ruff linting and pytest as the non-root runtime user. The runtime target imports the application as that user.

Follow the Ruff and pytest configuration in `pyproject.toml`: Python 3.12+, LF line endings, 100-character line length and locked `uv.lock` dependencies. Add focused pytest coverage for changed behaviour, using mocked Linear responses and real local HTTP checks without live credentials. Keep `src/http_boundary.py` aligned with other Streaming Tech Python MCP sidecars so HTTP boundary fixes remain easy to share. Make focused changes and preserve unrelated work.

Before publishing a branch or PR, review every proposed commit for code quality and plain language, including identifiers, comments, documentation, test names and commit messages. Describe the actual operation or behaviour and remove vague claims and unnecessary terminology. Keep PR descriptions brief and focused on the problem and solution.

Keep the implementation, documentation, examples, tests, tool descriptions and MCP server instructions independent of specific customers, deployments, agent harnesses, skills and operational workflows.

Document service capabilities, configuration, tool contracts, permissions, technical usage and security boundaries. Business rules, monitoring thresholds, reporting formats, escalation policies, scheduled tasks and organisation-specific workflows belong in the consuming application.

Do not assume that MCP clients have shell access, local filesystem access, persistent memory or an interactive human operator. Document any optional capabilities that require these features separately.

Keep helper scripts and tests free of real workspace or user IDs. Preserve workspace verification on every call, credential redaction across logs and HTTP responses, streaming SSE pass-through in `SanitisedHTTP`, no-replay write semantics, no-redirect outbound requests and native tool annotations.
