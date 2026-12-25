# Configuration Guide

Complete reference for all environment variables and feature configuration options.

---

## Environment Variables Quick Reference

The generated `dotenv.example` lists exactly the variables this project reads.
Rows for features outside the selected profile do not apply.

| Variable | Type | Default | Required | Purpose |
|----------|------|---------|----------|---------|
| `SECRET_KEY` | str | (none) | ✅ Prod only | JWT signing key, min 32 chars |
| `DEBUG` | bool | true | ❌ | Enable debug mode (NEVER in production) |
| `DATABASE_URL` | str | (required) | ✅ | PostgreSQL async connection URL |
| `ENVIRONMENT` | str | development | ❌ | Environment name (development, staging, production) |
| `LOG_LEVEL` | str | debug | ❌ | Logging level (debug, info, warning, error, critical) |
| `LOG_FORMAT` | str | json | ❌ | Log output format (json or text) |
| `STRUCTURED_LOGGING` | bool | true | ❌ | Include request context in logs |
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
| `AUTH_PROVIDER_TYPE` | str | none | ❌ | Auth provider (none, ory, auth0, keycloak, cognito) |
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
| `METRICS_ENABLED` | bool | true | ❌ | Enable Prometheus metrics |
<!-- COPIER:PROFILE-DEMO-BEGIN -->
| `STORAGE_PROVIDER` | str | local | ❌ | Storage backend (local, s3, azure, gcs) |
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

Choose one authentication provider or disable authentication for local development.

`AUTH_PROVIDER_AUDIENCE` is optional and applies only to direct provider JWTs.
When unset, JWTs without `aud` can validate and JWTs with `aud` are rejected by
PyJWT because no expected audience was supplied. When set, verification needs
`JWT_PUBLIC_KEY` or Cognito JWKS; a rejected JWT does not fall through to
provider introspection. `OATHKEEPER_AUDIENCE` configures the separate gateway
JWT verifier.

### Enabling the authentication middleware

`fastapi_template/main.py` ships the middleware commented out. Uncomment both
lines: the import at the top of the module, and the call inside `create_app()`.

```python
# Top of fastapi_template/main.py
from fastapi_template.core.auth import AuthMiddleware

# Inside create_app(), above LoggingMiddleware
application.add_middleware(AuthMiddleware, configuration=configuration)
```

Leave the call where it is: `LoggingMiddleware` must stay the last one added.

### Option 1: No Authentication (Development Only)

For local development without any authentication:

```bash
# .env
AUTH_PROVIDER_TYPE=none
# Don't uncomment AuthMiddleware in fastapi_template/main.py
```

**Behavior**:
- All endpoints accessible without tokens
- Requests have no user context
- Perfect for local development and testing

**When to use**:
- Local development
- Integration testing
- Prototyping

---

### Option 2: Ory (Recommended for Multi-Tenant SaaS)

Ory is an open-source identity and access management platform, perfect for multi-tenant applications.

**Prerequisites**:
1. Create Ory account at https://console.ory.sh
2. Create a new Ory project
3. Get your tenant ID (appears in console URLs)

**Configuration**:

```bash
# .env
AUTH_PROVIDER_TYPE=ory
AUTH_PROVIDER_URL=https://your-tenant.ory.sh
AUTH_PROVIDER_ISSUER=https://your-tenant.ory.sh/
JWT_PUBLIC_KEY=<PEM public key for local JWT verification>
```

**Enable middleware** in `fastapi_template/main.py` by uncommenting the
[authentication lines](#enabling-the-authentication-middleware).

**Test integration**:

```bash
# Login creates JWT token
curl -X POST https://your-tenant.ory.sh/oauth2/token \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "client_id=...&client_secret=...&grant_type=client_credentials"

# Use token to call your API
curl http://localhost:8000/users \
  -H "Authorization: Bearer $TOKEN"
```

For detailed setup, see the [Ory documentation](https://www.ory.sh/docs/).

---

### Option 3: Auth0

Auth0 is a cloud-based identity provider with easy setup and rich features.

**Prerequisites**:
1. Create Auth0 account at https://auth0.com
2. Create a new Auth0 application
3. Get your domain (e.g., `your-domain.auth0.com`)

**Configuration**:

```bash
# .env
AUTH_PROVIDER_TYPE=auth0
AUTH_PROVIDER_URL=https://your-domain.auth0.com
AUTH_PROVIDER_ISSUER=https://your-domain.auth0.com/
AUTH_PROVIDER_AUDIENCE=your-api-identifier
JWT_PUBLIC_KEY=<inject PEM public key from your provider>
```

**Enable middleware** in `fastapi_template/main.py` by uncommenting the
[authentication lines](#enabling-the-authentication-middleware).

**Get JWKS URL**:

```bash
# Visit in browser:
https://your-domain.auth0.com/.well-known/openid-configuration

# The jwks_uri field gives you the JWKS URL
```

**Test integration**:

```bash
# Get token via Auth0 (requires configured client)
# Then use token with your API:
curl http://localhost:8000/users \
  -H "Authorization: Bearer $TOKEN"
```

For detailed setup, see the [Auth0 documentation](https://auth0.com/docs/).

---

### Option 4: Keycloak

Keycloak is an open-source identity provider suitable for self-hosted deployments.

**Prerequisites**:
1. Deploy Keycloak (docker, helm, or on-premises)
2. Create a realm
3. Create a client application
4. Get your realm URL (e.g., `https://keycloak.example.com/realms/myrealm`)

**Configuration**:

```bash
# .env
AUTH_PROVIDER_TYPE=keycloak
AUTH_PROVIDER_URL=https://keycloak.example.com/realms/myrealm
AUTH_PROVIDER_ISSUER=https://keycloak.example.com/realms/myrealm
KEYCLOAK_CLIENT_ID=api-client
KEYCLOAK_CLIENT_SECRET=<inject from secret manager>
# Optional PEM key: use it for local JWT validation. Without it, introspection requires the client pair.
JWT_PUBLIC_KEY=<PEM public key, or omit for authenticated introspection>
```

**Enable middleware** in `fastapi_template/main.py` by uncommenting the
[authentication lines](#enabling-the-authentication-middleware).

**Start Keycloak locally** (for testing):

```bash
docker run -d \
  -e KEYCLOAK_ADMIN=admin \
  -e KEYCLOAK_ADMIN_PASSWORD=admin \
  -p 8080:8080 \
  quay.io/keycloak/keycloak:latest \
  start-dev
```

Then visit http://localhost:8080 and follow setup wizard.

For detailed setup, see the [Keycloak documentation](https://www.keycloak.org/documentation).

---

### Option 5: AWS Cognito

AWS Cognito is managed by Amazon, ideal if you're already in AWS ecosystem.

**Prerequisites**:
1. Create AWS Cognito User Pool in AWS Console
2. Create an App Client
3. Get your user pool ID and region

**Configuration**:

```bash
# .env
AUTH_PROVIDER_TYPE=cognito
AUTH_PROVIDER_URL=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_xxxxxxxxx
AUTH_PROVIDER_ISSUER=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_xxxxxxxxx
# Leave unset if you accept plain access tokens (see below).
# AUTH_PROVIDER_AUDIENCE=<Cognito app client ID>
# JWT_PUBLIC_KEY is optional; Cognito JWKS is fetched from AUTH_PROVIDER_URL when omitted.
```

`AUTH_PROVIDER_AUDIENCE` checks only the `aud` claim. Cognito ID tokens carry
the app client ID there. Cognito access tokens have no `aud` unless resource
binding is used, and then it holds the resource URL. Ordinary access tokens
carry `client_id` instead, which this setting does not read, so every one gets
401 once an audience is set. Deployments that accept plain access tokens should
leave it unset.

**Enable middleware** in `fastapi_template/main.py` by uncommenting the
[authentication lines](#enabling-the-authentication-middleware).

**Get JWKS URL** (can also construct from user pool ID):

```bash
# Format: https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}/.well-known/jwks.json
# Example: https://cognito-idp.us-east-1.amazonaws.com/us-east-1_abc123xyz/.well-known/jwks.json
```

For detailed setup, see the [AWS Cognito documentation](https://docs.aws.amazon.com/cognito/).

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
## Tenant Isolation Configuration

Control whether your application supports single-tenant or multi-tenant isolation.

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

Set `PUBLIC_SINGLE_TENANT=false` to opt out. Complete Oathkeeper gateway trust
also disables public mode. The shared actor does not satisfy dependencies that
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
STORAGE_PROVIDER=s3
STORAGE_AWS_BUCKET=my-app-uploads
STORAGE_AWS_REGION=us-east-1
STORAGE_AWS_ACCESS_KEY_ID=AKIA...
STORAGE_AWS_SECRET_ACCESS_KEY=...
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
METRICS_ENABLED=true                       # Prometheus metrics
LOG_LEVEL=info                             # Logging verbosity
LOG_FORMAT=json                            # Output format
STRUCTURED_LOGGING=true                    # Include request context
```

**Metrics endpoint**:
```bash
curl http://localhost:8000/metrics
```

**Metrics include**:
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `users_created_total` - Total users created
- `organizations_created_total` - Total organizations
- `documents_uploaded_total` - File uploads
<!-- COPIER:PROFILE-DEMO-END -->
- `http_requests_duration_seconds` - Request latency
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `db_query_duration_seconds` - Query duration
<!-- COPIER:PROFILE-DEMO-END -->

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
presence of `REDIS_URL`** — the same variable Socket.IO uses. There is no
separate enable flag; an unset or unreachable Redis makes every cache operation
a silent no-op (graceful degradation).

```bash
# .env
REDIS_URL=redis://localhost:6379/0         # Shared with Socket.IO; enables caching when set
REDIS_POOL_SIZE=10                         # Max connections in the cache pool (1–100)
REDIS_POOL_TIMEOUT=5                       # Seconds to wait for a pooled connection (≥1)
REDIS_SOCKET_CONNECT_TIMEOUT=5             # Seconds to establish a socket connection (≥1)
REDIS_SOCKET_TIMEOUT=5                     # Seconds for socket operations (≥1)
REDIS_DEFAULT_TTL=3600                     # Default cache TTL in seconds (60–86400)
CACHE_KEY_PREFIX=                          # Key namespace prefix (defaults to app_name when empty)
```

**Environment variables**:

- `REDIS_URL` — connection URL (`redis://host:port/db`). Shared with the
  Socket.IO layer. When unset, caching is disabled.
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
Copier preserves an existing `.env` during updates. Socket.IO inherits this
allowlist unless `SOCKETIO_CORS_ORIGINS` overrides it. See the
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
`DATABASE_URL` value. Copier keeps existing `.env` files, so edit preserved
`.env` files directly.

### Development Setup

```bash
# .env
SECRET_KEY=dev-key-do-not-use-in-production
DEBUG=true
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/myapp
ENVIRONMENT=development
AUTH_PROVIDER_TYPE=none
ENFORCE_TENANT_ISOLATION=false
STORAGE_PROVIDER=local
STORAGE_LOCAL_PATH=./uploads
ACTIVITY_LOGGING_ENABLED=true
METRICS_ENABLED=true
LOG_LEVEL=debug
CORS_ALLOWED_ORIGINS=http://localhost:5173
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Production Setup (Auth0 + S3)

```bash
# .env
SECRET_KEY=<generate: python -c "import secrets; print(secrets.token_urlsafe(32))">
DEBUG=false
DATABASE_URL=postgresql+psycopg://user:password@prod-db.example.com:5432/app_prod
ENVIRONMENT=production
AUTH_PROVIDER_TYPE=auth0
AUTH_PROVIDER_URL=https://your-domain.auth0.com
AUTH_PROVIDER_ISSUER=https://your-domain.auth0.com/
AUTH_PROVIDER_AUDIENCE=your-api-identifier
JWT_PUBLIC_KEY=<inject PEM public key from provider>
ENFORCE_TENANT_ISOLATION=true
STORAGE_PROVIDER=s3
STORAGE_AWS_BUCKET=app-uploads-prod
STORAGE_AWS_REGION=us-east-1
ACTIVITY_LOGGING_ENABLED=true
METRICS_ENABLED=true
LOG_LEVEL=info
CORS_ALLOWED_ORIGINS=https://app.example.com,https://admin.example.com
```

### SaaS Setup (Ory + Multi-Tenant)

```bash
# .env
SECRET_KEY=<generate random 32+ chars>
DEBUG=false
DATABASE_URL=postgresql+psycopg://...
ENVIRONMENT=production
AUTH_PROVIDER_TYPE=ory
AUTH_PROVIDER_URL=https://your-tenant.ory.sh
AUTH_PROVIDER_ISSUER=https://your-tenant.ory.sh/
JWT_PUBLIC_KEY=<inject PEM public key from provider>
ENFORCE_TENANT_ISOLATION=true  # CRITICAL for SaaS
STORAGE_PROVIDER=s3
STORAGE_AWS_BUCKET=saas-uploads
ACTIVITY_LOGGING_ENABLED=true  # For compliance
METRICS_ENABLED=true
LOG_LEVEL=info
```

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Validation Checklist

**Before deploying to production**, verify:

- [ ] `SECRET_KEY` is set to a random 32+ character value
- [ ] `SECRET_KEY` is NOT committed to git
- [ ] `DEBUG=false`
- [ ] `DATABASE_URL` points to production database (not local)
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] `AUTH_PROVIDER_TYPE` is configured (not `none`)
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] Auth provider credentials are set (JWKS URL, etc.)
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- [ ] `ENFORCE_TENANT_ISOLATION=true` (if multi-tenant)
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- [ ] `STORAGE_PROVIDER` is configured (S3, Azure, or GCS - not local)
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- [ ] All storage credentials are set
<!-- COPIER:PROFILE-DEMO-END -->
- [ ] `.env` file is in `.gitignore` (never commit)
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- [ ] `ACTIVITY_LOGGING_ENABLED=true` (for compliance)
<!-- COPIER:PROFILE-DEMO-END -->
- [ ] `METRICS_ENABLED=true` (for monitoring)
- [ ] `LOG_LEVEL=info` (not debug)
- [ ] `ENVIRONMENT=production`
- [ ] All tests pass: `uv run pytest tests/`
- [ ] Linting passes: `uv run ruff check .`
- [ ] Type checking passes: `uv run mypy .`
- [ ] `CORS_ALLOWED_ORIGINS` includes your frontend domains only

---

## Environment Variable Security

**CRITICAL**: Never commit `.env` file to git!

```bash
# .gitignore
.env
.env.local
.env.*.local
```

**Secure practices**:
1. Generate `SECRET_KEY` with: `python -c "import secrets; print(secrets.token_urlsafe(32))"`
2. Use different keys for dev, staging, production
3. Rotate credentials periodically
4. Use secrets management (AWS Secrets Manager, Azure Key Vault, etc.) in production
5. Use IAM roles instead of hardcoding credentials when possible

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
