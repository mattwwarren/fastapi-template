---
name: devspace
description: "Use when the user asks to work with the local DevSpace cluster, look up DevSpace or MCP commands, run migrations through DevSpace, inspect service logs, run container commands, or troubleshoot cluster failures. For requests to follow, tail, or stream service logs, use /follow-logs."
---

# DevSpace Operations

Use `/devspace` for DevSpace command lookups, local cluster operations, and troubleshooting. For requests to follow, tail, or stream service logs, use `/follow-logs`.

All cluster operations go through DevSpace or the `devspace-mcp` server. Do not use raw `kubectl`, `k3d`, `docker`, or `helm` commands.

## Usage

```text
/devspace Find the DevSpace command for running Alembic migrations
```

## Mappings Not in the Command Map

- Rebuild and redeploy: `devspace deploy` or MCP `devspace_redeploy`
- Health check: `devspace run health` or MCP `devspace_health_check`
- Full diagnostics: `devspace run troubleshoot` (no MCP tool)

## References

- Open [command-map.md](references/command-map.md) to find DevSpace or MCP equivalents for a task or a blocked raw command.
- Open [troubleshooting.md](references/troubleshooting.md) when a service is unhealthy or a cluster operation fails.
