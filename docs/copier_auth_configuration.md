# Authentication Configuration Guide

Guide for configuring authentication providers in the FastAPI template.

## Overview

The fastapi_template supports multiple authentication providers. This document explains how to configure authentication for your deployment.

## Supported Authentication Providers

| Provider | Type | Best For |
|----------|------|----------|
| `none` | No authentication | Public APIs, development |
| `ory` | Open source, self-hosted | Self-hosted, privacy-focused |
| `auth0` | Commercial SaaS | Enterprise, quick setup |
| `keycloak` | Open source | Self-hosted, enterprise |
| `cognito` | AWS managed | AWS-native applications |

## Configuration

### Environment Variables

Configure authentication via environment variables in your `.env` file:

```bash
# .env

# Authentication provider selection
AUTH_PROVIDER_TYPE=keycloak  # Options: none, ory, auth0, keycloak, cognito

# Direct provider settings (only used when AUTH_PROVIDER_TYPE is not none):
AUTH_PROVIDER_URL=https://keycloak.example.com/realms/your-realm
AUTH_PROVIDER_ISSUER=https://keycloak.example.com/realms/your-realm
AUTH_PROVIDER_AUDIENCE=your-api-client-id  # Optional, case-sensitive JWT aud
JWT_ALGORITHM=RS256
# Needed to validate locally, and whenever an audience is set (except Cognito):
JWT_PUBLIC_KEY="-----BEGIN PUBLIC KEY-----\n...\n-----END PUBLIC KEY-----"
KEYCLOAK_CLIENT_ID=api-client
KEYCLOAK_CLIENT_SECRET=<inject from secret manager>

# When authentication is disabled:
# AUTH_PROVIDER_TYPE=none
# AUTH_PROVIDER_URL and other auth vars are optional
```

``AUTH_PROVIDER_AUDIENCE`` applies to direct provider JWTs. When unset, a token
without ``aud`` can validate, while a token carrying ``aud`` is rejected by
PyJWT because no expected audience was supplied. When set, JWT verification is
strict: use ``JWT_PUBLIC_KEY`` or Cognito JWKS, and a failed JWT check is final.
``OATHKEEPER_AUDIENCE`` is separate and applies only to gateway-signed JWTs.

Keycloak can use ``JWT_PUBLIC_KEY`` alone for local validation. Introspection
requires both client fields above and an HTTPS realm URL. Store the secret in
your deployment secret manager. Cognito can omit ``JWT_PUBLIC_KEY`` and fetch
its JWKS from ``AUTH_PROVIDER_URL``.

For Cognito, ``AUTH_PROVIDER_AUDIENCE`` checks only the ``aud`` claim. ID tokens
carry the app client ID there. Access tokens have no ``aud`` unless resource
binding is used, and then it holds the resource URL. Ordinary access tokens
carry ``client_id`` instead, so every one gets 401 once an audience is set.
Deployments that accept plain access tokens should leave it unset:

```bash
AUTH_PROVIDER_TYPE=cognito
# AUTH_PROVIDER_AUDIENCE=<Cognito app client ID>  # ID tokens only
```

### Trusting HTTP identity headers

Users routes require `X-User-ID` and `X-Email`, and reject them unless
`TRUST_GATEWAY_IDENTITY_HEADERS=true` is explicitly configured. Provider
settings and the separate Oathkeeper JWT verifier do not enable this trust.
Before opting in, keep the backend reachable only through a secured gateway,
strip every caller-supplied `X-User-ID` and `X-Email`, and inject both from the
authenticated identity. `X-Selected-Org` remains subject to backend membership
validation. This flag cannot verify network topology. The `external` profile
ships without Oathkeeper, so you must supply that gateway yourself.

### Storage Configuration

Configure file storage based on your environment:

```bash
# Local storage (development)
STORAGE_PROVIDER=local
STORAGE_LOCAL_PATH=./uploads

# AWS S3 (production)
STORAGE_PROVIDER=aws_s3
STORAGE_AWS_BUCKET=my-document-bucket
STORAGE_AWS_REGION=us-east-1

# Azure Blob Storage (production)
STORAGE_PROVIDER=azure
STORAGE_AZURE_CONTAINER=documents
STORAGE_AZURE_CONNECTION_STRING=DefaultEndpointsProtocol=https;...

# Google Cloud Storage (production)
STORAGE_PROVIDER=gcs
STORAGE_GCS_BUCKET=my-document-bucket
STORAGE_GCS_PROJECT_ID=my-project-id
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account-key.json
```

### Additional Configuration

```bash
# Tenant Isolation
ENFORCE_TENANT_ISOLATION=true  # or false for single-tenant mode

# CORS Configuration
CORS_ALLOWED_ORIGINS=http://localhost:5173

# Observability
ENABLE_METRICS=true
ACTIVITY_LOGGING_ENABLED=true
```

`CORS_ALLOWED_ORIGINS` accepts comma-separated origins. New projects can set
the Copier `cors_origins` answer; for existing projects, edit `.env` or the
deployment environment directly because Copier updates preserve `.env`.
Socket.IO uses this allowlist unless `SOCKETIO_CORS_ORIGINS` is set. The
[stack contract](https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract) documents shared ports,
OpenAPI export order, and realtime auth and event schemas.

<!-- COPIER:PROFILE-ORY-BEGIN -->
For existing Ory projects, the app setting updates FastAPI and the Socket.IO
fallback, not the Kratos browser allowlist. Update Kratos origins and return
URLs in `k8s/kratos-config.yaml` separately.
<!-- COPIER:PROFILE-ORY-END -->

## Core Configuration

The settings are defined in `fastapi_template/core/config.py`:

```python
# fastapi_template/core/config.py
from pydantic import SecretStr

class Settings(BaseSettings):
    # ... existing fields ...

    auth_provider_type: str = Field(
        default="none",
        alias="AUTH_PROVIDER_TYPE",
        description="Authentication provider",
    )

    auth_provider_url: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_URL",
    )

    auth_provider_issuer: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_ISSUER",
    )

    auth_provider_audience: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_AUDIENCE",
    )

    keycloak_client_id: str | None = Field(
        default=None,
        alias="KEYCLOAK_CLIENT_ID",
    )

    keycloak_client_secret: SecretStr | None = Field(
        default=None,
        alias="KEYCLOAK_CLIENT_SECRET",
    )

    jwt_algorithm: str = Field(
        default="RS256",
        alias="JWT_ALGORITHM",
    )

    jwt_public_key: str | None = Field(
        default=None,
        alias="JWT_PUBLIC_KEY",
    )
```

## Middleware Configuration

Authentication middleware is configured in `fastapi_template/main.py`. Both
middleware ship commented out: uncomment the import at the top of the module and
the matching call inside `create_app()`.

```python
# Top of fastapi_template/main.py
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core import tenants as tenant_isolation

# Inside create_app(), in this order (Starlette runs the last added first):

# When multi-tenant isolation is enabled (ENFORCE_TENANT_ISOLATION=true):
application.add_middleware(tenant_isolation.TenantIsolationMiddleware, configuration=configuration)

# When authentication is enabled (AUTH_PROVIDER_TYPE != 'none'):
application.add_middleware(AuthMiddleware, configuration=configuration)

# LoggingMiddleware is already added below these calls and must stay last.
```

Tenant isolation needs authentication, so do not enable it on its own.

To enable/disable authentication:
1. Set `AUTH_PROVIDER_TYPE` in your `.env` file
2. Configure the provider-specific settings
3. Restart the application

## Application identity mapping

Authentication verifies an external identity; it does not make the external
subject the application's user ID. `CurrentUser.id`, ownership checks,
membership lookups, Socket.IO `user_id` session fields, and `user_id` audit
fields use the primary key from `app_user`. `CurrentUser.subject` and
`CurrentUser.issuer` retain the verified external values separately.

Kratos identities resolve through `app_user.kratos_identity_id` on every
credentialed request, even when no organization is selected. Direct provider
tokens resolve through an exact `(issuer, subject)` row in the private
`provider_identity` table. A UUID-shaped subject is still a provider subject;
email equality and UUID equality never create a link. Unmapped identities
receive HTTP 401 or a refused Socket.IO connection. A mapped user without the
selected organization's membership receives HTTP 403 or a refused connection.
The request-scoped resolver caches only application UUIDs and membership
roles, never sessions, ORM rows, tokens, or credentials.

Before rollout, apply database migrations, then reconcile identity links from
authoritative account records. Verify existing Kratos registration links and
provision missing ones without changing application user IDs. Insert exact
issuer/subject pairs for direct providers in a trusted administrative
transaction. Resolve duplicate or conflicting assignments before deploying;
do not guess from matching email or UUID values. Confirm memberships, the
reserved standalone actor, HTTP access, Socket.IO rooms, and session fields.
Keep mapping rows during application rollback. A rollback build must preserve
the deployed identity and membership checks; otherwise disable affected access,
disconnect sockets, and verify authorization before restoring traffic. Schema
downgrade drops provider links and loses that mapping data.

Also check direct-provider tokens before rollout. An `org_id` or
`organization_id` claim must be absent or hold an application Organization
UUID, and both must agree when both are present. Any other value now fails
authentication: HTTP 401, or a refused Socket.IO connection. Auth0
Organizations issues `org_id` values such as `org_...`, which are rejected;
stop sending that claim or map it to the application Organization UUID in the
provider before deploying.

## Test Configuration

Test mocks are available for each auth provider:

```python
# fastapi_template/tests/conftest.py

# Import the appropriate mock for your auth provider:
from fastapi_template.tests.mocks.auth_providers import (
    mock_ory_provider,      # When using Ory
    mock_auth0_provider,    # When using Auth0
    mock_keycloak_provider, # When using Keycloak
    mock_cognito_provider,  # When using Cognito
)

# Tests will use mocked auth provider based on configuration
```

## Provider-Specific Setup

### Ory Setup

1. **Required Steps**:
   - Create Ory project at https://console.ory.sh
   - Get project URL (e.g., https://my-project.ory.sh)
   - Set AUTH_PROVIDER_URL

2. **Configuration**:
   - JWT algorithm defaults to RS256
   - Issuer defaults to provider URL
   - Test fixtures provided

3. **Documentation Reference**:
   - `docs/auth_providers/ory_setup.md`

### Auth0 Setup

1. **Required Steps**:
   - Create Auth0 application at https://manage.auth0.com
   - Get domain and application ID
   - Create API

2. **Configuration**:
   - JWKS endpoint configured automatically
   - Token introspection setup
   - Public key fetched automatically

3. **Documentation Reference**:
   - `docs/auth_providers/auth0_setup.md`

### Keycloak Setup

1. **Required Steps**:
   - Self-host or use managed Keycloak
   - Create realm
   - Create client application

2. **Configuration**:
   - Token endpoint configured
   - Token validation setup
   - JWKS URL set up

3. **Documentation Reference**:
   - `docs/auth_providers/keycloak_setup.md`

### Cognito Setup

1. **Required Steps**:
   - Create AWS Cognito user pool
   - Create app client
   - Configure resource server

2. **Configuration**:
   - User pool ID extraction
   - JWKS URL setup
   - Token validation

3. **Documentation Reference**:
   - `docs/auth_providers/cognito_setup.md`

## Quick Start

### 1. Configure Your Environment

```bash
cd fastapi_template

# Copy the example environment file
cp dotenv.example .env

# Edit .env with your settings:
# - Set DATABASE_URL
# - Set AUTH_PROVIDER_TYPE and related settings
# - Configure STORAGE_PROVIDER if needed
```

### 2. Run Database Migrations

```bash
uv run alembic upgrade head
```

### 3. Start Development Server

```bash
uv run fastapi dev fastapi_template/main.py
```

### 4. Verify Setup

```bash
# View API docs
open http://localhost:8000/docs

# Run tests
uv run pytest -v
```

## Advanced Configuration

### Custom Provider

For custom auth providers:

```python
# fastapi_template/core/auth_providers/custom.py

from fastapi_template.core.auth import AuthProvider

class CustomAuthProvider(AuthProvider):
    """Custom authentication provider implementation."""

    async def validate_token(self, token: str) -> dict:
        """Validate token with custom logic."""
        # Custom implementation
        pass
```

### Multiple Providers

For supporting multiple providers:

```python
# fastapi_template/core/auth.py

PRIMARY_PROVIDER = get_provider(settings.auth_provider_type)
FALLBACK_PROVIDERS = [...]

async def validate_token(token: str) -> dict:
    """Try primary, fall back to alternatives."""
    try:
        return await PRIMARY_PROVIDER.validate_token(token)
    except Exception:
        for provider in FALLBACK_PROVIDERS:
            try:
                return await provider.validate_token(token)
            except Exception:
                continue
        raise
```

## Testing Auth Providers

```bash
# Token validation unit tests
uv run pytest fastapi_template/tests/unit/test_auth_unit.py --no-cov

# Authentication security tests (needs Docker)
uv run pytest fastapi_template/tests/integration/test_auth_security.py -m "" --no-cov
```

## See Also

- [Auth Configuration](../fastapi_template/core/auth.py) - Authentication implementation
- [Resilience Patterns](resilience_patterns.md) - Handle auth provider outages
- [Testing External Services](testing_external_services.md) - Mock auth providers in tests
