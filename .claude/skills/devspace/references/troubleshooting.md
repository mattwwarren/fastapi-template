# DevSpace Troubleshooting

Use this workflow for local development cluster failures. Run each step in order and keep all cluster operations on DevSpace or the `devspace-mcp` server.

1. **Status:** Run `devspace run status` or use MCP `devspace_status` to identify unavailable services and pods.
2. **Changes:** Review recent application, migration, and `devspace.yaml` changes. Confirm the expected image and configuration were deployed.
3. **Health:** Run `devspace run health` or use MCP `devspace_health_check`.
4. **Tests:** Run relevant local tests with `uv run pytest` to check application behavior separately from cluster health.
5. **Logs:** Inspect service logs with `devspace logs -f` or use `/follow-logs` for live streaming.

If status shows missing pods or the health check fails, run `devspace run troubleshoot`. Read its diagnostics and the service logs to identify the reported failure before retrying.

Use `devspace restart` only when a service restart is the intended recovery. Use `devspace deploy` when an application image or DevSpace configuration change needs to be rebuilt and redeployed.
