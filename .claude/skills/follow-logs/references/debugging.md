# Debugging Production Issues

When investigating problems, use this workflow:

1. **Check status**: `devspace run status` or MCP `devspace_status`
2. **Follow logs**: `devspace logs -f` or MCP `devspace_logs`
3. **Health check**: `devspace run health` or MCP `devspace_health_check`
4. **Enter container**: `devspace enter --container api` or MCP `devspace_container_exec`
5. **Full diagnostics**: `devspace run troubleshoot`
