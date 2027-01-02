# Configuration Guide

Complete reference for all environment variables and feature configuration options.

---

## Environment Variables Quick Reference

The generated `dotenv.example` lists exactly the variables this project reads.
Rows for features outside the selected profile do not apply.

| Variable | Type | Default | Required | Purpose |
|----------|------|---------|----------|---------|
| `DATABASE_URL` | str | (required) | ✅ | PostgreSQL async connection URL |
| `ENVIRONMENT` | str | local | ❌ | Environment name |
| `LOG_LEVEL` | str | debug | ❌ | Logging level (debug, info, warning, error, critical) |
| `SQLALCHEMY_ECHO` | bool | false | ❌ | Emit SQL statements in logs |
| `ENABLE_METRICS` | bool | true | ❌ | Enable the Prometheus `/metrics` endpoint |
| `INCLUDE_REQUEST_CONTEXT_IN_LOGS` | bool | true | ❌ | Include request context in logs |
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `AUTH_PROVIDER_TYPE` | str | none | ❌ | Standalone accepts `none`; external/ory support `ory`, `auth0`, `keycloak`, `cognito` |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
| `AUTH_PROVIDER_URL` | str | (none) | ❌ | Provider URL or Keycloak realm URL |
| `AUTH_PROVIDER_ISSUER` | str | (none) | ❌ | Expected JWT issuer |
| `AUTH_PROVIDER_AUDIENCE` | str | (none) | ❌ | Optional expected audience for direct JWTs |
| `JWT_ALGORITHM` | str | RS256 | ❌ | Direct JWT signing algorithm |
| `JWT_PUBLIC_KEY` | str | (none) | ❌ | PEM public key for local JWT verification |
| `KEYCLOAK_CLIENT_ID` | str | (none) | ❌ | Confidential client ID for Keycloak introspection |
| `KEYCLOAK_CLIENT_SECRET` | SecretStr | (none) | ❌ | Secret-store value for Keycloak introspection |
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `ENFORCE_TENANT_ISOLATION` | bool | true (generated public mode: false) | ❌ | Enable tenant isolation |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
| `PUBLIC_SINGLE_TENANT` | bool | false (generated auth-disabled default: true) | ❌ | Enable shared-actor tenant context in eligible generated projects |
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `ACTIVITY_LOGGING_ENABLED` | bool | true | ❌ | Enable audit trail logging |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `ACTIVITY_LOG_RETENTION_DAYS` | int | 90 | ❌ | Archive logs older than N days |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `STORAGE_PROVIDER` | str | local | ❌ | Storage backend (local, azure, aws_s3, gcs) |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `STORAGE_LOCAL_PATH` | str | ./uploads | ❌ | Local storage directory (if local) |
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `MAX_FILE_SIZE_BYTES` | int | 52428800 | ❌ | Maximum file upload size (50MB default) |
<!-- COPIER:PROFILE-DEMO-END -->
| `CORS_ALLOWED_ORIGINS` | str | `http://localhost:5173` | ❌ | Comma-separated CORS origins; defaults to React Vite |
| `REDIS_URL` | str | (none) | ❌ | Redis URL — shared rate limiting and any optional Redis-backed services |
| `OTEL_ENABLED` | bool | false | ❌ | Enable OpenTelemetry distributed tracing (requires `pip install .[otel]`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | str | (none) | ❌ | OTLP gRPC collector endpoint; spans are exported only when set |

---

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Authentication Configuration

The `external` and `ory` profiles include provider authentication support.
The middleware is not enabled by default. Before deployment, uncomment the
`tenant_isolation` and `AuthMiddleware` imports and both
`application.add_middleware(...)` calls in `fastapi_template/main.py`. Keep the
`TenantIsolationMiddleware` call above the `AuthMiddleware` call, so
authentication runs first.

<!-- COPIER:PROFILE-ORY-BEGIN -->
These are two validation paths. With complete gateway trust (the three
`OATHKEEPER_*` values under [Oathkeeper gateway trust](#oathkeeper-gateway-trust)),
`AuthMiddleware` validates the Oathkeeper token with `verify_gateway_token`, so
the provider settings below do not apply. Leave `AUTH_PROVIDER_TYPE=none`; the
middleware step still applies.

<!-- COPIER:PROFILE-ORY-END -->
Choose one supported `AUTH_PROVIDER_TYPE`: `ory`, `auth0`, `keycloak` or
`cognito`. Configure the common provider settings:

```bash
AUTH_PROVIDER_TYPE=auth0
AUTH_PROVIDER_URL=https://your-provider.example.com
AUTH_PROVIDER_ISSUER=https://your-provider.example.com/
JWT_ALGORITHM=RS256
# Optional when remote validation is acceptable and no audience is set (Cognito excepted):
# JWT_PUBLIC_KEY="<PEM public key of the provider>"
# Optional expected audience of direct JWTs:
# AUTH_PROVIDER_AUDIENCE=your-api-identifier
```

`AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER` are required when a provider is
enabled. `JWT_PUBLIC_KEY` is a PEM public key for local validation. A JWKS
endpoint serves keys as JSON (JWK), so convert the key to PEM first, and in
`.env` put it in double quotes with `\n` between lines. Without it, the app
validates against the provider, which adds network calls. Set `JWT_ALGORITHM` to
the provider's signing algorithm. Cognito validation through JWKS accepts only
RS256.

`AUTH_PROVIDER_AUDIENCE` is optional, case-sensitive and applies only to direct
provider JWTs. When unset, JWTs without `aud` can validate and JWTs with `aud`
are rejected by PyJWT because no expected audience was supplied. When set,
verification needs `JWT_PUBLIC_KEY` or Cognito JWKS; a rejected JWT does not fall
through to provider introspection.

Keycloak can validate locally with `JWT_PUBLIC_KEY` alone. Introspection needs
both `KEYCLOAK_CLIENT_ID` and `KEYCLOAK_CLIENT_SECRET`, injected from a secret
store, and an HTTPS realm URL.

With Cognito, `AUTH_PROVIDER_AUDIENCE` checks only the `aud` claim. ID tokens carry
the app client ID there. Cognito access tokens have no `aud` unless resource
binding is used, and then it holds the resource URL. Ordinary access tokens
carry `client_id` instead, which this setting does not read, so every one gets
401 once an audience is set. Deployments that accept plain access tokens should
leave it unset.

Set `AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER` in these shapes. The issuer
must match the token's `iss` claim exactly, including any trailing slash.

- **Ory** (`AUTH_PROVIDER_TYPE=ory`): URL `https://your-ory-instance.com`,
  issuer `https://your-ory-instance.com/`
- **Auth0** (`auth0`): URL `https://your-tenant.auth0.com`, issuer
  `https://your-tenant.auth0.com/`
- **Keycloak** (`keycloak`): URL and issuer
  `https://keycloak.example.com/realms/your-realm`
- **AWS Cognito** (`cognito`): URL and issuer
  `https://cognito-idp.{region}.amazonaws.com/{user_pool_id}`. Without
  `JWT_PUBLIC_KEY`, keys come from `{AUTH_PROVIDER_URL}/.well-known/jwks.json`.

<!-- COPIER:PROFILE-ORY-BEGIN -->
### Oathkeeper gateway trust

When Oathkeeper supplies verified identity headers, configure all three JWT
trust values together and keep the admin API on the private network:

```bash
OATHKEEPER_JWKS_URL=https://oathkeeper.example.com/.well-known/jwks.json
OATHKEEPER_ISSUER=https://oathkeeper.example.com/
OATHKEEPER_AUDIENCE=api
TRUST_GATEWAY_IDENTITY_HEADERS=true
```

Set `TRUST_GATEWAY_IDENTITY_HEADERS=true` only when the gateway strips
caller-supplied identity headers and injects values it verified itself. Keep
`/_admin` private; do not publish it through the public application ingress.
The public factory has no admin routes and returns 404 for that namespace.
The operator listener and machine listener use separate private networks and
separate process environments.

The public process uses `KRATOS_ADMIN_URL` for Socket.IO policy checks with
complete gateway trust settings. The private `machine-api` process also gets
that URL and `GATEWAY_POLICY_TOKEN` (at least 32 characters, shared with
Oathkeeper) for HTTP policy callbacks. Keep the policy token out of public and
operator environments. Policy evaluation fails closed when authority is
missing. See the private listener and gateway policy sections of
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

The Kratos registration callback has a separate `KRATOS_REGISTRATION_TOKEN`
secret (at least 32 characters, eight distinct characters, URL-safe). Configure
it only in the machine process and in Kratos's `X-Kratos-Registration` hook header. It is
required when that hook runs; offline configuration preparation and app startup
without a configured hook remain possible. The route returns 403 for a missing
or invalid caller and 503 when the app secret is absent. Restrict the callback
to the serving Kratos workload, use private TLS for the callback connection,
and block it at public ingress. Disabling self-service registration alone
does not disable the callback's provisioning authority.

Oathkeeper's policy call, `POST /_admin/internal/check-service`, carries no
bearer token and runs only on the machine listener. The route checks exactly
one `X-Gateway-Policy` header itself. The public listener has no policy route.
<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Tenant Isolation Configuration

Control whether your application supports single-tenant or multi-tenant isolation.

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### Standalone shared workspace

Every caller of the standalone profile acts as the same MEMBER in one shared
workspace (`PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`). Use
it behind an access-controlled network edge; it is not suitable for
multi-user deployments. Startup creates the reserved shared user, workspace
and membership after migrations and reuses their stable database IDs on
restart. Leave provider settings unset or use `AUTH_PROVIDER_TYPE=none`, and
keep gateway trust settings unset for this shared access mode.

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

Set `PUBLIC_SINGLE_TENANT=false` to opt out. The shared actor does not satisfy dependencies that
require an authenticated principal. The shared user and workspace rows remain
in the database after opting out.

---

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Multi-Tenant Application (SaaS)

For SaaS with multiple independent organizations:

```bash
# .env
ENFORCE_TENANT_ISOLATION=true
# Add TenantIsolationMiddleware BEFORE AuthMiddleware inside create_app()
# (it executes AFTER AuthMiddleware because Starlette reverses add order)
```

**What this enables**:
- Each user belongs to one or more organizations
- User A cannot see Organization B's data
- Queries automatically filtered by organization_id
- Documents, users, memberships scoped to tenant

**Middleware order** (critical!):

Uncomment the imports at the top of `fastapi_template/main.py` and the calls
inside `create_app()`:

```python
# Top of fastapi_template/main.py
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core import tenants as tenant_isolation

# Inside create_app(), in this order:

# 1. Add Tenant Isolation first; it executes second
application.add_middleware(tenant_isolation.TenantIsolationMiddleware, configuration=configuration)

# 2. Add Authentication second; it executes first and populates user context
application.add_middleware(AuthMiddleware, configuration=configuration)

# LoggingMiddleware is already added below these calls and must stay last.
```

**For details**, see [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md).

---

<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Storage Configuration

Choose where to store uploaded files.

### Local Storage (Development)

For local development and testing:

```bash
# .env
STORAGE_PROVIDER=local
STORAGE_LOCAL_PATH=./uploads
MAX_FILE_SIZE_BYTES=52428800  # 50MB
```

**File structure**:
```
uploads/
└── {organization_id}/
    └── {document_id}
```

**Pros**: Zero setup, works immediately
**Cons**: Not suitable for production, doesn't scale

---

### AWS S3 (Production)

For production deployments on AWS:

**Prerequisites**:
1. S3 bucket created
2. IAM user with S3 permissions or role attached to EC2/Lambda
3. Access key and secret (if not using IAM role)

**Configuration**:

```bash
# .env
STORAGE_PROVIDER=aws_s3
STORAGE_AWS_BUCKET=my-app-uploads
STORAGE_AWS_REGION=us-east-1
MAX_FILE_SIZE_BYTES=52428800
```

**Create S3 bucket** (CLI):

```bash
aws s3 mb s3://my-app-uploads --region us-east-1
```

**Create IAM user with S3 access** (CLI):

```bash
# Create user
aws iam create-user --user-name app-s3-user

# Attach policy
aws iam attach-user-policy \
  --user-name app-s3-user \
  --policy-arn arn:aws:iam::aws:policy/AmazonS3FullAccess

# Create access key
aws iam create-access-key --user-name app-s3-user
```

**File path format**:
```
s3://my-app-uploads/{organization_id}/{document_id}
```

---

### Azure Blob Storage (Production)

For production deployments on Azure:

**Prerequisites**:
1. Azure Storage Account created
2. Container created
3. Connection string or account key

**Configuration**:

```bash
# .env
STORAGE_PROVIDER=azure
STORAGE_AZURE_CONTAINER=uploads
STORAGE_AZURE_CONNECTION_STRING=DefaultEndpointsProtocol=https;AccountName=mystorageaccount;AccountKey=...;EndpointSuffix=core.windows.net
MAX_FILE_SIZE_BYTES=52428800
```

**Get connection string** (Azure Portal):
1. Go to Storage Account → Access Keys
2. Copy "Connection string" field

**File path format**:
```
azure://uploads/{organization_id}/{document_id}
```

---

### Google Cloud Storage (Production)

For production deployments on GCP:

**Prerequisites**:
1. GCS bucket created
2. Service account with Storage permissions
3. Service account key file (JSON)

**Configuration**:

```bash
# .env
STORAGE_PROVIDER=gcs
STORAGE_GCS_BUCKET=my-app-uploads
STORAGE_GCS_PROJECT_ID=my-gcp-project
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account-key.json
MAX_FILE_SIZE_BYTES=52428800
```

**Create service account** (gcloud CLI):

```bash
# Create service account
gcloud iam service-accounts create app-storage \
  --display-name="App Storage Service"

# Create key
gcloud iam service-accounts keys create service-account-key.json \
  --iam-account=app-storage@PROJECT_ID.iam.gserviceaccount.com

# Grant Storage permissions
gcloud projects add-iam-policy-binding PROJECT_ID \
  --member=serviceAccount:app-storage@PROJECT_ID.iam.gserviceaccount.com \
  --role=roles/storage.admin
```

**File path format**:
```
gs://my-app-uploads/{organization_id}/{document_id}
```

---

## Activity Logging Configuration

Control audit trail and activity log retention.

```bash
# .env
ACTIVITY_LOGGING_ENABLED=true              # Enable/disable
ACTIVITY_LOG_RETENTION_DAYS=90             # Archive after N days
```

**What gets logged**:
- User creation, updates, deletions
- Organization creation, updates, deletions
- Document uploads, downloads, deletions
- All changes to relationships and metadata

**Fields logged**:
- Timestamp (ISO 8601)
- User ID and email (who performed action)
- Action type (CREATE, READ, UPDATE, DELETE)
- Resource type and ID
- Changes (before/after for UPDATE)
- Request ID (for tracing)

**Disable logging** (not recommended):

```bash
ACTIVITY_LOGGING_ENABLED=false
```

For details, see [docs/activity_logging.md](docs/activity_logging.md).

---

<!-- COPIER:PROFILE-DEMO-END -->
## Observability Configuration

Enable monitoring and debugging features.

```bash
# .env
ENABLE_METRICS=true                        # Prometheus metrics
LOG_LEVEL=info                             # Logging verbosity
INCLUDE_REQUEST_CONTEXT_IN_LOGS=true       # Include request context
```

**Metrics endpoint**:
```bash
curl http://localhost:8000/metrics
```

The common endpoint is `/metrics`.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
Demo profiles also register:
- `users_created_total` - User creations
- `organizations_created_total` - Organization creations
- `document_upload_size_bytes` - Uploaded file size in bytes
- `database_query_duration_seconds` - Database query duration in seconds
<!-- COPIER:PROFILE-DEMO-END -->

HTTP request latency requires optional OpenTelemetry instrumentation; it is
not registered by the default application metrics.

**Logging levels**:
- `debug` - All messages (development default)
- `info` - General information
- `warning` - Warning messages
- `error` - Error messages only
- `critical` - Critical issues only

### OpenTelemetry Tracing (Optional)

Distributed tracing is off by default and its dependencies live in the
optional `otel` extra, so the base install never needs OpenTelemetry.

```bash
pip install .[otel]          # or: uv sync --extra otel
```

```bash
# .env
OTEL_ENABLED=true
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4317   # OTLP gRPC collector
```

**Span shape**: each HTTP request produces a FastAPI server span, with a child
span for every database query (SQLAlchemy) and every outbound `httpx` call
made while handling it. The service name on every span is `APP_NAME`.

**Notes**:
- If `OTEL_ENABLED=true` but `OTEL_EXPORTER_OTLP_ENDPOINT` is unset, startup
  logs a configuration warning and spans are recorded but not exported.
- Each app instance gets its own tracer provider; the process-global
  OpenTelemetry provider is never set.
- Tracing coexists with the Prometheus `/metrics` endpoint; neither depends
  on the other.

---

<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Redis Caching Configuration

Optional Redis caching for read-heavy endpoints. Caching is **enabled by the
presence of `REDIS_URL`**. There is no separate enable flag; an unset or
unreachable Redis makes every cache operation a silent no-op (graceful
degradation).

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
The external and ory profiles also use `REDIS_URL` for Socket.IO.
<!-- COPIER:PROFILE-INTEGRATION-END -->

```bash
# .env
REDIS_URL=redis://localhost:6379/0         # Enables caching when set
REDIS_POOL_SIZE=10                         # Max connections in the cache pool (1–100)
REDIS_POOL_TIMEOUT=5                       # Seconds to wait for a pooled connection (≥1)
REDIS_SOCKET_CONNECT_TIMEOUT=5             # Seconds to establish a socket connection (≥1)
REDIS_SOCKET_TIMEOUT=5                     # Seconds for socket operations (≥1)
REDIS_DEFAULT_TTL=3600                     # Default cache TTL in seconds (60–86400)
CACHE_KEY_PREFIX=                          # Key namespace prefix (defaults to app_name when empty)
```

**Environment variables**:

- `REDIS_URL` — connection URL (`redis://host:port/db`). When unset, caching
  is disabled.
- `REDIS_POOL_SIZE` — maximum connections in the cache connection pool
  (default `10`, range `1`–`100`).
- `REDIS_POOL_TIMEOUT` — seconds to wait for a connection from the pool
  (default `5`, minimum `1`).
- `REDIS_SOCKET_CONNECT_TIMEOUT` — seconds to establish a Redis socket
  connection (default `5`, minimum `1`).
- `REDIS_SOCKET_TIMEOUT` — seconds for Redis socket operations
  (default `5`, minimum `1`).
- `REDIS_DEFAULT_TTL` — default cache TTL in seconds when a call omits an
  explicit TTL (default `3600`, range `60`–`86400`).
- `CACHE_KEY_PREFIX` — leading segment for cache-key namespace isolation.
  Defaults to the application name when empty.

See the [Redis Caching Guide](docs/caching.md) for usage patterns, multi-tenant
key isolation, and metrics.

---

<!-- COPIER:PROFILE-DEMO-END -->
## CORS Configuration

Control which domains can access your API.

```bash
# .env
CORS_ALLOWED_ORIGINS=http://localhost:5173,https://app.example.com
```

**Format**: comma-separated origin URLs.

**Default**: `http://localhost:5173`, React Vite's local development origin.

For a new project, set the Copier answer `cors_origins`. For an existing
project, update `CORS_ALLOWED_ORIGINS` in `.env` or the deployment environment;
Copier preserves an existing `.env` during updates.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Socket.IO inherits this allowlist unless `SOCKETIO_CORS_ORIGINS` overrides it.
<!-- COPIER:PROFILE-INTEGRATION-END -->
See the
[stack contract](https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract) for the shared port and auth
contracts.

<!-- COPIER:PROFILE-ORY-BEGIN -->
For existing Ory projects, this updates FastAPI and the Socket.IO fallback,
not the Kratos browser allowlist. Update Kratos origins and return URLs in
`k8s/kratos-config.yaml` too; see `docs/DEPLOYMENT.md` for the full procedure.
<!-- COPIER:PROFILE-ORY-END -->

---

## Example Configurations

Existing installations must change `DATABASE_URL` and the image to one built
from this version in the same rollout. Never change the URL ahead of the image.
Rolling back to an earlier image also means restoring the previous
`DATABASE_URL` value.
Copier keeps existing `.env` files, so edit a preserved `.env` directly.

<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
### Minimal

Minimal needs a database and network-edge protection. It has no authentication,
tenant or storage configuration.

```bash
DATABASE_URL=postgresql+psycopg://user:password@db.example.com:5432/app
ENVIRONMENT=production
LOG_LEVEL=info
ENABLE_METRICS=true
CORS_ALLOWED_ORIGINS=https://app.example.com
```
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
### Standalone shared workspace

Keep shared mode behind an access-controlled network edge:

```bash
DATABASE_URL=postgresql+psycopg://user:password@db.example.com:5432/app
ENVIRONMENT=production
LOG_LEVEL=info
ENABLE_METRICS=true
AUTH_PROVIDER_TYPE=none
PUBLIC_SINGLE_TENANT=true
ENFORCE_TENANT_ISOLATION=false
STORAGE_PROVIDER=local
MAX_FILE_SIZE_BYTES=52428800
CORS_ALLOWED_ORIGINS=https://app.example.com
```

Leave provider and gateway-trust settings unset for shared mode.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### External provider

Enable both middleware in `fastapi_template/main.py`, then set the provider URL
and issuer. `JWT_PUBLIC_KEY` is optional when remote validation is acceptable and
no audience is set (Cognito excepted); Keycloak introspection also needs client credentials (see
[Authentication Configuration](#authentication-configuration)).

```bash
AUTH_PROVIDER_TYPE=auth0
AUTH_PROVIDER_URL=https://your-tenant.auth0.com
AUTH_PROVIDER_ISSUER=https://your-tenant.auth0.com/
JWT_ALGORITHM=RS256
# Local key validation; an audience requires the key:
AUTH_PROVIDER_AUDIENCE=your-api-identifier
JWT_PUBLIC_KEY="<PEM public key of the provider>"
ENFORCE_TENANT_ISOLATION=true
```
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
### Ory gateway trust

The Ory profile requires HTTPS browser origins. Its local edge publishes only
loopback TLS listeners: `ORY_EDGE_PORT` serves the UI, `/api` and the unchanged
`/ws/socket.io/` path; `KRATOS_PORT` serves Kratos browser flows. Set
`CORS_ALLOWED_ORIGINS` to the exact HTTPS frontend origin and keep the Kratos
browser CORS and return allowlists aligned. The local reference host is
`ory-gateway.test`; trust the generated local CA for browser tests. Production
deployments need a certificate and private ingress with the same route and
header rules.

Oathkeeper protected routes accept either the host-only Secure HttpOnly Lax
Kratos cookie or a native opaque session bearer validated through Kratos
`whoami`. Do not decode or forward native session tokens. The gateway rejects
mixed/duplicate credentials, strips inbound identity and forwarding headers,
and creates an RS256 `api` JWT only after the private service policy allows the
Kratos identity. Keep FastAPI, Oathkeeper, Kratos admin, JWKS and databases
private. Set all Oathkeeper JWT trust values together and enable trusted headers
only behind this boundary:

```bash
OATHKEEPER_JWKS_URL=https://oathkeeper.example.com/.well-known/jwks.json
OATHKEEPER_ISSUER=https://oathkeeper.example.com/
OATHKEEPER_AUDIENCE=api
TRUST_GATEWAY_IDENTITY_HEADERS=true
```

The application still validates organization membership on each tenant path.
Before a selection, `GET /organizations` returns membership-visible metadata
with no expanded member names. A selected organization is checked before any
tenant read or mutation; membership rows and totals are scoped to that same
organization. Disable `TRUST_GATEWAY_IDENTITY_HEADERS` before rolling back the
sanitizing ingress.
<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Demo storage

Choose a storage provider included in this profile. Cloud credentials are
needed only for the selected cloud provider.

```bash
STORAGE_PROVIDER=local
STORAGE_LOCAL_PATH=./uploads
MAX_FILE_SIZE_BYTES=52428800
```
<!-- COPIER:PROFILE-DEMO-END -->

## Validation Checklist

**Before deploying to production**, verify:

<!-- COPIER:PROFILE-ORY-BEGIN -->
These are two validation paths: with complete gateway trust, `AuthMiddleware`
uses `verify_gateway_token`, so skip the `AUTH_PROVIDER_URL`,
`AUTH_PROVIDER_ISSUER` and `JWT_PUBLIC_KEY` items. Leave
`AUTH_PROVIDER_TYPE=none`. See
[Authentication Configuration](#authentication-configuration).

<!-- COPIER:PROFILE-ORY-END -->
- [ ] `DATABASE_URL` points to the production database
- [ ] `ENVIRONMENT=production` and `LOG_LEVEL=info`
- [ ] `ENABLE_METRICS=true` if Prometheus scraping is required
- [ ] `.env` is ignored by Git and is not committed
- [ ] `settings.validate_config()` reports no configuration errors
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
- [ ] Exposed endpoints are protected at the network edge
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
- [ ] Shared mode is restricted at the network edge and uses `PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`
- [ ] Provider and gateway-trust settings remain unset, or `AUTH_PROVIDER_TYPE=none`
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] Both middleware are enabled, with the `TenantIsolationMiddleware` call above the `AuthMiddleware` call
- [ ] `AUTH_PROVIDER_URL` and `AUTH_PROVIDER_ISSUER` are set
- [ ] `JWT_PUBLIC_KEY` is configured for local validation or remote validation is acceptable and no audience is set, Cognito excepted (Keycloak introspection also needs its client credentials and HTTPS)
- [ ] `ENFORCE_TENANT_ISOLATION=true`
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
- [ ] `OATHKEEPER_JWKS_URL`, `OATHKEEPER_ISSUER` and `OATHKEEPER_AUDIENCE` are set together
- [ ] Gateway identity headers are trusted only behind Oathkeeper; `/_admin` stays private
<!-- COPIER:PROFILE-ORY-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- [ ] `STORAGE_PROVIDER` matches the deployment (`local`, `azure`, `aws_s3` or `gcs`)
- [ ] Cloud storage credentials are set only for the selected provider
- [ ] `MAX_FILE_SIZE_BYTES` matches the upload limit
<!-- COPIER:PROFILE-DEMO-END -->
- [ ] All profile tests pass: `uv run pytest`
- [ ] Linting passes: `uv run ruff check .`
- [ ] Type checking passes: `uv run mypy .`
- [ ] `CORS_ALLOWED_ORIGINS` includes only the intended frontend domains

## Environment Variable Security

**CRITICAL**: Never commit `.env` file to git!

```bash
# .gitignore
.env
.env.local
.env.*.local
```

**Secure practices**:
1. Keep provider and storage credentials out of source control
2. Use separate credentials for development, staging and production
3. Rotate credentials periodically
4. Use secrets management (AWS Secrets Manager, Azure Key Vault, etc.) in production
5. Use IAM roles instead of hardcoding AWS credentials when possible

---

## Troubleshooting Configuration

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### "Invalid AUTH_PROVIDER_TYPE"

Check spelling and ensure it's one of: `none`, `ory`, `auth0`, `keycloak`, `cognito`

### "JWKS URL returns 404"

Verify:
1. Domain/tenant is correct
2. JWKS URL is accessible (test with curl)
3. Auth provider is responding

```bash
curl https://your-domain/.well-known/jwks.json
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### "Storage provider fails"

Verify credentials and permissions:
- S3: Check IAM user has S3 permissions
- Azure: Check connection string is valid
- GCS: Check service account key file exists and is readable

<!-- COPIER:PROFILE-DEMO-END -->
### "CORS errors from frontend"

Update `CORS_ALLOWED_ORIGINS` to include your frontend domain:

```bash
CORS_ALLOWED_ORIGINS=https://your-frontend.com
```

---

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Placeholder Features

### Background Tasks Requiring Implementation

This template includes background task **scaffolding** that must be implemented before production use.

| Feature | Status | Implementation Guide |
|---------|--------|---------------------|
| Email Service | ⚠️ **Placeholder** | [implementing_email_service.md](docs/implementing_email_service.md) |
| Log Archival | ⚠️ **Placeholder** | [implementing_log_archival.md](docs/implementing_log_archival.md) |
| Report Generation | ⚠️ **Placeholder** | [implementing_reports.md](docs/implementing_reports.md) |

### What "Placeholder" Means

**Current Behavior**:
- Functions log success messages (e.g., "welcome_email_sent")
- No actual operations performed (only `await asyncio.sleep(0.1)`)
- Users created/reports requested but nothing delivered

**Action Required**:
- Implement actual service integrations before production deployment
- OR remove placeholder functions if not needed for your use case

### HTTP Client Reference Examples

The file `fastapi_template/core/http_client.py` contains commented examples (lines 61-253):
- `verify_token_with_auth_service` - Auth service integration pattern
- `send_notification` - Notification service pattern
- `report_activity` - Analytics service pattern
- Circuit breaker and retry patterns

**These are NOT active code**. Uncomment and adapt when needed.

See [service_integration_patterns.md](docs/service_integration_patterns.md) for integration guide.

### Verification Before Deployment

```bash
# Check for unimplemented placeholders
grep -n "asyncio.sleep(0.1)" fastapi_template/core/background_tasks.py

# If this returns results, implement or remove those functions
```

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Next Steps

See [QUICKSTART.md](QUICKSTART.md) for post-generation setup.
