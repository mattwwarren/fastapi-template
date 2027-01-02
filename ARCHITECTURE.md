# Architecture

This document describes how the FastAPI project is put together: the layering
rules, the request lifecycle, the cross-cutting subsystems, and the invariants
that keep projects consistent. For "how do I run it" see
[README.md](README.md); for "how do I add a feature" see
[docs/howto_add_feature.rst](docs/howto_add_feature.rst).

<!-- COPIER:MAINTAINER-BEGIN -->
## The template model: runnable-first

The repository is **directly runnable Python** on `main`. There is no Jinja
templating in the core source; Copier variables only shape config files and
which features ship enabled.

- `main` branch — runnable package (`fastapi_template/`), full test suite,
  instant edit-test loop.
- `copier` branch — generated artifact. `scripts/templatize.sh` (run by the
  `publish-template.yml` GitHub Actions workflow) rewrites `fastapi_template`
  to `{{ project_slug }}` and publishes.
- Production instances are generated with
  `copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust` and
  kept in sync via `copier update`. Review the template source before using
  `--trust`, which allows Copier to execute template task code. Copier prompts
  for `project_name` unless supplied with `--data project_name=...`, then
  derives `project_slug` from it.

One Copier question, `profile` (`minimal`, `standalone`, `external`, `ory`),
selects features; the other questions are project metadata.
`scripts/template_profiles.py` turns `COPIER:PROFILE-*` markers and its path
lists into Jinja during templatization. Demo features ship in every profile but
`minimal`; provider authentication and realtime ship in `external` and `ory`;
admin endpoints and Ory infrastructure ship only in `ory`. In the runnable
template the authenticated middleware examples remain commented out in
`main.py`.

<!-- COPIER:MAINTAINER-END -->

## Layering

```
HTTP request
    │
    ▼
# COPIER:PROFILE-INTEGRATION-BEGIN
Middleware stack (logging → rate limit → [auth] → [tenant] → CORS)
# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-STANDALONE-BEGIN
Middleware stack (logging → rate limit → [tenant] → CORS)
# COPIER:PROFILE-STANDALONE-END
# COPIER:PROFILE-MINIMAL-BEGIN
Middleware stack (logging → rate limit → CORS)
# COPIER:PROFILE-MINIMAL-END
    │
    ▼
api/          routers — HTTP concerns only: routing, status codes,
    │         serialization, pagination, transaction ownership
    ▼
# COPIER:PROFILE-DEMO-BEGIN
services/     business logic and data access helpers — flush, never commit
    │
    ▼
# COPIER:PROFILE-DEMO-END
models/       SQLModel tables + Pydantic schemas (Create/Read/Update)
    │
    ▼
db/           async engine, session dependency, Alembic model registry
    │
    ▼
Postgres 18 (psycopg 3, async)
```

The dependency direction is strictly downward. Two rules carry most of the
weight:

<!-- COPIER:PROFILE-DEMO-BEGIN -->
1. **Request code owns the transaction.** Services call `session.flush()` so
   IDs and constraint errors surface early. Undecorated endpoints commit once;
   endpoints with `log_activity_decorator` rely on the wrapper to stage activity
   and commit once after the handler returns. `db/session.py:get_session` does
   not commit on success and rolls back and re-raises on exceptions.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
1. **Request code owns the transaction.** Call `session.flush()` when IDs and
   constraint errors must surface early. Endpoints commit once.
   `db/session.py:get_session` does not commit on success and rolls back and
   re-raises on exceptions.
<!-- COPIER:PROFILE-MINIMAL-END -->
2. **No business logic in `api/`.** Routers translate HTTP ↔ domain calls
   (including mapping `IntegrityError` to 409, validation to 422) and nothing
   else.

### Directory map

- `fastapi_template/main.py` — app factory, lifespan, middleware stack,
  global exception handlers
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- `fastapi_template/api/` — health and ping routers, composed in
  `api/routes.py`
- `fastapi_template/models/` — `base.py` defines `TimestampedTable`
- `fastapi_template/db/` — engine/session factories, retry decorator,
  `base.py` model registry for Alembic
- `fastapi_template/core/` — configuration, logging, metrics, tracing,
  pagination
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `fastapi_template/api/` — one router per resource (`organizations`,
  `memberships`, `documents`, `health`, `ping`), composed in `api/routes.py`
- `fastapi_template/services/` — CRUD/business helpers per resource
- `fastapi_template/models/` — SQLModel tables and schemas; `base.py`
  defines `TimestampedTable`; `shared.py` holds cross-resource schemas to
  break circular imports
- `fastapi_template/db/` — engine/session factories, retry decorator,
  `base.py` model registry for Alembic
- `fastapi_template/core/` — cross-cutting subsystems (tenants, permissions,
  logging, metrics, storage, activity logging, pagination)
- `fastapi_template/cache/` — Redis caching package
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `users` and `realtime_schemas` routers in `api/`; `core/auth.py`,
  `core/background_tasks.py` and `core/http_client.py`
- `fastapi_template/realtime/` — Socket.IO server, event contracts
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
- `fastapi_template/operator_api.py` — private console contract and operator factory
- `fastapi_template/machine_api.py` and `api/admin.py` — Ory machine callback factory and routes
<!-- COPIER:PROFILE-ORY-END -->
- `alembic/` — migrations (generated artifacts, never hand-edited)
- `k8s/`, `devspace.yaml`, `Dockerfile` — deployment surface

## Application configuration and lifecycle

`fastapi_template.main:create_app(settings=None)` returns the public FastAPI app.
When settings are omitted, the factory uses the existing module-level default;
an explicit `Settings` object is kept on `app.state.settings`. Middleware,
router setup, optional metrics, lifespan startup and request database sessions
all use that same object. The module still exports `app = create_app()` for
the existing Uvicorn and OpenAPI targets. Tests that need a different
configuration should create an app with `create_app(test_settings)` and attach
worker database resources to that app, rather than changing the exported app
or module-level settings.

<!-- COPIER:PROFILE-ORY-BEGIN -->
`operator_api.create_operator_app` and `machine_api.create_machine_app` each
create an independent private app with its own settings, engine and session
maker. They share `app_runtime` for startup, disposal, tracing and HTTP error
handlers. Operator mounts only hidden infrastructure health probes and
`GET /_admin/platform/v1/me`; machine mounts the two Ory callbacks. Neither
private app mounts customer routes, customer middleware, metrics, sockets,
served OpenAPI or docs. Compose runs all factories from one image; operator
and machine each have separate internal networks and credentials.

The public factory never registers an `/_admin` operation. A narrow public
middleware returns 404 for the decoded first path segment `_admin` before CORS
can answer a preflight. The public OpenAPI exporter remains public-only. The
operator schema has its own exporter and private output directory.
<!-- COPIER:PROFILE-ORY-END -->

`main.py` uses the lifespan context manager (not deprecated `on_event`):

1. **Validate configuration** — the selected app settings' `validate_config()`
   fails fast on misconfiguration and logs non-fatal warnings.
2. **Create DB engine + session maker into `app.state`** — pool settings come
   from `PoolConfig` (a frozen, validated Pydantic model). Connectivity is
   verified with `SELECT 1`; startup aborts if the database is unreachable.
3. On shutdown: dispose the engine pool.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
After the database check, the lifespan also creates the optional Redis client
and closes it on shutdown. If `REDIS_URL` is unset or Redis is unreachable,
cache operations degrade to silent no-ops.

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
After the database check, the lifespan also mounts
Socket.IO at `/ws` (`realtime/server.py`).

<!-- COPIER:PROFILE-INTEGRATION-END -->
`db/session.py` also keeps module-level `engine` / `async_session_maker`
globals for background work without an HTTP request context. HTTP and websocket
sessions come from the maker created by the current app lifespan at
`connection.app.state.async_session_maker`.

## Request lifecycle

Middleware executes in reverse order of addition (last added runs first).
Verified request flow for the active stack:

1. **LoggingMiddleware** — extracts/generates `X-Request-ID`, stores
   `request_id` (and post-auth `user_id`/`org_id`) in ContextVars so every
   log line in the request carries the context via
   `get_logging_context()`
2. **AsyncRateLimitMiddleware** — SlowAPI default limits of 100 requests per
   minute and 2,000 per hour, keyed by remote address and URL path. With the
   locked FastAPI 0.141.1 and SlowAPI 0.1.10 versions, middleware handler
   lookup only resolves matching top-level routes that expose an `endpoint`.
   The directly registered `/openapi.json`, `/docs`, `/docs/oauth2-redirect`,
   and `/redoc` routes receive the defaults. Routes added through included
   routers, and mounted ASGI applications such as `/metrics`, are skipped by
   this default lookup. Explicit SlowAPI route decorators still apply their
   own declared limits. Verify enforcement on intended public routes and
   arrange edge enforcement where needed.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

   The Socket.IO mount at `/ws` is also skipped by the default lookup.
<!-- COPIER:PROFILE-INTEGRATION-END -->

   Storage follows the `REDIS_URL` convention: set → Redis-backed, shared
   across replicas/workers; unset → in-process memory (per-worker only), with
   a startup warning. Redis outages use SlowAPI's in-process fallback with
   the same default limits after the configured socket timeouts expire.
3. **CORSMiddleware** — explicit method/header lists, configured origins
4. Route handler, with dependencies injected

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
**AuthMiddleware** (JWT validation for Ory/Auth0/Keycloak/Cognito, populates
`request.state.user`) and **TenantIsolationMiddleware** (requires auth) are
documented manual integrations. Beware the reverse-execution rule when placing
them: the narrative comments in `main.py` describe the intended order (logging
→ auth → tenant), which requires adding them in the opposite order.

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### Standalone shared workspace

The standalone profile sets `PUBLIC_SINGLE_TENANT=true` and
`ENFORCE_TENANT_ISOLATION=false` and registers tenant middleware for one shared
actor. Existing `.env` files are preserved by Copier updates.

Public mode is active wherever the rendered `.env` file is loaded, such as a
local `uv run` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read `.env`; set `PUBLIC_SINGLE_TENANT=true`,
`ENFORCE_TENANT_ISOLATION=false` as environment variables there.

After migrations, startup uses a PostgreSQL transaction to insert a reserved
unlinked user (`shared-actor@example.com`), a `Standalone workspace`, and one
`MEMBER` relationship. A unique-email insert serializes concurrent workers;
subsequent startups verify and reuse the same database IDs. Startup rejects
missing, linked, renamed, elevated, or extra membership records without
repairing them, and logs once for each successful application startup. Run
`alembic upgrade head` before starting the app; startup fails on an unmigrated
database.

Every anonymous caller shares that actor and workspace. Reads are limited to
the designated organization, and document upload is the only shared write.
Organization creation and document deletion are denied. Middleware checks the
full membership set on every request. Organization and membership list routes
and organization detail recheck within a `REPEATABLE READ` request transaction;
document upload and download do the same before database or storage access.
The fixed organization filter keeps an in-flight response within the
authorization snapshot even if another membership is granted concurrently.
This mode is intended for local or standalone use and is unsuitable for
multi-user deployments.

`PUBLIC_SINGLE_TENANT=false` opts out. Complete Oathkeeper JWT trust settings
disable the public path; partial trust settings remain configuration errors. The
shared actor provides tenant context, never an authenticated principal, so
principal dependencies still require authentication and a real user.

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Standard endpoint dependencies

- `SessionDep` — request-scoped `AsyncSession`
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `CurrentUserDep` / `CurrentUserFromHeaders` — authenticated principal
<!-- COPIER:PROFILE-INTEGRATION-END -->
- `TenantDep` — tenant context (see below)
- `ParamsDep` — pagination params (`fastapi-pagination`; list endpoints
  return `Page` with stable `created_at` ordering)

<!-- COPIER:PROFILE-DEMO-END -->
### Error contract

Global exception handlers in `main.py` guarantee a uniform error envelope:

```json
{ "status_code": 422, "error_code": "VALIDATION_ERROR", "message": "...", "details": [...] }
```

- `RequestValidationError` / Pydantic `ValidationError` → 422
- `ValueError` → 400 `INVALID_VALUE`; `TypeError` → 400 `INVALID_TYPE`
- Anything else → 500 `INTERNAL_ERROR`, fully logged server-side, sanitized
  message to the client

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Security model

Each layer is fail-closed:

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- **Authentication** (`core/auth.py`) — JWT middleware + dependencies;
  provider-agnostic via configuration. The Ory gateway variant has two
  separate backend contracts: HTTP `CurrentUserFromHeaders` consumes
  Oathkeeper identity headers, while the optional `AuthMiddleware` validates
  bearer JWTs. Both resolve the verified external identity to an application
  `User.id` before constructing `CurrentUser`. Kratos UUIDs use
  `app_user.kratos_identity_id`; direct provider subjects use an exact
  `(issuer, subject)` row in `provider_identity`. `CurrentUser.id`, ownership,
  membership and `user_id` audit fields always use the application UUID.
  `CurrentUser.subject` and `CurrentUser.issuer` preserve the external identity
  separately. Unmapped identities return 401; a mapped nonmember returns 403.
  One request-scoped resolver caches only UUID and membership-role results.
<!-- COPIER:PROFILE-INTEGRATION-END -->
- **Tenant isolation** (`core/tenants.py`) — deny by default: endpoints
  opt into tenant context via `TenantDep`; services apply
  `add_tenant_filter` to queries; public endpoints must be explicitly
  listed. Missing tenant context returns 401/403, never data.
- **RBAC** (`core/permissions.py`) — role hierarchy OWNER > ADMIN > MEMBER
  within an organization; `require_role(...)` dependency factory for
  dangerous operations.

<!-- COPIER:PROFILE-ORY-BEGIN -->
The public app has no `/_admin` route and rejects that reserved namespace.
Operator and machine operations live on separate private listeners. Machine
registration checks exactly one dedicated `X-Kratos-Registration` secret
(`KRATOS_REGISTRATION_TOKEN`) before provisioning. Restrict machine network
access to the intended callers. Disabling self-service registration does not
revoke the callback's owner-provisioning authority.

The operator app exposes only `GET /_admin/platform/v1/me`, operation ID
`checkOperatorAccess`, and tag `operator-access`. Its exact operation
description is "This endpoint is reserved for operator identity and
capabilities. Operator sign-in is unavailable. Every request is denied." It
always returns HTTP 403 with `{"detail":"Operator access denied"}`. The
response description is "Operator access denied. This endpoint always returns
HTTP 403 until operator authentication is available." F4 owns sign-in,
identity and capabilities.

### Invite-only gateway service policy

The Ory policy host owns service enrollment, invited subjects, private gateway
roles, service-scoped denies, remote synchronization state, and attributed
operator audit. `gateway_subject` is separate from `app_user` and tenant
membership. The default `member` role grants access only to explicitly
enrolled services. A service can require another exact role; a retained deny
for one subject/service pair takes precedence. Public enrollment is disabled.

This replaces the gateway's organization-membership callback
(`/_admin/internal/check-org-membership`, `GET` and `POST`), which is removed:
admission is now a per-service decision made before an organization is chosen,
and the application still checks membership on each tenant request.

Oathkeeper's `remote_json` calls `POST /_admin/internal/check-service` on the
machine listener, not the public process, for every protected HTTP request and
Socket.IO polling or upgrade. It sends the
verified Kratos `.Subject` and a literal service ID from the matched rule.
Only the machine process receives `GATEWAY_POLICY_TOKEN` and
`KRATOS_REGISTRATION_TOKEN`; the public process receives neither. The internal
token authenticates the caller; browser headers, query, path, and
body do not select identity, role, or service. The evaluator reads current
Postgres policy and live Kratos account evidence with a bounded deadline. A
missing service, pending/disabled/unverified identity, incomplete policy,
explicit deny, or unavailable authority denies. Service admission does not
grant tenant membership. FastAPI still resolves application mappings and
checks selected-organization membership before route or room access.

Operator writes use individual authenticated Postgres logins, never the shared
application or migration DSN. The policy service verifies `session_user`,
`current_user`, server authentication evidence, role flags, and direct
membership in `gateway_policy_operators` inside each mutation transaction.
Every effective policy mutation, remote intent, attempt, supersession, and
completion/failure adds an `activity_log` record in the same transaction.
The record uses the shared `ActivityAction` vocabulary and resource row UUID;
its details distinguish the executing operator from the original initiator.
Audit failure rolls back before remote I/O.

Kratos changes cross a revision-bound intent boundary. Local policy and audit
commit before a remote request. Each intent stores expected subject revision,
local state, identity binding, invitation generation, and a safe effect, never
credentials or response bodies. Attempts claim under a fresh locked
transaction, perform one bounded request without holding a database
transaction, then re-lock and finalize only if that attempt and revision are
still current. A timeout or late result leaves synchronization unresolved for
an authenticated reconcile operation; it cannot overwrite a newer transition
or release a lost recovery secret. A stale account change that did reach
Kratos queues a new corrective intent for the current state. Because Kratos
keeps earlier recovery codes valid, a new code is refused until the recorded
lifetime of every earlier one has passed. Account admission stays closed until local
and remote state converge.

One precondition guards every restoration of access: the newest session
revocation any command recorded must be completed. Re-enabling an identity,
issuing a recovery code and marking a subject admissible all check it, rather
than each command checking the operations it knows about. Re-enabling a
disabled subject records a fresh revocation even when the last one completed:
recovery leaves the identity active, so a sign-in can follow that revocation.

Each Ory Socket.IO replica renews the same `api` decision with a fresh session
and rechecks the unchanged application mapping and tenant membership. Checks
start every 20 seconds and a 45-second monotonic stale deadline bounds queue
and task failures. A deny, revision change, policy error, or stale deadline
evicts the local SID and leaves its rooms without relying on Redis. The
reference server therefore closes idle sockets within 60 seconds of a policy
change. Other long-lived upstreams must implement an equivalent timed local
renewal on every replica or deny their upgrades and streams at ingress.

<!-- COPIER:PROFILE-ORY-END -->
`/metrics` is **not** protected in-app; block it at the edge.

Tenant scoping is threaded **explicitly** everywhere (cache keys, queries,
storage paths); there is deliberately no ambient/implicit tenant detection.

<!-- COPIER:PROFILE-DEMO-END -->
## Data layer

- **SQLModel** models double as tables and schemas, following the
  `ModelBase` → `Model(table=True)` / `ModelCreate` / `ModelRead` /
  `ModelUpdate` pattern (see `models/CLAUDE.md`).
- **`TimestampedTable`** (`models/base.py`) gives every table a
  server-generated UUID PK (`gen_random_uuid()`) and timezone-aware
  `created_at` / `updated_at`.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
  `updated_at` is maintained by a Postgres trigger — never set from Python.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
  Never set `updated_at` from Python. Minimal ships no `updated_at` trigger or
  `set_updated_at()` function; add both through an autogenerated migration
  before relying on `updated_at` to advance.
<!-- COPIER:PROFILE-MINIMAL-END -->
- **Migrations are ORM-exclusive.** Alembic autogenerate reads
  `SQLModel.metadata`; `db/base.py` imports every table module so metadata
  is complete — a new model that isn't imported there is invisible to
  autogenerate (and to tests). Files in `alembic/versions/` are generated
  artifacts. Hand-written SQL is an escalation, not a default.
- **Resilience:** `db/retry.py` provides `@db_retry` for transient failures
  (connection drops, deadlocks); the pool uses `pre_ping` plus recycling.
- **N+1 discipline:** relationship expansion happens as explicit follow-up
  queries (batch functions for lists), not ORM eager-loading.

## Cross-cutting subsystems
<!-- COPIER:PROFILE-DEMO-BEGIN -->

- **Observability** — ECS JSON logging configured solely by
  `core/logging.yaml`; ContextVar-based request context; Prometheus metrics
  as a mounted ASGI app at `/metrics` with custom business metrics
  (counters/histograms recorded in services), designed to coexist with
  OpenTelemetry auto-instrumentation. Grafana dashboard and alerting rules
  ship in `k8s/` / `docs/`.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->

- **Observability** — ECS JSON logging configured solely by
  `core/logging.yaml`; ContextVar-based request context; Prometheus metrics
  as a mounted ASGI app at `/metrics` with no business metrics, designed to
  coexist with
  OpenTelemetry auto-instrumentation. Grafana dashboard and alerting rules
  ship in `k8s/` / `docs/`.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **Caching** (`cache/`) — Redis with tenant-isolated key building
  (`build_cache_key(..., organization_id=...)`), explicit
  `cache_get`/`cache_set`/`cache_delete`, a `@cached` decorator, and
  serialization helpers. Optional by construction: no Redis → no-ops.
  Caching is not a data-classification boundary by default — see
  Invariant 10.
<!-- COPIER:PROFILE-DEMO-END -->

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Stack contract

This machine-readable block defines the default contract checked against
generated FastAPI, React, and worker projects in CI:

```json
{
  "ports": {"api": 8000, "react_vite": 5173, "worker_health": 8080},
  "http": {
    "default_origin": "http://localhost:5173",
    "cors_variable": "CORS_ALLOWED_ORIGINS",
    "cors_format": "comma-separated origins",
    "react_api_url": "http://localhost:8000",
    "react_api_url_override": "Copier api_url or VITE_API_URL"
  },
  "openapi": {
    "path_relative_to_each_project": "../specs/openapi.json",
    "export_command": "scripts/export-openapi.sh",
    "generation_order": [
      "export FastAPI OpenAPI spec",
      "run React OPENAPI_FILE=../specs/openapi.json npm run generate:types",
      "run React npm run build"
    ]
  },
  "socketio": {
    "path": "/ws/socket.io/",
    "cors_origins": "inherits CORS_ALLOWED_ORIGINS unless SOCKETIO_CORS_ORIGINS is set",
    "room": "org:<org_id>",
    "organization_selector": "auth.org_id"
  },
  "events": {
    "catalog": "fastapi_template/api/realtime_schemas.py",
    "discriminators": {
      "task_status_changed": "task_status_changed",
      "task_progress": "task_progress",
      "task_completed": "task_completed",
      "task_failed": "task_failed"
    }
  },
  "authentication": {
    "browser_session": "host-only Secure HttpOnly Lax Kratos cookie; native bearer is an opaque Kratos session token",
    "gateway_rule": "Oathkeeper authenticated:api and authenticated:api-socket with cookie_session or bearer_token",
    "gateway_edge": "loopback HTTPS HAProxy; /api strips once, /ws/socket.io stays unchanged, Kratos uses a second TLS listener",
    "upstream_credential": "id_token mutator forwards Authorization: Bearer JWT",
    "http_identity": "trusted X-User-ID and X-Email; tenant routes require a selected organization with mapped-user membership",
    "socket_identity": "gateway JWT plus auth.org_id checked for membership",
    "http_middleware": "AuthMiddleware remains opt-in",
    "react_provider": "SocketProvider remains cookie-based; React does not handle gateway JWTs"
  }
}
```

Set `cors_origins` during Copier generation or edit `CORS_ALLOWED_ORIGINS` in
the generated `.env`; the value is a comma-separated origin list. Socket.IO
inherits that list unless `SOCKETIO_CORS_ORIGINS` is set. React can override
its API URL with `VITE_API_URL`, and the worker publishes event payloads to
`org:<org_id>`. Export the API spec before generating React types. The
cross-template check generates the current `main` revisions of React and worker
alongside the candidate API and rejects drift in ports, auth, schemas, and
delivery.

### Oathkeeper identity and realtime tenant selection

Browsers send the Ory session cookie to Oathkeeper. Its `id_token` mutator
forwards a signed bearer JWT to FastAPI. The backend verifies that JWT against
the dedicated `OATHKEEPER_JWKS_URL`, `OATHKEEPER_ISSUER`, and
`OATHKEEPER_AUDIENCE` settings. Complete gateway settings enable this verifier
even when `AUTH_PROVIDER_TYPE=none`; partial settings fail configuration
validation.

For HTTP, `CurrentUserFromHeaders` receives the trusted Kratos identity UUID
from `X-User-ID` and resolves it on every credentialed request, including when
no organization is selected. An unmapped identity returns 401. A selected
organization is checked against membership by application `User.id`; a
nonmember receives 403. When both a bearer principal and trusted headers are
present, each identity is resolved independently and their application IDs
must agree. Conflicting organization selections are rejected. The optional
header dependency returns anonymous only when all three identity headers are
absent. It remains distinct from `AuthMiddleware`, which is opt-in and does
not activate globally.

Gateway header trust is disabled by default with
`TRUST_GATEWAY_IDENTITY_HEADERS=false`. Enabling it is safe only when the
application is reachable through a private gateway that replaces caller
`X-User-ID` and `X-Email` values. Ordinary generated apps must remain off unless
their own ingress enforces that boundary; the setting cannot verify network
topology, and provider or Oathkeeper JWT settings do not enable it.

Gateway authentication establishes identity only. The selected organization
remains a caller choice and is checked against the mapped application user
before the request reaches the API. `GET /users` and `GET /users/{id}` scope
their own queries: they expose only the caller, plus the members of the selected
organization when there is one, and return 404 for a hidden user. This does not
depend on `ENFORCE_TENANT_ISOLATION` or tenant middleware. Roll out the private
sanitizing gateway before enabling app trust. For rollback, disable
`TRUST_GATEWAY_IDENTITY_HEADERS` before reverting the gateway rules.

<!-- COPIER:PROFILE-ORY-BEGIN -->
The Ory reference Compose app opts in because its Oathkeeper proxy and app share
a private network. The Oathkeeper rules replace client identity, role and
service headers on every route with an upstream, deny `/_admin` and `/metrics`,
and require a Kratos session and a service policy decision on the protected route
groups and the Socket.IO path that the rules list. Unlisted paths are closed. The
gateway reads no organization selector: the application checks `X-Selected-Org`
against membership. The generated-stack live
check uses real Kratos sessions against pinned Oathkeeper v26.2.0 and checks
the values that arrive at the upstream app.

For existing Ory projects, changing `CORS_ALLOWED_ORIGINS` updates FastAPI and
the Socket.IO fallback, not the Kratos browser allowlist. Update Kratos origins
and return URLs in `k8s/kratos-config.yaml` separately.
<!-- COPIER:PROFILE-ORY-END -->

Ory is the first-party authentication path for the self-hosted stack. A loopback
HTTPS HAProxy edge owns browser traffic. It routes UI requests to a private
static server, removes `/api` once before Oathkeeper, preserves
`/ws/socket.io/`, and sends Kratos browser flows to a second TLS listener.
FastAPI, Oathkeeper, Kratos, JWKS, reports, databases and admin endpoints have
no published ports. The Kratos cookie is host-only, HttpOnly, Secure and Lax.

Oathkeeper's explicit route groups validate either that browser cookie or an
opaque native bearer session through Kratos `whoami`. It never decodes a native
session token as a JWT or forwards the raw token. For protected API and socket
requests it calls the private POST service policy, then issues a short-lived
RS256 JWT with a unique `kid`, configured issuer and explicit `api` audience.
The header mutator overwrites identity values and clears role, service, cookie
and raw session-token headers. Mixed or duplicate credentials and unlisted
paths fail closed. Public routes also clear caller identity and credential
headers.

FastAPI verifies the JWT independently of the trusted identity headers. Its
Ory dependencies resolve the Kratos subject to an application user and validate
the selected organization before every tenant operation, even when optional
tenant middleware is disabled. `GET /organizations` may discover only
membership-visible metadata before selection; each `users` list stays empty
until an explicitly selected, validated organization is on that page.
`GET /memberships` filters both rows and totals by selected organization and
the caller's membership in the same repeatable-read snapshot.

The cross-template suite uses ephemeral gateway-shaped RS256 credentials to
check FastAPI verification, the trusted HTTP identity dependency, and socket
membership. It tests the backend contract without starting Kratos or
Oathkeeper, so deployed cookie login and proxy upgrade forwarding remain
deployment checks.

For Socket.IO, the browser sends `auth: { org_id }` when connecting to
`/ws/socket.io/`. FastAPI takes identity from the gateway `Authorization:
Bearer` header, requires an explicit UUID selector, resolves the verified
Kratos subject to an application user, and checks membership before joining
`org:<org_id>`. A JWT organization claim, query parameter, or HTTP selector
cannot replace the Socket.IO payload. If a gateway header is present, it wins;
invalid gateway credentials never fall back to a payload token.

Direct non-browser clients may continue using `auth.token` through the
configured provider verifier. FastAPI maps the exact verified issuer and
subject pair to an application user. Their room uses only the verified token's
`org_id` or `organization_id`; a client payload override is ignored. A valid
direct token without an organization is accepted without joining a tenant
room. Both connection paths authorize before saving session data or joining a
room.

The Socket.IO saved session stores application UUID as `user_id`, and stores
external `subject` and `issuer` in separate fields. It stores canonical
`org_id` or null. Routine authentication and rejection logs omit raw external
subjects. React's `SocketProvider` must pass the selected organization from
`getSelectedOrganization()` in the handshake auth payload.
<!-- COPIER:MAINTAINER-BEGIN -->
That browser change belongs to the companion react-template ticket. Live
Oathkeeper proxy upgrade forwarding and deployed signing metadata belong to
fastapi-template#124.
<!-- COPIER:MAINTAINER-END -->

- **Realtime** (`realtime/`) — Socket.IO mounted at
  `/ws`; uses Redis pub/sub as the cross-process message manager when
  `REDIS_URL` is set, in-memory otherwise. Event payloads are typed
  contracts (`realtime/contracts.py`) and their JSON schemas are exposed via
  the `realtime_schemas` API for frontend codegen.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **Storage** (`core/storage.py`, `core/storage_providers.py`) — provider
  abstraction (protocol + factory) over local/S3/Azure/GCS, selected by the
  `STORAGE_PROVIDER` setting; provider SDKs are optional
  dependencies. The `documents` API is the reference consumer.
- **Activity logging** (`core/activity_logging.py`) — audit trail via
  `@log_activity_decorator` on endpoints; the wrapper commits staged activity
  with the request operation. Direct helper calls stage into a supplied session
  for the caller to commit; fire-and-forget logging uses its own transaction.
  Structured activity events include nullable `request_id`, `user_id`, and
  `org_id` context; staging events do not claim a successful commit.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- **Background work** (`core/background_tasks.py`) — FastAPI `BackgroundTasks`
  for work that must follow a successful response commit, plus fire-and-forget
  `asyncio.create_task` patterns with logging context; distributed queues
  (Celery/RQ) are documented but out of scope — that's what `worker-template`
  is for.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- **Cross-service HTTP** (`core/http_client.py`) — shared async httpx client
  factory; integration examples live as commented reference implementations
  with docs in `docs/service_integration_patterns.md`.
<!-- COPIER:PROFILE-INTEGRATION-END -->

## Testing architecture

Tests live in `fastapi_template/tests/` and run against **real
infrastructure**, not mocks of our own code:

- `pytest-docker` starts Postgres from the repo-root `tests/docker-compose.yml`
  (a separate top-level directory from `fastapi_template/tests/`);
  migrations run via Alembic before tests.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `pytest-alembic` guards against model/migration drift.
<!-- COPIER:PROFILE-DEMO-END -->
- pytest-xdist compatibility comes from the lifespan/`app.state` design:
  each worker's fixtures swap the engine/session maker to a worker-specific
  database.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `fastapi_template/tests/unit/` — pure logic (config, middleware,
  pagination, cache, retry…); `fastapi_template/tests/integration/` — API +
  DB.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- `fastapi_template/tests/unit/` — pure logic (config, middleware,
  pagination, retry…); `fastapi_template/tests/integration/` — API + DB.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- The integration tests include dedicated suites for tenant isolation, RBAC,
  SQL injection, XSS, and race conditions.
<!-- COPIER:PROFILE-DEMO-END -->
- Mocks exist only at boundaries we don't own.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `fastapi_template/tests/mocks/storage_providers.py` fakes storage providers.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `fastapi_template/tests/mocks/auth_providers.py` fakes auth providers.
<!-- COPIER:PROFILE-INTEGRATION-END -->

## Deployment

- Non-root Docker image; `scripts/start.sh` launches uvicorn with
  `--log-config` (no ad-hoc log level overrides).
- Local Kubernetes is the default dev flow: k3d cluster + DevSpace
  (`devspace.yaml`); all cluster operations go through DevSpace commands
  (raw kubectl/k3d is blocked for agents by `.claude/settings.json`).
- `k8s/` carries Postgres StatefulSet manifests; see `docs/DEPLOYMENT.md`.
<!-- COPIER:PROFILE-ORY-BEGIN -->
- `k8s/` also carries the Ory stack config (Kratos identity schema,
  Oathkeeper rules) for the gateway-auth variant.
<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `docs/deployment_variants.md` compares the deployment variants.
<!-- COPIER:PROFILE-DEMO-END -->

## Invariants (the short list)

See also §7 Principles and §8 Anti-patterns below for the reasoning behind these invariants and additional guidance not captured as hard rules.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

1. Async-only, end to end — API, DB (psycopg 3, async), HTTP client, cache.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->

1. Async-only, end to end — API, DB (psycopg 3, async), cache.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->

1. Async-only, end to end — API, DB (psycopg 3, async).
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
2. Endpoints commit; services flush; `get_session` rolls back.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
2. Endpoints commit; `get_session` rolls back.
<!-- COPIER:PROFILE-MINIMAL-END -->
3. Every table extends `TimestampedTable`; UUIDs and timestamps are
   DB-generated.
4. Every new model is imported in `db/base.py`; every schema change goes
   through `alembic revision --autogenerate`.
5. Where tenancy ships, scoping is explicit at every layer and isolation fails
   closed.
6. `core/logging.yaml` is the single source of logging truth; logs are ECS
   JSON with request context.
7. Errors leave the API only through the uniform error envelope.
8. Internal surfaces (`/metrics`, and `/_admin` where it ships) are protected
   by the edge, and must be configured as such in any real deployment.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
9. Optional infrastructure (Redis, storage SDKs) degrades gracefully or is
   feature-gated — the template boots with nothing but Postgres.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
9. Optional infrastructure (Redis) degrades gracefully or is
   feature-gated — the template boots with nothing but Postgres.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
10. Caching is not a data-classification boundary. `@cached`/`cache_set`
    serialize a model to plaintext JSON in Redis; adding caching to a model
    does not change what protections its sensitive fields need. Before
    caching a model containing PII or other sensitive personal data, apply
    the same at-rest controls it would need in Postgres, or exclude it from
    caching. This is enforced in code: a model class that declares
    `pii: ClassVar[bool] = True` is refused by `cache_set` (and so by
    `@cached`), as is any wrapper whose declared field types reach a marked
    model through nested models, computed fields, containers, unions, type
    aliases (string self-references included), type variables, dataclasses, `TypedDict`s or `NamedTuple`s (with
    the generic arguments they inherit). A
    declared type that cannot be resolved is refused too. Field values are not
    inspected (`docs/caching.md` lists what that misses). The schema-based
    decision is cached per concrete model type, so empty fields still count.
    For example, `OrganizationRead.users: list[UserInfo]` is refused even
    when `users` is empty. `cache_set` raises `CachePiiViolationError` before
    Redis is touched (see `docs/caching.md`; tests in
    `fastapi_template/tests/unit/cache/test_client.py`). The marker is opt-in;
    use a redacted projection whose field types contain no marked models.
<!-- COPIER:PROFILE-DEMO-END -->

## 7. Principles

1. **Single Postgres driver: psycopg 3.** The application and tests use `psycopg[binary,pool]` (`pyproject.toml`) through SQLAlchemy's `postgresql+psycopg` dialect. That dialect serves both async application engines and synchronous test setup, keeping parameter binding, type adaptation and database error handling on one driver. SQLAlchemy owns application pooling and its configured pool options; the installed psycopg pool extra is not instantiated. Separate connections cannot see each other's uncommitted writes, so sharing one driver avoids the current sync/async split in transactional tests. (Relates to Invariant 1.)
2. **Generated primitives are refreshed via CLI, never hand-edited.** `alembic/CLAUDE.md` states migration files are generated artifacts, never hand-edited — use the migration-creator agent or `devspace run alembic-revision`, enforced by `.claude/settings.json` deny rules. Regenerating via `alembic revision --autogenerate` keeps the artifact in sync with `SQLModel.metadata` instead of drifting from hand-patches. (Extends Invariant 4.)
3. **Dependency ceilings carry an expiry, not just a floor.** A ceiling must pin a `# Why:` comment naming the tracking issue and the condition that lifts it. A ceiling without a named tracking issue and removal condition becomes permanent by default. Historical example: `pyproject.toml`'s dev group pinned `"ruff>=0.15.22,<0.16"` (#49/#50) until #60 lifted it once the underlying PLR0917 sites in `tests/conftest.py` and the 0.16 Markdown formatter were handled.
<!-- COPIER:MAINTAINER-BEGIN -->
4. **Generated output is CI-regenerated, never hand-maintained.** Each push to `main` starts application CI and `.github/workflows/validate-template.yml` independently of publisher concurrency. After both pass, `.github/workflows/publish-template.yml` publishes only if live `main` still matches the validated commit, using a lease to protect the observed `copier` tip. Maintainers can recover a failed or superseded publication by dispatching the workflow from `main`; both checks and freshness verification still apply. Production instances track drift explicitly via `.copier-answers.yml`'s `_commit` field (see `INSTANCES.md`'s "Drift Checking" section) rather than silently diverging.
<!-- COPIER:MAINTAINER-END -->

## 8. Anti-patterns

1. **Adding a second Postgres driver or synchronous database access to application code.** Do not reintroduce another Postgres driver or use synchronous database access in the application; the request path uses psycopg through SQLAlchemy's async engine. Tests may use synchronous psycopg for database setup and Alembic. (Mirrors Principle 1; relates to Invariant 1.)
<!-- COPIER:PROFILE-DEMO-BEGIN -->
2. **Hand-editing `alembic/versions/*.py`.** Enforced by `.claude/settings.json` deny rules; a hand-edited migration can pass locally while silently diverging from `SQLModel.metadata`, which `pytest-alembic` and `fastapi_template/tests/integration/test_migrations.py` exist to catch. (Mirrors Principle 2; extends Invariant 4.)
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
2. **Hand-editing `alembic/versions/*.py`.** Enforced by `.claude/settings.json` deny rules; a hand-edited migration can pass locally while silently diverging from `SQLModel.metadata`. (Mirrors Principle 2; extends Invariant 4.)
<!-- COPIER:PROFILE-MINIMAL-END -->
3. **Bumping a dependency ceiling without a tracking issue or expiry condition.** State the reason and the issue that removes it — see Principle 3's ruff-ceiling history (#49/#50/#60) for the pattern. (Mirrors Principle 3.)
<!-- COPIER:MAINTAINER-BEGIN -->
4. **Hand-editing the generated `copier` branch or `.templatized/` output.** Both are build artifacts; direct edits are silently overwritten on the next publish and mask real drift instead of surfacing it through `validate-template.yml`. (Mirrors Principle 4.)
<!-- COPIER:MAINTAINER-END -->
