# FastAPI Microservice

A production-ready FastAPI microservice with async database access and comprehensive testing.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
It includes multi-tenant isolation.
<!-- COPIER:PROFILE-INTEGRATION-END -->

## What you get

- Async-only API and data access
- SQLModel models with UUID primary keys and timezone-aware timestamps
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- Alembic migrations with drift detection in tests
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- Alembic migrations, with scaffold tests for the first revision
<!-- COPIER:PROFILE-MINIMAL-END -->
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
  --data profile=ory
```

Each push to `main` runs application CI and template validation. The `copier`
branch updates only when both pass and a final check confirms `main` still
matches the validated commit. Maintainers can recover a failed or superseded
publication by dispatching **Publish Copier Template** from `main`; the same
checks still apply.

### Upstream skill drift PRs

**Upstream Skill Drift** checks package skills every Monday at 06:17 UTC and
can also run from **Actions → Upstream Skill Drift → Run workflow**. Dispatch
from `main`; runs from other branches do not publish. Discovery runs without a
publishing credential, and a clean result leaves the existing PR untouched.

Before the first drift PR, add `SKILL_DRIFT_TOKEN` under the repository's
**Settings → Secrets and variables → Actions**. Use a fine-grained token scoped
to this repository with **Contents: Read and write** and **Pull requests: Read
and write**. Keep the token dedicated to this workflow; do not reuse the Copier
publisher credential. It is required only when the workflow finds drift.

The workflow owns `bot/skill-drift` and updates its open PR against `main`,
using the existing `enhancement` label. The collision guard blocks a refresh
that overlaps a hand-authored skill such as `implement`; resolve ownership in
the repository before dispatching again.

If the selected PR or either remote branch changes during publication, the run
stops without changing PR metadata. A branch push can remain if a later
freshness check or PR operation fails. Inspect the PR and `bot/skill-drift`
branch before dispatching again from the current `main` commit.

### Available Variables

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `project_name` | string | required | Project name (e.g., "User Auth Service") |
| `project_slug` | string | auto | Python package name (lowercase with underscores) |
| `description` | string | "A FastAPI microservice" | Brief project description |
| `profile` | choice | standalone | `minimal`, `standalone`, `external` or `ory` |
| `cors_origins` | string | `http://localhost:5173` | Comma-separated browser origins allowed by FastAPI |

Profiles:

- `minimal`: FastAPI and PostgreSQL essentials; no demo data or authentication.
- `standalone`: demo APIs with one shared workspace and no sign-in.
- `external`: demo APIs and realtime with an external identity provider.
- `ory`: `external` plus bundled Ory infrastructure and admin endpoints.

A profile cannot be changed by `copier update`. A project generated before
profiles existed must pass one explicitly: `ory` if its provider was Ory,
`external` or `ory` if it otherwise used
authentication or tenant isolation, otherwise `standalone`.

Warning: Selecting standalone for a legacy public demo project can delete
template-managed files and directories such as `core/auth.py`, `api/users.py`
and `realtime/` if present. Commit or back up your work first. For the published
snapshot workflow, follow [Updating from Template](GETTING-STARTED.md#updating-from-template).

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
cp dotenv.example .env
uv run alembic upgrade head
uv run uvicorn fastapi_template.main:app --reload --log-config fastapi_template/core/logging.yaml
```

OpenAPI docs:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

The local React template serves Vite on `http://localhost:5173`, which is the
default FastAPI CORS origin. Set Copier's `cors_origins` answer when generating
a project, or edit `CORS_ALLOWED_ORIGINS` in `.env` for an existing project;
use comma-separated origins.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Socket.IO inherits this list unless `SOCKETIO_CORS_ORIGINS` is set.
<!-- COPIER:PROFILE-INTEGRATION-END -->
See the [stack contract](https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract)
for the API, React, worker, OpenAPI, and realtime defaults.

<!-- COPIER:PROFILE-ORY-BEGIN -->
## Generated Ory validation stack

The `ory` profile bundles Kratos and Oathkeeper v26.2.0 as a local reference
stack. Public registration stays disabled. Only HAProxy publishes two loopback
TLS ports: `ORY_EDGE_PORT` for the UI/API and `KRATOS_PORT` for Kratos browser
flows. Postgres, FastAPI, Kratos admin, Oathkeeper, JWKS, reports, and Mailpit
stay on the private Compose network. This does not configure production.

The edge serves UI traffic privately, removes `/api` once before Oathkeeper,
and preserves `/ws/socket.io/` for both polling and upgrades. It strips caller
identity and forwarding headers, rejects mixed or duplicate credentials, and
keeps unknown routes closed. Kratos uses a host-only HttpOnly Secure Lax cookie
with no parent `Domain`. Add `127.0.0.1 ory-gateway.test` to the local hosts
file and trust the generated local CA before opening the browser edge.

For existing Ory projects, changing `CORS_ALLOWED_ORIGINS` updates FastAPI and
the Socket.IO fallback only. Update the Kratos browser allowlist separately in
`k8s/kratos-config.yaml`; see the deployment guide for the full procedure.

Set runtime values before starting Compose. `POSTGRES_USER` and
`POSTGRES_PASSWORD` must use RFC 3986 unreserved characters because Compose
derives both database DSNs from them. `SECRETS_COOKIE` must contain at least
32 characters and `SECRETS_CIPHER` exactly 32. Keep these values in your
local environment or secret manager; preparation does not write them to files.
`OATHKEEPER_JWKS` must contain the private signing JWK set expected by the
Oathkeeper config.

```bash
uv sync --dev
export POSTGRES_USER=ory_reference
export POSTGRES_PASSWORD='<URL-safe local password>'
export SECRETS_COOKIE='<random local cookie key of at least 32 characters>'
export SECRETS_CIPHER='<exactly 32 characters>'
export GATEWAY_POLICY_TOKEN='<random policy caller secret of at least 32 characters>'
export KRATOS_REGISTRATION_TOKEN="$(openssl rand -hex 32)"
export OATHKEEPER_JWKS='<private JWK set supplied through a secret manager>'
./scripts/prepare-kratos.sh --reference
./scripts/prepare-kratos.sh --run --project-name fastapi-ory up --build --detach
```

Preparation validates and extracts the Kratos and Oathkeeper ConfigMaps, the
identity schema, access rules, and Postgres init SQL under `build/kratos/`.
It does not create or overwrite `kratos.env`, `app.env`, or secret files. Keep
any pre-existing local secret files protected and migrate their values into a
secret manager or environment before starting this stack. Set `KRATOS_PORT`
before preparation and startup to choose another loopback port.
The registration hook uses a separate `KRATOS_REGISTRATION_TOKEN` in the
`X-Kratos-Registration` header. Preparation can run without it, but starting
Kratos with the hook requires it. The app checks this credential before
provisioning an owner. The callback is available only on `machine-api`; the
public process has no admin routes and never receives callback tokens. Keep the
machine listener private to Kratos and Oathkeeper and deny both callback paths
at public ingress. Disabling self-service registration does not revoke this
callback's provisioning authority.

The public, operator and machine listeners run distinct factories from the same
image. `operator-api` is opt-in through the Compose `console` profile and only
serves `GET /_admin/platform/v1/me`, which returns HTTP 403 until F4 provides
operator authentication. Public customer OpenAPI stays in `../specs`; the
operator contract exports separately to `../private-specs/openapi.json`.
The browser edge is `https://ory-gateway.test:<ORY_EDGE_PORT>/`; Kratos public
flows use `https://ory-gateway.test:<KRATOS_PORT>/`. Both origins must match the
generated Kratos return URLs and CORS allowlist.

The reference app opts into `TRUST_GATEWAY_IDENTITY_HEADERS=true` only on the
private Compose network. This flag defaults to false for generated application
settings. Keep it false when callers can reach the app directly; enable it only
after a private gateway replaces caller-supplied `X-User-ID` and `X-Email`.
Oathkeeper clears these headers and credentials on public routes, explicitly
matches protected API route groups and socket transports, and denies `/_admin`
and `/metrics`. It validates either the browser cookie or an opaque native
Kratos session bearer through `whoami`; it never decodes or forwards the native
session token. A private POST policy check runs for every protected request.
Oathkeeper then mints an RS256 JWT with `kid`, issuer and explicit `api`
audience for FastAPI. The app checks `X-Selected-Org` against mapped-user
membership before every tenant action, even if optional tenant middleware is
off.

`GET /organizations` can discover membership-visible organization metadata
before selection, with `users: []` for each item. It expands members only for
the explicitly selected, validated organization. `GET /memberships` constrains
both rows and totals to the selected organization and the caller's membership.
The API scopes user reads itself: `GET /users` and `GET /users/{id}` expose only
the caller, plus the members of the selected organization when there is one. A
hidden user returns 404. This holds even when `ENFORCE_TENANT_ISOLATION` is
false.

Deploy the sanitizing gateway before setting the app trust flag. Roll back by
turning the flag off before reverting gateway rules.
`./scripts/test-kratos.sh` checks these paths against real Kratos sessions and
the pinned Oathkeeper v26.2.0, including caller header spoofing and upstream
header counts.

The companion React template login interface uses `VITE_ORY_SDK_URL` for its
public Kratos SDK URL and the `/login?flow=…` and `/registration?flow=…` routes.
Browser cookies and every return destination must match the configured
`cors_origins` answer. The shared profile has no public enrollment.

Run the isolated validation harness to bootstrap clean databases, verify the
pinned binaries and loaded configuration, exercise disabled and two-step
registration, and restart both stacks with persistent data:

```bash
./scripts/test-kratos.sh
```

The harness generates ephemeral runtime credentials in memory, routes courier
traffic only to its private Mailpit service, and removes only its own Compose
projects, volumes, custom app images, and temporary config. For a manually
started local stack, `docker compose ... down` preserves its Postgres volume; use
`down --volumes` only when deleting that reference database intentionally.

The private ``fastapi_template.gateway_operator`` command manages service
enrollment and invited users. Only the policy host needs the application
database and private Kratos admin API. A generic HTTP upstream enrolled for a
service needs neither Ory nor an application database. Keep the operator
connection separate from ``DATABASE_URL`` and set
``GATEWAY_OPERATOR_DATABASE_URL`` only in the operator's protected job:

```bash
export GATEWAY_OPERATOR_DATABASE_URL='postgresql+psycopg://gateway_op_<uuidhex>:<secret>@<private-db-host>/<database>?sslmode=verify-full'
export KRATOS_ADMIN_URL='http://<private-kratos-admin>:4434'
export GATEWAY_AUDIT_REFERENCE_KEY='<secret-from-your-secret-manager>'
uv run python -m fastapi_template.gateway_operator enroll api
uv run python -m fastapi_template.gateway_operator invite user@example.com
uv run python -m fastapi_template.gateway_operator activate <subject-uuid>
uv run python -m fastapi_template.gateway_operator map-user <subject-uuid>
uv run python -m fastapi_template.gateway_operator revoke api <subject-uuid>
uv run python -m fastapi_template.gateway_operator restore api <subject-uuid>
```

Provision one non-reassigned ``gateway_op_<32 lowercase UUID hex digits>``
Postgres login per operator. Grant it direct membership in
``gateway_policy_operators`` and only the required table access. Use direct
certificate-verified TLS and SCRAM authentication; do not use the shared app,
migration, service or pooler identity. Gateway roles are private policy rows,
not Kratos traits, and service admission does not create tenant membership.
The invitation operation creates a passwordless identity and returns a
one-time, expiring recovery code/link once to the protected operator channel.
The invited person sets a password and verifies the email before an operator
activates the subject. ``map-user`` then creates and links an application user,
or links an existing one with ``--user-id``; without a mapping the application
refuses the account, and mapping creates no tenant membership. Public
registration remains disabled. ``reinvite`` and
``recover`` are refused until the previous one-hour recovery code has expired,
because Kratos does not revoke it. No access is restored while a session
revocation is outstanding. ``reactivate`` of a disabled subject always revokes
sessions first, so a sign-in made while the account was recovering does not
survive it. The CLI needs ``KRATOS_ADMIN_URL`` for every
command that reaches Kratos and ``GATEWAY_AUDIT_REFERENCE_KEY`` for ``cancel``.
``reconcile`` with no intent ID lists unfinished remote work. Results go to
stdout and ECS log events to stderr.

Every request and Socket.IO handshake checks current policy. Revocation closes
existing reference-stack sockets on each replica within 60 seconds, including
idle sockets. Long-lived upstreams need the same bounded local renewal on every
replica; otherwise deny their upgrades and streams at ingress. See
``docs/DEPLOYMENT.md`` for login provisioning, audit lookup, migration and
backup practice, and uncertain remote-operation reconciliation.

<!-- COPIER:PROFILE-ORY-END -->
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

Configuration is driven by environment variables (see `dotenv.example`).
Key values:

- `DATABASE_URL`: async SQLAlchemy URL, e.g. `postgresql+psycopg://app:app@localhost:5432/app`
- `APP_NAME`, `ENVIRONMENT`
- `ENABLE_METRICS`, `SQLALCHEMY_ECHO`
- Pagination defaults: `PAGINATION_PAGE_SIZE`, `PAGINATION_PAGE_SIZE_MAX`

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### Standalone shared workspace

Every caller of the standalone profile acts as the same MEMBER in one shared
workspace (`PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`). Use
it for local or standalone deployments only, behind an access-controlled
network edge; it is not suitable for multi-user deployments. Startup creates
the reserved shared user, workspace and membership after migrations and reuses
their stable database IDs on restart.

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
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
This project has no authentication or tenant isolation. Protect exposed
endpoints at the network edge.

<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Authentication and tenant isolation

The external and ory profiles keep `ENFORCE_TENANT_ISOLATION=true` and have no
anonymous fallback. Enable the authentication and tenant middleware before
deployment.

**Tenant isolation**:

- Prevents User A from accessing Organization B's data
- Enforces tenant context from JWT claims
- Applies WHERE clauses to all database queries
- Protects documents, users, memberships, and custom data

The users routes reject `X-User-ID` and `X-Email` unless
`TRUST_GATEWAY_IDENTITY_HEADERS=true` is set explicitly; provider settings and
Oathkeeper JWT verifier settings do not enable this header trust. Existing
deployments that rely on gateway identity headers must opt in after securing
the path to the backend. Keep the backend reachable only through that gateway,
strip every caller-supplied `X-User-ID` and `X-Email`, and inject both from the
authenticated identity. `X-Selected-Org` remains subject to backend membership
validation. The setting cannot verify network topology.

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Logging

Logging is configured **only** via `fastapi_template/core/logging.yaml` and is ECS JSON.
The runtime entrypoint (`scripts/start.sh`) uses `--log-config` and does not
apply its own log level overrides.

The default level is `debug`. Set `LOG_LEVEL` before startup to change the
threshold; Uvicorn reads it while loading `fastapi_template/core/logging.yaml`.

## Database model behavior

- All tables use UUID primary keys with `gen_random_uuid()` defaults.
- `created_at` and `updated_at` are timezone-aware.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `updated_at` is maintained by a Postgres trigger, not by ORM code.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- Minimal ships no `updated_at` trigger or `set_updated_at()` function. Add both
  through an autogenerated migration before relying on `updated_at` to advance.
<!-- COPIER:PROFILE-MINIMAL-END -->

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
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `GET /organizations`
- `POST /organizations`
- `GET /organizations/{organization_id}`
- `PATCH /organizations/{organization_id}`
- `DELETE /organizations/{organization_id}`
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `GET /users`
- `POST /users`
- `GET /users/{user_id}`
- `PATCH /users/{user_id}`
- `DELETE /users/{user_id}`
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `GET /memberships`
- `POST /memberships`
- `DELETE /memberships/{membership_id}`
<!-- COPIER:PROFILE-DEMO-END -->
- `GET /metrics` (internal-only via infra)

<!-- COPIER:PROFILE-DEMO-BEGIN -->
List endpoints use `fastapi-pagination` and return `Page` responses with stable
ordering by `created_at`.
<!-- COPIER:PROFILE-DEMO-END -->

## Health and metrics

- `/health` validates DB connectivity with a short timeout and returns 503 on
  failure.
- `/healthz` is a DB-independent liveness check for the Kubernetes
  livenessProbe — always returns 200 if the process is responsive.
- `/metrics` exports Prometheus metrics (intended for internal networking only).

## Tests
<!-- COPIER:PROFILE-DEMO-BEGIN -->

Tests use `pytest-docker` to launch Postgres (`tests/docker-compose.yml`) and
`pytest-alembic` to ensure schema drift is caught.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->

Tests use `pytest-docker` to launch Postgres (`tests/docker-compose.yml`).
<!-- COPIER:PROFILE-MINIMAL-END -->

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
uv run pytest fastapi_template/tests/integration/test_health.py --no-cov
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
<!-- COPIER:PROFILE-DEMO-BEGIN -->
rules, and design invariants. Quick orientation: routers in
`fastapi_template/api/`, business logic in `fastapi_template/services/`,
SQLModel models in `fastapi_template/models/`, engine/session + Alembic
registry in `fastapi_template/db/`.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
rules, and design invariants. Quick orientation: routers in
`fastapi_template/api/`, SQLModel models in `fastapi_template/models/`,
engine/session + Alembic registry in `fastapi_template/db/`.
<!-- COPIER:PROFILE-MINIMAL-END -->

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
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- UUID primary keys; DB-managed `updated_at`.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- UUID primary keys; DB-managed insert timestamps.
<!-- COPIER:PROFILE-MINIMAL-END -->
- ECS JSON logging from `logging.yaml`.
- k3d + DevSpace for local Kubernetes.

## How to add a model/endpoint (summary)

1. Create the SQLModel table + schemas in `fastapi_template/models/`.
2. Import the model in `fastapi_template/db/base.py` so Alembic sees it.
3. Generate a migration via `alembic revision --autogenerate`.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
4. Add service helpers in `fastapi_template/services/`.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
4. Keep business logic in its own modules.
<!-- COPIER:PROFILE-MINIMAL-END -->
5. Add endpoints in `fastapi_template/api/`.
6. Add tests under `fastapi_template/tests/`.

## Troubleshooting (quick hits)

- Missing tables in tests: ensure the model is imported in `fastapi_template/db/base.py`.
- DevSpace can't find pods: check image selector and run `devspace build`.
- Logs look wrong: `fastapi_template/core/logging.yaml` is the single source of truth.

## Notes

<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- Authentication is intentionally excluded from the `minimal` profile. Use a
  separate auth service (e.g. Ory) and integrate via API gateway or shared
  identity flow.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
- Authentication is intentionally excluded from the `standalone` profile. Use a
  separate auth service (e.g. Ory) and integrate via API gateway or shared
  identity flow.
<!-- COPIER:PROFILE-STANDALONE-END -->
- `scripts/ensure-db-secret.sh` creates the `postgres-secret` Kubernetes Secret
  with a generated password and leaves an existing Secret unchanged. See the
  [Kubernetes deployment guide](docs/DEPLOYMENT.md#2-create-kubernetes-secret)
  for placing that credential in the application Secret used by migrations and pods.
