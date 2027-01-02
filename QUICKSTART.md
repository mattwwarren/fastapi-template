# Quick Start Guide

Run and develop your FastAPI microservice with PostgreSQL, migrations, and the local development tools.

## Prerequisites

- Python 3.14.x
- Docker (for PostgreSQL)
- `uv` package manager (https://docs.astral.sh/uv/)

## Quick Start (2 minutes)

### 1. Install Dependencies

```bash
uv sync --dev
```

### 2. Configure Environment

```bash
# Copy environment template
cp dotenv.example .env

# Edit .env and update database connection:
DATABASE_URL=postgresql+psycopg://app:app@localhost:5432/app
```

### 3. Start Database

```bash
docker run -d \
  -e POSTGRES_USER=app \
  -e POSTGRES_PASSWORD=app \
  -e POSTGRES_DB=app \
  -p 5432:5432 \
  --name postgres \
  postgres:15
```

<!-- COPIER:PROFILE-DEMO-BEGIN -->
### 4. Run Database Migrations

```bash
uv run alembic upgrade head
```

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### 5. Start Development Server
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
### 4. Start Development Server
<!-- COPIER:PROFILE-MINIMAL-END -->

```bash
uv run fastapi dev fastapi_template/main.py
# Opens http://localhost:8000
# API docs: http://localhost:8000/docs
```

Verify the server is running by visiting http://localhost:8000/health in your browser.

---

## Configuration Options

All configuration is done via environment variables in `.env`. See [dotenv.example](dotenv.example) for the full list.

### Access

<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
This project has no authentication or tenant isolation. Protect exposed
endpoints at the network edge.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
This project has no sign-in. Everyone shares one MEMBER identity. See
[Tenant mode](#tenant-mode) and restrict access at the network edge.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
This project ships provider integrations. The middleware is not enabled for
you: follow [Authentication](#authentication) before deployment.
<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Authentication

**Default**: `AUTH_PROVIDER_TYPE=none`. Configure a provider and the middleware before deployment.

To enable authentication:
1. Set `AUTH_PROVIDER_TYPE` to `ory`, `auth0`, `keycloak` or `cognito`.
2. Set `AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER` for that provider.
3. Set `JWT_ALGORITHM` to the provider's signing algorithm. `JWT_PUBLIC_KEY` is
   optional when remote validation is acceptable and no audience is set (Cognito excepted).
4. Set `AUTH_PROVIDER_AUDIENCE` when direct JWTs must match an expected `aud`
   claim. With it set, configure `JWT_PUBLIC_KEY`; Cognito can use its JWKS
   instead. A failed audience check is final. When unset, tokens without `aud`
   can validate and tokens with `aud` are rejected by PyJWT.
5. For Keycloak introspection, configure both `KEYCLOAK_CLIENT_ID` and
   `KEYCLOAK_CLIENT_SECRET` from a secret store and use an HTTPS realm URL.
   `JWT_PUBLIC_KEY` alone supports local-only validation.
6. In `fastapi_template/main.py`, uncomment the `tenant_isolation` and `AuthMiddleware` imports at the top
   and both `application.add_middleware(...)` calls inside `create_app()`. Keep the
   `TenantIsolationMiddleware` call above the `AuthMiddleware` call, so authentication runs first.

<!-- COPIER:PROFILE-ORY-BEGIN -->
These are two validation paths. With complete gateway trust, `AuthMiddleware`
validates the Oathkeeper token with `verify_gateway_token`, so the provider
settings in steps 1-5 and in the production checklist do not apply. Leave
`AUTH_PROVIDER_TYPE=none`; the middleware step still applies.

For Oathkeeper gateway trust, set `OATHKEEPER_JWKS_URL`, `OATHKEEPER_ISSUER`
and `OATHKEEPER_AUDIENCE` together. Set
`TRUST_GATEWAY_IDENTITY_HEADERS=true` only behind a private gateway that strips
caller-supplied identity headers and injects verified values. Keep `/_admin`
private.

The gateway calls `POST /_admin/internal/check-service` on the private
`machine-api` listener. Its process receives `KRATOS_ADMIN_URL` and
`GATEWAY_POLICY_TOKEN` (at least 32 random characters, shared with Oathkeeper).
The public process receives the Kratos URL for Socket.IO checks and complete
gateway trust settings, but no callback token. A URL without the policy token
is valid only with complete gateway trust; the HTTP machine callback always
requires its own token.

The Kratos registration callback uses a different secret. Generate at least
32 URL-safe random characters, set `KRATOS_REGISTRATION_TOKEN` only in the
`machine-api` environment, and give the same value to Kratos as
`X-Kratos-Registration`. The registration route returns 403 for an invalid
caller and 503 when its secret is not configured. The public service has no
callback route. Keep the machine listener reachable only by its intended
callers and deny both callback paths at public ingress. Turning off
self-service registration does not disable callback provisioning.

The public, operator and machine processes use one image with separate
factories. Start the console listener only with the Compose `console` profile;
it exposes only `GET /_admin/platform/v1/me`, which always returns HTTP 403 in
this release. F4 owns operator sign-in and capabilities.
<!-- COPIER:PROFILE-ORY-END -->

**Available Providers**: ory, auth0, keycloak, cognito

For provider-specific setup, see [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md#authentication)

**Test endpoints without authentication**:
```bash
curl http://localhost:8000/health
curl http://localhost:8000/ping
curl http://localhost:8000/docs
```

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Tenant mode

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
Every caller of the standalone profile acts as the same MEMBER in one shared
workspace (`PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`). Use
it for local or standalone deployments only, behind an access-controlled
network edge; it is not suitable for multi-user deployments. Startup creates
the reserved shared user, workspace and membership after migrations and reuses
their stable database IDs on restart.

Leave provider settings unset or use `AUTH_PROVIDER_TYPE=none`. Keep gateway
trust settings unset for this shared access mode.

Public mode is active wherever the rendered `.env` file is loaded, such as a
local `uv run` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read `.env`; set `PUBLIC_SINGLE_TENANT=true` and
`ENFORCE_TENANT_ISOLATION=false` as environment variables there.

Callers can read the workspace and upload documents. Organization creation and
document deletion are denied. Example without credentials:

```bash
curl -F 'file=@notes.txt' http://localhost:8000/documents
curl http://localhost:8000/documents/DOCUMENT_ID
```

Set `PUBLIC_SINGLE_TENANT=false` to opt out. Leave provider auth and gateway
trust settings unset for shared mode. The shared actor does not satisfy
dependencies that require an authenticated principal. The shared user and
workspace rows remain in the database after opting out.

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
The external and ory profiles keep `ENFORCE_TENANT_ISOLATION=true` and have no
anonymous fallback. Enable the authentication and tenant middleware before
deployment.

**Tenant isolation**:

- Prevents User A from accessing Organization B's data
- Enforces tenant context from JWT claims
- Applies WHERE clauses to all database queries
- Protects documents, users, memberships, and custom data

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
For details, see [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md)
<!-- COPIER:PROFILE-DEMO-END -->

---

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Storage Provider

**Default**: Local storage (`STORAGE_PROVIDER=local`)

**Available Options**:

| Provider | Config | Requirements |
|----------|--------|--------------|
| Local | `STORAGE_PROVIDER=local` | None (development only) |
| AWS S3 | `STORAGE_PROVIDER=aws_s3` | `pip install .[aws]` |
| Azure Blob | `STORAGE_PROVIDER=azure` | `pip install .[azure]` |
| Google Cloud | `STORAGE_PROVIDER=gcs` | `pip install .[gcs]` |

**Note**: Local storage is suitable for development. For production, use cloud storage (S3, Azure, GCS).

For setup guides, see [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md#storage)

---

### Activity Logging

**Default**: Enabled (`ACTIVITY_LOGGING_ENABLED=true`)

All create, read, update, and delete operations are logged with:
- Timestamp
- User ID and email
- Action type (CREATE, READ, UPDATE, DELETE)
- Resource type and ID
- Changes made (for UPDATE)

---

<!-- COPIER:PROFILE-DEMO-END -->
### Metrics (Prometheus)

**Default**: Enabled (`ENABLE_METRICS=true`)

**Access**: http://localhost:8000/metrics

The `/metrics` endpoint is enabled by default with `ENABLE_METRICS=true`.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
Demo profiles also register:
- User creation count: `users_created_total`
- Organization creation count: `organizations_created_total`
- Uploaded file size in bytes: `document_upload_size_bytes`
- Database query duration in seconds: `database_query_duration_seconds`
<!-- COPIER:PROFILE-DEMO-END -->

HTTP request latency requires optional OpenTelemetry instrumentation; it is not
registered by the default application metrics.

---

## Running Tests

```bash
# Run the profile's test suite
uv run pytest -v

# Run the common app-factory tests
uv run pytest fastapi_template/tests/unit/test_app_factory.py -v --no-cov

# Run with an HTML coverage report
uv run pytest --cov-report=html
```
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
For user endpoint coverage, run `uv run pytest fastapi_template/tests/integration/test_users.py -v --no-cov`.
<!-- COPIER:PROFILE-INTEGRATION-END -->

After running tests, open `htmlcov/index.html` to view coverage report.

---

## Code Quality

Verify your code meets production standards before committing:

```bash
# Lint violations
uv run ruff check fastapi_template

# Type checking
uv run mypy fastapi_template

# Run tests
uv run pytest fastapi_template/tests/
```

All three must pass before pushing to repository.

---

## Next Steps

1. **Read the Architecture**: [docs/architecture.rst](docs/architecture.rst) explains the project structure
2. **Add Your First Endpoint**: Follow [docs/howto_add_feature.rst](docs/howto_add_feature.rst)
3. **Configure Features**: See [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md) for detailed options
<!-- COPIER:PROFILE-DEMO-BEGIN -->
4. **Review Security**: See [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md) if using multi-tenant
<!-- COPIER:PROFILE-DEMO-END -->

---

## Troubleshooting

### "Can't connect to PostgreSQL"

**Problem**: `psycopg.OperationalError: connection failed`

**Solution**:
1. Ensure Docker is running: `docker ps`
2. Check DATABASE_URL in `.env` matches your setup
3. Create a test database container:
   ```bash
   docker run -d \
     -e POSTGRES_PASSWORD=postgres \
     -e POSTGRES_DB=myapp \
     -p 5432:5432 \
     --name postgres \
     postgres:15
   ```
4. Update `.env`:
   ```bash
   DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/myapp
   ```

### "Port 8000 already in use"

**Problem**: `[Errno 98] Address already in use`

**Solution**:
```bash
# Use a different port
uv run fastapi dev fastapi_template/main.py --port 8001

# Or kill the process using port 8000
lsof -i :8000 | grep LISTEN | awk '{print $2}' | xargs kill -9
```

### "ruff check fails"

**Problem**: Linting violations found

**Solution**:
```bash
# Auto-fix most violations
uv run ruff check --fix

# View remaining violations
uv run ruff check .

# See specific rule: .claude/RUFF-GUIDE.md
```

### "mypy reports type errors"

**Problem**: Type checking failures

**Solution**:
1. Check for missing type annotations on function parameters
2. Ensure all functions have return types (including `-> None`)
3. See type checking guide: [.claude/README.md](.claude/README.md)

### "Tests fail with 'No module named...'"

**Problem**: Import errors in tests

**Solution**:
```bash
# Reinstall with dependencies
uv sync --dev

# Verify Python path
uv run python -c "import fastapi_template"

# Check package structure
ls -la fastapi_template/
```

---

## Production Deployment Checklist

Before deploying to production, verify all items:

- [ ] Set `DATABASE_URL` to the production PostgreSQL database
- [ ] Set `ENVIRONMENT=production` and `LOG_LEVEL=info`
- [ ] Keep `.env` out of Git
- [ ] Set up SSL/TLS (use nginx reverse proxy)
- [ ] Set `ENABLE_METRICS=true` when Prometheus scraping is required
- [ ] Run the profile's full test suite: `uv run pytest`
- [ ] Run security checks: `uv run ruff check . && uv run mypy .`
- [ ] Review API documentation at /docs endpoint
- [ ] Test all enabled features in staging environment
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- [ ] Protect exposed endpoints at the network edge
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
- [ ] Restrict shared MEMBER access at the network edge
- [ ] Keep `PUBLIC_SINGLE_TENANT=true` and `ENFORCE_TENANT_ISOLATION=false`
- [ ] Leave provider and gateway-trust settings unset, or set `AUTH_PROVIDER_TYPE=none`
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] Enable both middleware, with the `TenantIsolationMiddleware` call above the `AuthMiddleware` call
- [ ] Configure `AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER`
- [ ] Keep `ENFORCE_TENANT_ISOLATION=true`
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
- [ ] Configure `OATHKEEPER_JWKS_URL`, `OATHKEEPER_ISSUER` and `OATHKEEPER_AUDIENCE` together
- [ ] Keep `/_admin` private and trust gateway headers only behind Oathkeeper
<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- [ ] Select a `STORAGE_PROVIDER` and configure `MAX_FILE_SIZE_BYTES`
<!-- COPIER:PROFILE-DEMO-END -->

---

## Additional Resources

- **Configuration Reference**: [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md)
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **Tenant Isolation Details**: [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md)
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **Activity Logging**: [docs/activity_logging.md](docs/activity_logging.md)
<!-- COPIER:PROFILE-DEMO-END -->
- **Deployment Guide**: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- **Testing Guide**: [TESTING_GUIDE.md](TESTING_GUIDE.md)

---

## Getting Help

If you encounter issues:

1. Check this Quick Start guide first
2. See [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md) for detailed setup
3. Check [docs/troubleshooting.rst](docs/troubleshooting.rst)
4. Review [.claude/README.md](.claude/README.md) for Claude Code integration
5. Check recent git commit messages: `git log --oneline -20`

---

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Background Tasks: Implementation Required

This project includes **placeholder background tasks** that require implementation before production use.

### Placeholder Functions

The following background tasks are **stubs** and do not perform actual operations:

1. **Email Service** (`fastapi_template/core/background_tasks.py:send_welcome_email_task`)
   - **Current**: Logs "welcome_email_sent" but doesn't send emails
   - **Action Required**: Implement email integration
   - **Guide**: [docs/implementing_email_service.md](docs/implementing_email_service.md)

2. **Log Archival** (`fastapi_template/core/background_tasks.py:archive_old_activity_logs_task`)
   - **Current**: Logs "activity_logs_archived" but doesn't archive anything
   - **Action Required**: Implement archival strategy
   - **Guide**: [docs/implementing_log_archival.md](docs/implementing_log_archival.md)

3. **Report Generation** (`fastapi_template/core/background_tasks.py:generate_activity_report_task`)
   - **Current**: Logs "activity_report_generated" but doesn't generate reports
   - **Action Required**: Implement report generation and delivery
   - **Guide**: [docs/implementing_reports.md](docs/implementing_reports.md)

### HTTP Client Examples

The file `fastapi_template/core/http_client.py` contains **commented example patterns** (lines 61-253):
- These are reference implementations, not production code
- Uncomment and adapt when integrating with external services
- See [docs/service_integration_patterns.md](docs/service_integration_patterns.md) for integration guides

### Before Production Deployment

**Verify all placeholder implementations are replaced or removed:**

```bash
# Search for placeholder markers
grep -r "asyncio.sleep(0.1)" fastapi_template/

# If this returns results, you have unimplemented features
```

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
## What's Next?

Your FastAPI application is ready. Start building!

1. Create your first endpoint in `fastapi_template/api/`
2. Add your data models in `fastapi_template/models/`
<!-- COPIER:PROFILE-DEMO-BEGIN -->
3. Implement business logic in `fastapi_template/services/`
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
3. Keep business logic in its own modules, outside the route handlers
<!-- COPIER:PROFILE-MINIMAL-END -->
4. Write tests in `fastapi_template/tests/`
5. Deploy with confidence knowing tests pass and code is clean
