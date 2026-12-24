# FastAPI Microservice

A production-ready FastAPI microservice with async database access, multi-tenant isolation, and comprehensive testing.

## What you get

- Async-only API and data access
- SQLModel models with UUID primary keys and timezone-aware timestamps
- Alembic migrations with drift detection in tests
- Postgres 18 (dev/test), psycopg 3 driver (async)
- ECS JSON logging via `logging.yaml`
- `/health`, `/healthz`, `/ping`, and `/metrics` endpoints
- Pagination via `fastapi-pagination`
- Local Kubernetes dev with k3d + DevSpace
- Non-root container image

## Requirements

- Python 3.14.x
- [uv](https://docs.astral.sh/uv/)
- Docker
- k3d, kubectl, and DevSpace (for the default local dev flow)

<!-- COPIER:MAINTAINER-BEGIN -->
## Create New Project from Template

Use [Copier](https://copier.readthedocs.io/) to generate a new project:

Review the template source before using `--trust`; it allows Copier to execute
task code from the template. Without `--data project_name=...`, Copier prompts
for the human-readable project name and derives `project_slug` from it.

### Quick Start

```bash
# Install Copier
pipx install copier

# Generate project with defaults
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-project

# Generate with custom options
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-project \
  --data project_name="My API Service" \
  --data auth_enabled=true \
  --data auth_provider=ory
```

Each push to `main` runs application CI and template validation. The `copier`
branch updates only when both pass and a final check confirms `main` still
matches the validated commit. Maintainers can recover a failed or superseded
publication by dispatching **Publish Copier Template** from `main`; the same
checks still apply.

### Available Variables

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `project_name` | string | required | Project name (e.g., "User Auth Service") |
| `project_slug` | string | auto | Python package name (lowercase with underscores) |
| `description` | string | "A FastAPI microservice" | Brief project description |
| `port` | int | 8000 | Development server port |
| `auth_enabled` | bool | false | Enable authentication middleware |
| `auth_provider` | choice | none | Auth provider: none, ory, auth0, keycloak, cognito |
| `multi_tenant` | bool | follows `auth_enabled` | Enable multi-tenant isolation |
| `storage_provider` | choice | local | Storage: local, s3, azure, gcs |
| `cors_origins` | string | "http://localhost:3000" | CORS allowed origins |
| `enable_metrics` | bool | true | Enable Prometheus /metrics endpoint |
| `enable_activity_logging` | bool | true | Enable audit trail logging |

### Troubleshooting Template Generation

**"Invalid template" error:**
- Ensure you're using `--vcs-ref copier` to pull from the template branch

**Generated code has syntax errors:**
- Report issue at https://github.com/mattwwarren/fastapi-template/issues

**Missing template variables:**
- Run `copier copy` without `--defaults` to see all prompts
<!-- COPIER:MAINTAINER-END -->

---

## Quickstart (local)

```bash
uv sync --dev
cp .env.example .env
uv run alembic upgrade head
uv run uvicorn fastapi_template.main:app --reload --log-config fastapi_template/core/logging.yaml
```

OpenAPI docs:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

## Local Kratos registration

The optional Compose stack runs native Kratos password registration against this
project's runtime API and a disposable Postgres database. It needs Docker Compose
v2, Python, `uv`, `curl`, and `jq`. From the project root:

```bash
uv sync --dev
./scripts/prepare-kratos.sh
docker compose --project-name fastapi-kratos --file compose.kratos.yaml up --build --detach
```

The preparation step reads the Kubernetes ConfigMaps, writes local config under
the ignored `build/kratos/` directory, and creates private Kratos secrets there.
It reuses those secrets until reset. Keep that directory on this machine; do not
commit or share its environment file. Only the Kratos public API is published,
on `127.0.0.1:4433`; the API, Postgres, and Kratos admin API stay on the private
Compose network. This stack supports native password registration only. It does
not provide a browser UI, email delivery, or Oathkeeper.

Register one synthetic local identity with the native API flow:

```bash
flow_id=$(curl --fail --silent --show-error \
  -H 'Accept: application/json' \
  http://127.0.0.1:4433/self-service/registration/api | jq -r '.id')
curl --fail --silent --show-error \
  -H 'Accept: application/json' -H 'Content-Type: application/json' \
  --data '{"method":"password","password":"local-only-test-password-47","traits.email":"kratos-local@example.com"}' \
  "http://127.0.0.1:4433/self-service/registration?flow=${flow_id}" \
  | jq '{identity_id: .identity.id, session_created: (.session_token | type == "string")}'
```

Check that Kratos's identity UUID maps to one application user, owner
membership, and organization:

```bash
docker compose --project-name fastapi-kratos --file compose.kratos.yaml \
  exec -T postgres psql -U app -d app -c \
  "SELECT u.email, u.name, m.role, o.name AS organization
   FROM app_user AS u
   JOIN membership AS m ON m.user_id = u.id
   JOIN organization AS o ON o.id = m.organization_id
   WHERE u.kratos_identity_id = '<identity-uuid-from-response>';"
```

Follow startup logs with:

```bash
docker compose --project-name fastapi-kratos --file compose.kratos.yaml \
  logs -f fastapi-template kratos
```

Stop services with the same Compose project and `down`; Postgres data remains
for another startup. Set `KRATOS_PORT` before preparation and startup to publish
the public API on a different loopback port. To reset the disposable database
and its local secrets, run:

```bash
docker compose --project-name fastapi-kratos --file compose.kratos.yaml down --volumes --remove-orphans
rm -rf build/kratos
```

The CI/local integration harness runs both named and missing-name registration,
checks the committed database rows, restarts the stack to confirm persisted
startup, and removes only its own Compose project, image, and temporary config:

```bash
./scripts/test-kratos.sh
```

## Quickstart (k3d + DevSpace)

This is the default workflow for local Kubernetes:

```bash
devspace build
devspace dev -p dev
```

Project slug sets cluster, namespace, and image defaults (lowercase, underscores
to hyphens, edge separators trimmed). Use DNS-safe overrides for existing
resources and check `CLUSTER_NAME` before teardown.

Local logging defaults to `debug`. Set `LOG_LEVEL` before starting DevSpace to
change the log threshold; Uvicorn reads it when loading the shipped logging
configuration.

```bash
export CLUSTER_NAME=my-existing-cluster
export NAMESPACE=my-existing-namespace
export IMAGE_NAME=my-api
export IMAGE_TAG=dev
export APP_NAME=fastapi_template
export ENVIRONMENT=dev
export LOG_LEVEL=debug
export POSTGRES_DB=app
export POSTGRES_USER=app
export POSTGRES_PASSWORD=app
```

### DevSpace helpers

```bash
devspace run alembic-revision -- "initial"
devspace run alembic-upgrade
devspace run k3d-down
```

## Configuration

Configuration is driven by environment variables (see `.env.example`).
Key values:

- `DATABASE_URL`: async SQLAlchemy URL, e.g. `postgresql+psycopg://app:app@localhost:5432/app`
- `APP_NAME`, `ENVIRONMENT`
- `ENABLE_METRICS`, `SQLALCHEMY_ECHO`
- Pagination defaults: `PAGINATION_PAGE_SIZE`, `PAGINATION_PAGE_SIZE_MAX`

### Auth-disabled single-tenant generation

When `auth_enabled=false` and `multi_tenant=false`, fresh generated projects
are configured for public single-tenant mode. Every caller shares one workspace and acts
as its default MEMBER. This mode suits local or standalone use; it is not
suitable for multi-user deployments.

Public mode is active wherever the rendered `.env` file is loaded, such as a
local `uv run` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read `.env`; set `PUBLIC_SINGLE_TENANT=true`,
`ENFORCE_TENANT_ISOLATION=false` and `AUTH_PROVIDER_TYPE=none` as environment
variables there.

After migrations run, startup creates the shared actor, workspace and MEMBER
relationship. The reserved email `shared-actor@example.com` identifies the
actor. Database-generated IDs stay stable across restarts. Concurrent workers
coordinate through the unique email constraint. Startup logs the active mode;
conflicting or partially provisioned records fail startup without being
rewritten. Run `alembic upgrade head` before starting the app; startup fails on
an unmigrated database.

Callers can read the shared workspace and upload documents. They cannot create
organizations or delete documents. For example:

```bash
curl -F 'file=@notes.txt' http://localhost:8000/documents
curl http://localhost:8000/documents/DOCUMENT_ID
```

Set `PUBLIC_SINGLE_TENANT=false` to opt out in an eligible generated project.
Choosing `multi_tenant=true` explicitly keeps tenant isolation enabled and
omits the shared-actor implementation. Configured Oathkeeper gateway trust also
disables public mode, even when `AUTH_PROVIDER_TYPE=none`. The shared actor
provides tenant context only; dependencies requiring an authenticated principal
still require authentication middleware and a real authenticated user.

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

## Logging

Logging is configured **only** via `fastapi_template/core/logging.yaml` and is ECS JSON.
The runtime entrypoint (`scripts/start.sh`) uses `--log-config` and does not
apply its own log level overrides.

The default level is `debug`. Set `LOG_LEVEL` before startup to change the
threshold; Uvicorn reads it while loading `fastapi_template/core/logging.yaml`.

## Database model behavior

- All tables use UUID primary keys with `gen_random_uuid()` defaults.
- `created_at` and `updated_at` are timezone-aware.
- `updated_at` is maintained by a Postgres trigger, not by ORM code.

### Model registration for Alembic

Alembic autogenerate uses `SQLModel.metadata`. The module `fastapi_template/db/base.py`
imports every model that should be included in migrations. When you add a new
SQLModel table, **also add it to `fastapi_template/db/base.py`** so Alembic can detect it.

## Database migrations

```bash
alembic upgrade head
```

Never hand-write migrations. Always use:

```bash
alembic revision --autogenerate -m "your message"
```

`init_db()` is test-only; production and local dev should always run Alembic.

## API endpoints

- `GET /health`
- `GET /healthz`
- `GET /ping`
- `GET /organizations`
- `POST /organizations`
- `GET /organizations/{organization_id}`
- `PATCH /organizations/{organization_id}`
- `DELETE /organizations/{organization_id}`
- `GET /users`
- `POST /users`
- `GET /users/{user_id}`
- `PATCH /users/{user_id}`
- `DELETE /users/{user_id}`
- `GET /memberships`
- `POST /memberships`
- `DELETE /memberships/{membership_id}`
- `GET /metrics` (internal-only via infra)

List endpoints use `fastapi-pagination` and return `Page` responses with stable
ordering by `created_at`.

## Health and metrics

- `/health` validates DB connectivity with a short timeout and returns 503 on
  failure.
- `/healthz` is a DB-independent liveness check for the Kubernetes
  livenessProbe — always returns 200 if the process is responsive.
- `/metrics` exports Prometheus metrics (intended for internal networking only).

## Tests

Tests use `pytest-docker` to launch Postgres (`tests/docker-compose.yml`) and
`pytest-alembic` to ensure schema drift is caught.

### Running the Test Suite

**Always run tests from the project root** (where `pyproject.toml` is located):

```bash
# From project root - pytest-docker starts Postgres automatically
uv run pytest
```

**Run with coverage**:

```bash
uv run pytest --cov
```

**Run specific test file**:

```bash
uv run pytest fastapi_template/tests/test_health.py
```

`pytest-docker` will automatically:
- Start a Postgres container from `tests/docker-compose.yml`
- Wait for it to be ready
- Run migrations via Alembic
- Clean up after tests finish

### Troubleshooting Tests

**"No 'script_location' key found in configuration"**
→ You're running pytest from the wrong directory. Run from project root where `pyproject.toml` is located.

**"Cannot connect to Docker daemon"**
→ Docker is not running. Start Docker and try again. `pytest-docker` requires Docker to launch the database container.

## Code quality

```bash
uv run ruff check
uv run mypy fastapi_template
uv run pre-commit run --all-files
```

## Project layout

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full directory map, layering
rules, and design invariants. Quick orientation: routers in
`fastapi_template/api/`, business logic in `fastapi_template/services/`,
SQLModel models in `fastapi_template/models/`, engine/session + Alembic
registry in `fastapi_template/db/`.

## Documentation (Sphinx)

Build the full docs locally:

```bash
uv run sphinx-build -b html docs docs/_build/html
```

Key docs live in `docs/`:

- `docs/conventions.rst`
- `docs/howto_add_feature.rst`
- `docs/troubleshooting.rst`
- `docs/decision_log.rst`
- `docs/architecture.rst`

## Decision log (summary)

(The full, maintained invariant list lives in
[ARCHITECTURE.md](ARCHITECTURE.md); this is the historical summary.)

- Async-only API + DB access.
- SQLModel + Alembic for schema lifecycle.
- UUID primary keys; DB-managed `updated_at`.
- ECS JSON logging from `logging.yaml`.
- k3d + DevSpace for local Kubernetes.

## How to add a model/endpoint (summary)

1. Create the SQLModel table + schemas in `fastapi_template/models/`.
2. Import the model in `fastapi_template/db/base.py` so Alembic sees it.
3. Generate a migration via `alembic revision --autogenerate`.
4. Add service helpers in `fastapi_template/services/`.
5. Add endpoints in `fastapi_template/api/`.
6. Add tests under `fastapi_template/tests/`.

## Troubleshooting (quick hits)

- Missing tables in tests: ensure the model is imported in `fastapi_template/db/base.py`.
- DevSpace can't find pods: check image selector and run `devspace build`.
- Logs look wrong: `fastapi_template/core/logging.yaml` is the single source of truth.

## Notes

- Authentication is intentionally excluded. Use a separate auth service (e.g.
  Ory) and integrate via API gateway or shared identity flow.
- Kubernetes manifests are currently static for Postgres credentials; update
  `k8s/postgres-secret.yaml` if you change these values.
