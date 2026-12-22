# Quick Start Guide

Welcome! This is a production-ready FastAPI template with a runnable-first architecture.

## Prerequisites

- Python 3.11+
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
DATABASE_URL=postgresql+asyncpg://app:app@localhost:5432/app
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

### 4. Run Database Migrations

```bash
uv run alembic upgrade head
```

### 5. Start Development Server

```bash
uv run fastapi dev fastapi_template/main.py
# Opens http://localhost:8000
# API docs: http://localhost:8000/docs
```

Verify the server is running by visiting http://localhost:8000/health in your browser.

---

## Configuration Options

All configuration is done via environment variables in `.env`. See [dotenv.example](dotenv.example) for the full list.

### Authentication

**Default**: Disabled (public API mode)

To enable authentication:
1. Set `AUTH_PROVIDER_TYPE` to your provider (ory, auth0, keycloak, cognito)
2. Configure `AUTH_PROVIDER_URL`, `AUTH_PROVIDER_ISSUER`, `JWT_PUBLIC_KEY`
3. Uncomment AuthMiddleware in `fastapi_template/main.py`

**Available Providers**: ory, auth0, keycloak, cognito

For provider-specific setup, see [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md#authentication)

**Test endpoints without authentication**:
```bash
curl http://localhost:8000/health
curl http://localhost:8000/ping
curl http://localhost:8000/docs
```

---

### Tenant mode

Fresh auth-disabled projects are configured for one public workspace
(`PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`). Every caller
acts as the same MEMBER. Use this only for local or standalone deployments;
it is not suitable for multi-user deployments. Startup creates the reserved
shared user, workspace and membership after migrations and reuses their stable
database IDs on restart.

Public mode is active wherever the rendered `.env` file is loaded, such as a
local `uv run` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read `.env`; set `PUBLIC_SINGLE_TENANT=true`,
`ENFORCE_TENANT_ISOLATION=false` and `AUTH_PROVIDER_TYPE=none` as environment
variables there.

Callers can read the workspace and upload documents. Organization creation and
document deletion are denied. Example without credentials:

```bash
curl -F 'file=@notes.txt' http://localhost:8000/documents
curl http://localhost:8000/documents/DOCUMENT_ID
```

Set `PUBLIC_SINGLE_TENANT=false` to opt out. Selecting `multi_tenant=true`
explicitly keeps tenant isolation enabled and omits the shared-actor code.
Complete Oathkeeper gateway trust also disables public mode, even with
`AUTH_PROVIDER_TYPE=none`. The shared actor does not satisfy dependencies that
require an authenticated principal.

An existing project cannot opt in by adding the key alone: builds generated with
authentication or `multi_tenant=true` do not define `PUBLIC_SINGLE_TENANT`, and
startup rejects unknown `.env` keys (`extra_forbidden`). First run
`copier update --data auth_enabled=false --data multi_tenant=false` (this needs a
`.copier-answers.yml`; otherwise regenerate the project), then add
`PUBLIC_SINGLE_TENANT=true` and set `ENFORCE_TENANT_ISOLATION=false` and
`AUTH_PROVIDER_TYPE=none`. Before switching to an authenticated or isolated
build, or rolling back, remove `PUBLIC_SINGLE_TENANT` from `.env` and restore
`ENFORCE_TENANT_ISOLATION=true`. The shared user and workspace rows remain in the
database after opting out.

For authenticated multi-tenant deployments, set `ENFORCE_TENANT_ISOLATION=true`
and enable authentication middleware.

**Tenant isolation**:

- Prevents User A from accessing Organization B's data
- Enforces tenant context from JWT claims
- Applies WHERE clauses to all database queries
- Protects documents, users, memberships, and custom data

Multi-tenant isolation requires authentication for full functionality.

For details, see [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md)

---

### Storage Provider

**Default**: Local storage (`STORAGE_PROVIDER=local`)

**Available Options**:

| Provider | Config | Requirements |
|----------|--------|--------------|
| Local | `STORAGE_PROVIDER=local` | None (development only) |
| AWS S3 | `STORAGE_PROVIDER=s3` | `pip install .[aws]` |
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

### Metrics (Prometheus)

**Default**: Enabled (`ENABLE_METRICS=true`)

**Access**: http://localhost:8000/metrics

Metrics include:
- User operations (users_created_total, users_updated_total)
- Organization operations (organizations_created_total)
- Document uploads (documents_uploaded_total)
- Database query duration
- HTTP request latency

---

## Running Tests

```bash
# Run all tests
uv run pytest fastapi_template/tests/ -v

# Run specific test file
uv run pytest fastapi_template/tests/test_users.py -v

# Run specific test
uv run pytest fastapi_template/tests/test_users.py::TestUserCRUD::test_create_user_success -v

# Run with coverage report
uv run pytest fastapi_template/tests/ --cov=fastapi_template --cov-report=html
```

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
4. **Review Security**: See [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md) if using multi-tenant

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
   DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/myapp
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

- [ ] Set `DEBUG=false` in `.env`
- [ ] Set `SECRET_KEY` to a random 32+ character value (don't commit to git)
- [ ] Enable authentication: uncomment AuthMiddleware
- [ ] Enable tenant isolation and authentication if using multi-tenant deployments
- [ ] Configure external PostgreSQL database (not local)
- [ ] Configure external storage (S3, Azure, GCS - not local filesystem)
- [ ] Set up SSL/TLS (use nginx reverse proxy)
- [ ] Configure logging level (info for production)
- [ ] Set up monitoring and alerting
- [ ] Run full test suite: `uv run pytest fastapi_template/tests/`
- [ ] Run security checks: `uv run ruff check . && uv run mypy .`
- [ ] Review API documentation at /docs endpoint
- [ ] Test all enabled features in staging environment

---

## Additional Resources

- **Configuration Reference**: [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md)
- **Tenant Isolation Details**: [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md)
- **Activity Logging**: [docs/activity_logging.md](docs/activity_logging.md)
- **Deployment Guide**: [docs/deployment.md](docs/deployment.md)
- **Testing Patterns**: [.claude/TEMPLATE-TESTING.md](.claude/TEMPLATE-TESTING.md)
- **Contributing**: See [CONTRIBUTING.md](CONTRIBUTING.md) if developing on this template

---

## Getting Help

If you encounter issues:

1. Check this Quick Start guide first
2. See [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md) for detailed setup
3. Check [docs/troubleshooting.rst](docs/troubleshooting.rst)
4. Review [.claude/README.md](.claude/README.md) for Claude Code integration
5. Check recent git commit messages: `git log --oneline -20`

---

## Background Tasks: Implementation Required

This template includes **placeholder background tasks** that require implementation before production use.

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

## What's Next?

Your FastAPI application is ready. Start building!

1. Create your first endpoint in `fastapi_template/api/`
2. Add your data models in `fastapi_template/models/`
3. Implement business logic in `fastapi_template/services/`
4. Write tests in `fastapi_template/tests/`
5. Deploy with confidence knowing tests pass and code is clean
