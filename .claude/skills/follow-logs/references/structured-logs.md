# Structured Logs

This backend uses structured JSON logging. Look for:

```json
{
  "timestamp": "2024-01-04T19:30:00Z",
  "level": "error",
  "event": "database_connection_failed",
  "error": "Connection timeout",
  "retry_count": 3
}
```

**Tip:** Use `jq` to filter JSON logs: `devspace logs | jq 'select(.level == "error")'`
