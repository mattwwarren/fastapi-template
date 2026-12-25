# Core Infrastructure

Configuration, middleware, auth, and cross-cutting concerns.

## PEP 563 Warning

**NEVER use `from __future__ import annotations` in this module.** Auth dependency definitions use `Annotated[..., Depends(...)]` which FastAPI evaluates at runtime. PEP 563 converts these to strings, breaking dependency injection.

Files that must NOT use PEP 563:
- `auth.py` (defines `CurrentUserFromHeaders`, `OptionalUserFromHeaders`, `CurrentUserDep`)
- `tenants.py` (defines `TenantDep`)
- `permissions.py` (defines `RequireOwner`, `RequireAdmin`, `RequireMember`)

## Configuration (`config.py`)

```python
class Settings(BaseSettings):
    database_url: str = Field(alias="DATABASE_URL")
    environment: str = Field(alias="ENVIRONMENT", default="development")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
```

- Inherits `BaseSettings` from `pydantic_settings`
- All env vars via `Field(alias="ENV_VAR_NAME")`
- Validation: `@field_validator` methods, raises `ConfigurationError(ValueError)` on errors
- Provider enums use `StrEnum`
- Computed properties cached via `PrivateAttr(default=None)`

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
- Auth and tenant route exemptions share the case-sensitive, full-path rules in `core/exemptions.py`; add a narrow compiled pattern there and choose `auth`, `tenant`, or both explicitly. `/redoc` is tenant-exempt but still requires a token when auth is enabled. Keep the metrics mount protected at the network edge.

## Logging

Module-level logger everywhere:

```python
LOGGER = logging.getLogger(__name__)
LOGGER.info("event_name", extra={"key": "value"})
```
