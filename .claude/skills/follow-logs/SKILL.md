---
name: follow-logs
description: "Use when the user asks to follow, tail, or stream service logs in the DevSpace development cluster using DevSpace or MCP."
argument-hint: "[service-name]"
---

# Follow Service Logs

Stream logs from services running in the DevSpace development cluster.

## Usage

```bash
/follow-logs          # Follow backend (api) logs
/follow-logs api      # Follow backend explicitly
/follow-logs postgres # Follow postgres logs
```

## How to Follow Logs

### Option 1: DevSpace CLI (preferred for interactive streaming)

```bash
# Follow backend logs
devspace logs -f

# Follow with last N lines
devspace logs -f --tail 100
```

### Option 2: MCP Tool (preferred for agents)

Use the `devspace_logs` MCP tool:
- `service`: service name (e.g., `api`)
- `follow`: `true` for streaming
- `tail`: number of recent lines

### Option 3: devspace run status (quick check)

```bash
# See pod status first, then decide what to tail
devspace run status
```

## Topic Guides

- For the production issue workflow, open [debugging.md](references/debugging.md).
- For JSON fields and filtering, open [structured-logs.md](references/structured-logs.md).

## Important

Do NOT use raw `kubectl logs` — it is blocked by deny rules. Always use DevSpace commands or MCP tools.
