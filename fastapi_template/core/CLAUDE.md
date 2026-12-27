# Core Infrastructure

Configuration, middleware, and cross-cutting concerns.

## PEP 563 Warning

Do not add `from __future__ import annotations` to dependency modules that
FastAPI evaluates at runtime. PEP 563 converts `Annotated[..., Depends(...)]`
to strings and breaks dependency injection.

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- `auth.py` (defines `CurrentUserFromHeaders`, `OptionalUserFromHeaders`, `CurrentUserDep`)
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- `tenants.py` (defines `TenantDep`)
- `permissions.py` (defines `RequireOwner`, `RequireAdmin`, `RequireMember`)
<!-- COPIER:PROFILE-DEMO-END -->

## Configuration (`config.py`)

```python
class Settings(BaseSettings):
    database_url: str = Field(alias="DATABASE_URL")
    environment: str = "local"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")
```

- Inherits `BaseSettings` from `pydantic_settings`
- All env vars via `Field(alias="ENV_VAR_NAME")`
- Validation: `@field_validator` methods, raises `ConfigurationError(ValueError)` on errors
- Provider enums use `StrEnum`
- Computed properties cached via `PrivateAttr(default=None)`

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Auth Dependencies

```python
# Required auth - raises 401 if headers missing
current_user: CurrentUserFromHeaders

# Optional identity - returns None only when all Oathkeeper headers are absent
current_user: OptionalUserFromHeaders
```

Both read Oathkeeper-injected headers (`X-User-ID`, `X-Email`, and optional `X-Selected-Org`). The optional dependency returns `None` only when all three are absent. Partial or malformed supplied credentials keep the required parser's errors, and selected organizations use the same membership check and audit event as the required dependency.

Optional identity supports personalization; it does not establish tenant authority. Endpoints that access tenant data still need `TenantDep`.

Both dependencies return 401 for supplied identity headers unless `TRUST_GATEWAY_IDENTITY_HEADERS=true` (default `false`). Set it only when the backend is reachable through a trusted gateway alone, and that gateway strips client-supplied identity headers and injects only values verified by Oathkeeper.
<!-- COPIER:PROFILE-INTEGRATION-END -->

<!-- COPIER:PROFILE-DEMO-BEGIN -->
Demo endpoints that read tenant data use `TenantDep` from `tenants.py`.
`permissions.py` supplies role checks for demo organization and membership
routes.
<!-- COPIER:PROFILE-DEMO-END -->

## Middleware

```python
class MyMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, setting: str) -> None:
        super().__init__(app)
        self.setting = setting

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        return response
```

- Constants at module level: `MAX_REQUEST_SIZE_BYTES_DEFAULT = 50 * 1024 * 1024`
- Logging threshold: `log_func = LOGGER.warning if response.status_code >= 400 else LOGGER.info`
- Keep the common `/metrics` mount protected at the network edge.
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- Tenant route exemptions share the case-sensitive, full-path rules in
  `core/exemptions.py`; add a narrow compiled pattern and choose the tenant
  exemption explicitly.
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
- Auth route exemptions share the case-sensitive, full-path rules in
  `core/exemptions.py`; add a narrow compiled pattern and choose the auth
  exemption explicitly. `/redoc` is tenant-exempt but still requires a token
  when auth is enabled.
<!-- COPIER:PROFILE-INTEGRATION-END -->

## Logging

Module-level logger everywhere:

```python
LOGGER = logging.getLogger(__name__)
LOGGER.info("event_name", extra={"key": "value"})
```
