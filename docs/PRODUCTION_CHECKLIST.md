# Production Readiness Checklist

Pre-deployment verification checklist for fastapi_template. Complete all items before going live.

## Quick Status

| Category | Status |
|----------|--------|
| Security | ⬜ Not Started |
| Configuration | ⬜ Not Started |
| Database | ⬜ Not Started |
| Monitoring | ⬜ Not Started |
| Operations | ⬜ Not Started |
| Testing | ⬜ Not Started |

---

## Security

### Access model

<!-- COPIER:PROFILE-ORY-BEGIN -->
These are two validation paths. With complete gateway trust (the three
`OATHKEEPER_*` values below), `AuthMiddleware` validates the Oathkeeper token
with `verify_gateway_token`, so the provider items (`AUTH_PROVIDER_TYPE`,
`AUTH_PROVIDER_URL`, `AUTH_PROVIDER_ISSUER` and `JWT_PUBLIC_KEY`) do not apply.
Leave `AUTH_PROVIDER_TYPE=none`, because `settings.validate_config()` requires
the provider URL and issuer for any other value. The middleware and tenant
isolation items still apply.

<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- [ ] Protect exposed endpoints at the network edge; this profile has no sign-in or tenant settings.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
- [ ] Restrict the shared workspace at the network edge; every caller has the same MEMBER access.
- [ ] Keep `PUBLIC_SINGLE_TENANT=true` and `ENFORCE_TENANT_ISOLATION=false` for shared mode.
- [ ] Leave provider auth unset or set `AUTH_PROVIDER_TYPE=none`; do not configure gateway trust.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] Set `AUTH_PROVIDER_TYPE` to the configured provider.
- [ ] Set `AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER` to the provider values.
- [ ] Set `JWT_PUBLIC_KEY` for local key validation, or confirm remote validation is acceptable and `AUTH_PROVIDER_AUDIENCE` is unset (Cognito checks an audience through its JWKS). Keycloak remote validation also needs `KEYCLOAK_CLIENT_ID`, `KEYCLOAK_CLIENT_SECRET` and an HTTPS realm URL.
- [ ] Enable the middleware, which ships commented out in `fastapi_template/main.py`: uncomment the
  `tenant_isolation` and `AuthMiddleware` imports and both `application.add_middleware(...)` calls. Keep the
  `TenantIsolationMiddleware` call above the `AuthMiddleware` call, so authentication runs first.
- [ ] Keep `ENFORCE_TENANT_ISOLATION=true` for isolated tenant access.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
- [ ] Configure `OATHKEEPER_JWKS_URL`, `OATHKEEPER_ISSUER` and `OATHKEEPER_AUDIENCE` together.
- [ ] Keep `TRUST_GATEWAY_IDENTITY_HEADERS=true` only behind Oathkeeper, and keep `/_admin` private.
- [ ] Run public, operator and machine factories from the same image with distinct private networks and process environments.
- [ ] Give the public process the Kratos URL only with complete gateway trust; give `machine-api` `GATEWAY_POLICY_TOKEN` and `KRATOS_REGISTRATION_TOKEN`, and give neither token to the public or operator process.
- [ ] Keep `GET /_admin/platform/v1/me` private; it always returns HTTP 403 until F4 provides operator authentication.
- [ ] Restrict both machine callback paths to their intended workloads and deny them at public ingress; self-service registration being disabled does not revoke callback authority.
<!-- COPIER:PROFILE-ORY-END -->

### Network Security

- [ ] **TLS/SSL enabled**: All traffic uses HTTPS
- [ ] **CORS restricted**: `CORS_ALLOWED_ORIGINS` contains only production domains (no `*` or `localhost`)
- [ ] **Rate limiting verified**: Verify enforcement on each intended public route; `AsyncRateLimitMiddleware` registration alone does not cover included-router or mounted-app routes with the locked FastAPI and SlowAPI versions. Arrange edge enforcement where needed.
- [ ] **No debug endpoints exposed**: `/docs` and `/openapi.json` disabled or protected in production
- [ ] **Health endpoints unauthenticated**: `/health`, `/metrics` accessible for monitoring

### Secrets Management

- [ ] **No secrets in code**: All secrets loaded from environment variables
- [ ] **No .env in production**: Using proper secrets management (Vault, AWS Secrets Manager, k8s secrets)
- [ ] **Database credentials rotated**: Initial credentials changed from defaults
- [ ] **API keys rotated**: External service API keys are production keys (not test keys)

### Vulnerability Checks

- [ ] **Dependencies scanned**: No known vulnerabilities (`uv pip audit` or similar)
- [ ] **Container image scanned**: Docker image passes security scan
- [ ] **Security tests pass** for the features included in this profile

---

## Configuration

### Environment Variables

- [ ] **DATABASE_URL set**: Points to production database
- [ ] **ENVIRONMENT=production**: Not `local` or `development`
- [ ] **LOG_LEVEL=info**: Not `debug` in production
- [ ] **SQLALCHEMY_ECHO=false**: SQL logging disabled

<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Storage Configuration

- [ ] **Storage provider configured**: `STORAGE_PROVIDER` matches deployment (`local`, `azure`, `aws_s3`, `gcs`)
- [ ] **Storage credentials set** only for the selected cloud provider
- [ ] **Upload limits configured**: `MAX_FILE_SIZE_BYTES` matches the deployment limit
<!-- COPIER:PROFILE-DEMO-END -->

### Startup Validation

- [ ] **Config validation passes**: `settings.validate_config()` returns no errors
- [ ] Address any configuration warnings emitted by `settings.validate_config()`

---

## Database

### Migrations

- [ ] **All migrations applied**: `alembic upgrade head` completes successfully
- [ ] **Migration history clean**: `alembic history` shows expected migrations
- [ ] **No pending migrations**: `alembic current` matches `alembic heads`

### Connection Pool

- [ ] **Pool size appropriate**: `DB_POOL_SIZE` configured for expected load
- [ ] **Max overflow set**: `DB_MAX_OVERFLOW` allows burst capacity
- [ ] **Connection pre-ping enabled**: `DB_POOL_PRE_PING=true` for connection health
- [ ] **Pool recycle configured**: `DB_POOL_RECYCLE` prevents stale connections

### Backup & Recovery

- [ ] **Automated backups enabled**: Database backup schedule configured
- [ ] **Backup tested**: Successfully restored from backup
- [ ] **Point-in-time recovery**: WAL archiving enabled (PostgreSQL)
- [ ] **Backup retention policy**: Defined retention period for backups

### Performance

- [ ] **Indexes created**: All necessary indexes in place
- [ ] **Query performance acceptable**: No N+1 queries in critical paths
- [ ] **Connection pool metrics**: Monitoring pool utilization

---

## Monitoring & Alerting

### Metrics

- [ ] **Prometheus metrics exposed**: `ENABLE_METRICS=true` and `/metrics` is accessible
- [ ] **Metrics scraped**: Prometheus/Grafana configured to scrape metrics
- [ ] **Dashboard imported**: [Grafana dashboard](../k8s/grafana-dashboard.json) configured

### Alerting

- [ ] **Alert rules configured**: [Alerting rules](./alerting_rules.md) imported
- [ ] **Alert channels set**: PagerDuty/Slack/Email configured
- [ ] **On-call rotation**: Escalation policy defined

### Logging

- [ ] **Structured logging**: JSON logs in production
- [ ] **Log aggregation**: Logs forwarded to central system (ELK, Datadog, CloudWatch)
- [ ] **Log retention**: Retention policy configured
- [ ] **Request ID correlation**: `X-Request-ID` propagated through logs

---

## Operations

### Deployment

- [ ] **CI/CD pipeline**: Automated build and deploy configured
- [ ] **Rollback tested**: Verified rollback procedure works
- [ ] **Blue-green or canary**: Deployment strategy defined
- [ ] **Zero-downtime deploys**: Rolling update configured

### Health Checks

- [ ] **Liveness probe configured**: Container/pod restarts on failure
- [ ] **Readiness probe configured**: Traffic only sent when ready
- [ ] **Health check documented**: Load balancer health check configured

### Disaster Recovery

- [ ] **Recovery procedure documented**: Step-by-step recovery guide
- [ ] **Recovery tested**: Simulated failure and recovery
- [ ] **RTO/RPO defined**: Recovery time/point objectives documented
- [ ] **Incident response plan**: Escalation procedures defined

### Documentation

- [ ] **Runbook created**: Common operational tasks documented
- [ ] **Architecture diagram**: System architecture documented
- [ ] **API documentation**: OpenAPI spec accurate and complete

---

## Testing

### Test Suite

- [ ] **All tests passing**: `uv run pytest` exits successfully
- [ ] **Coverage acceptable**: Minimum 90% code coverage on the full test run
- [ ] **Security tests pass**: All security-specific tests green

### Load Testing

- [ ] **Load test completed**: System handles expected traffic
- [ ] **Performance baseline**: Response time benchmarks established
- [ ] **Capacity limits known**: Maximum throughput documented

### Integration Testing

- [ ] **Configured external services tested**
- [ ] **End-to-end flow tested**: Critical user journeys validated
- [ ] **Error handling tested**: Graceful degradation verified

---

## Pre-Launch Verification

Run these commands to verify readiness:

```bash
# Code quality checks
uv run ruff check .              # Expected: 0 violations
uv run mypy .                    # Expected: 0 errors; pyproject.toml enables strict mode

# Test suite
uv run pytest                    # Full suite; enforces the 90% coverage floor

# Focused security check; this subset does not measure project-wide coverage
uv run pytest -v -k "security or sql_injection or xss or auth" --no-cov


# Configuration validation
uv run python -c "from fastapi_template.core.config import settings; print(settings.validate_config())"

# Database connectivity
python -c "
from fastapi_template.db.session import engine
import asyncio
async def test():
    async with engine.begin() as conn:
        await conn.execute('SELECT 1')
    print('Database OK')
asyncio.run(test())
"
```

---

## Sign-Off

| Role | Name | Date | Signature |
|------|------|------|-----------|
| Developer | | | |
| Tech Lead | | | |
| Security | | | |
| Operations | | | |

---

## Post-Launch

After successful launch:

- [ ] **Monitor error rates**: Watch for increased 5xx errors
- [ ] **Monitor latency**: Check p95/p99 response times
- [ ] **Check alert noise**: Tune alerts if too noisy/quiet
- [ ] **Gather feedback**: Document issues for next deployment
- [ ] **Update runbook**: Add any new operational procedures

---

**Checklist Version**: 1.0.0
**Last Updated**: 2026-01-15
**Next Review**: Quarterly
