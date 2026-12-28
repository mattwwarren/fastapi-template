"""FastAPI application entrypoint and middleware configuration.

Middleware Execution Order
--------------------------
FastAPI/Starlette middleware executes in REVERSE order of addition:
- Last added middleware = FIRST to process requests
- First added middleware = LAST to process requests

Verified request flow for the active stack (empirically confirmed via
app.user_middleware):
1. LoggingMiddleware - added last, executes first
2. AsyncRateLimitMiddleware (rate limiting) - added second
3. CORSMiddleware - added first, executes last before endpoint

Response flow is the reverse (CORS first, Logging last).

# COPIER:PROFILE-INTEGRATION-BEGIN
AuthMiddleware and TenantIsolationMiddleware ship commented out in
create_app() (public single-tenant mode registers tenant middleware itself).
Their application.add_middleware() calls are deliberately placed in this
order: Tenant, then Auth, then Logging (last). Uncommenting them in place
yields this execution order::

    Logging -> Auth -> Tenant -> AsyncRateLimitMiddleware -> CORS

Auth runs before Tenant so request.state.user exists when tenant
isolation checks it. See ARCHITECTURE.md's "Request lifecycle" section.

# COPIER:PROFILE-INTEGRATION-END
Performance Implications
------------------------

- CORS: Minimal overhead, only affects preflight requests
- Rate Limiting: Redis lookup per eligible request when REDIS_URL is set
  (~1-2ms), bounded by Redis socket timeouts and falling back to in-process
  memory on outage; in-process memory otherwise (per-worker, not shared across
  replicas)
- Structured Logging: ContextVar operations, negligible overhead (<0.1ms)

# COPIER:PROFILE-INTEGRATION-BEGIN
- Authentication: JWT validation (~5-10ms for RS256)
- Tenant Isolation: Database lookup if not cached (~5-20ms)
# COPIER:PROFILE-INTEGRATION-END

Each middleware below is commented with configuration requirements.
Uncomment sections as needed for your deployment.
"""

import inspect
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Protocol, cast

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi_pagination import add_pagination
from pydantic import ValidationError
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi import extension as slowapi_extension
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import _check_limits, _find_route_handler, _should_exempt
from slowapi.util import get_remote_address
from sqlalchemy import text

# COPIER:PUBLIC-IMPORT-BEGIN
from sqlalchemy.exc import ProgrammingError

# COPIER:PUBLIC-IMPORT-END
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

# COPIER:PROFILE-INTEGRATION-BEGIN
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.api.admin import router as admin_internal_router
from fastapi_template.api.admin import webhooks_router as admin_webhooks_router

# COPIER:PROFILE-ORY-END
from fastapi_template.api.routes import router as api_router

# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.cache import client as cache_client
from fastapi_template.cache.client import create_redis_client

# COPIER:PROFILE-DEMO-END
from fastapi_template.core.config import ConfigurationError, Settings
from fastapi_template.core.config import settings as default_settings
from fastapi_template.core.logging import LoggingMiddleware
from fastapi_template.core.metrics import metrics_app
from fastapi_template.core.pagination import configure_pagination

# COPIER:PUBLIC-IMPORT-BEGIN
from fastapi_template.core.tenants import TenantIsolationMiddleware, public_single_tenant_enabled

# COPIER:PUBLIC-IMPORT-END
from fastapi_template.db.session import PoolConfig, create_db_engine, create_session_maker

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.realtime import server as realtime_server

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.realtime.revocation import SocketRevocationWatcher

# COPIER:PROFILE-ORY-END
# COPIER:PUBLIC-IMPORT-BEGIN
from fastapi_template.services.single_tenant import provision_single_tenant_identity

# COPIER:PUBLIC-IMPORT-END

# COPIER:PROFILE-INTEGRATION-BEGIN
# Opt-in middleware: uncomment an import with its matching call in create_app().
# from fastapi_template.core import tenants as tenant_isolation
# from fastapi_template.core.auth import AuthMiddleware
# COPIER:PROFILE-INTEGRATION-END

logger = logging.getLogger(__name__)

# SlowAPI 0.1.10, the latest release, calls asyncio.iscoroutinefunction, which is
# deprecated in Python 3.14 and removed in 3.16. Its only use of the name
# `asyncio` is that call, so bind the name to `inspect`, which has the
# replacement. Remove once SlowAPI calls inspect.iscoroutinefunction itself.
vars(slowapi_extension)["asyncio"] = inspect


class _SlowAPILimiter(Protocol):
    def limit(self, limit_value: str) -> Callable[[Callable[..., object]], Callable[..., object]]:
        """Return SlowAPI's route decorator for one limit string."""


# COPIER:PROFILE-INTEGRATION-BEGIN
SOCKET_PATH = "/ws/socket.io/"


def _restore_socket_slash(app: ASGIApp) -> ASGIApp:
    """Serve the Socket.IO endpoint when a proxy drops its trailing slash.

    Oathkeeper forwards ``/ws/socket.io/`` upstream as ``/ws/socket.io``, which
    Engine.IO does not match.
    """

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"} and scope["path"] == SOCKET_PATH.rstrip("/"):
            scope = {**scope, "path": SOCKET_PATH}
        await app(scope, receive, send)

    return wrapped


def _lowercase_header_names(app: ASGIApp) -> ASGIApp:
    """Lowercase response header names, as ASGI requires.

    Engine.IO capitalizes its CORS headers, so CORSMiddleware appends a second
    Access-Control-Allow-Origin instead of replacing it, and browsers reject
    the Socket.IO polling response.
    """

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        async def send_lowercased(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(name.lower(), value) for name, value in message.get("headers", [])]
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, send_lowercased)

    return wrapped


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PUBLIC-BEGIN
_UNDEFINED_TABLE_SQLSTATE = "42P01"
# COPIER:PUBLIC-END


async def _initialize_database(app: FastAPI) -> None:
    """Create app database resources and complete database startup work."""
    configuration: Settings = app.state.settings
    app.state.tracer_provider = None
    # COPIER:PROFILE-DEMO-BEGIN
    app.state.redis_client = None
    # COPIER:PROFILE-DEMO-END

    pool_config = PoolConfig(
        size=configuration.db_pool_size,
        max_overflow=configuration.db_max_overflow,
        timeout=configuration.db_pool_timeout,
        recycle=configuration.db_pool_recycle,
        pre_ping=configuration.db_pool_pre_ping,
    )
    app.state.engine = create_db_engine(
        configuration.database_url,
        echo=configuration.sqlalchemy_echo,
        pool=pool_config,
    )
    app.state.async_session_maker = create_session_maker(app.state.engine)

    try:
        async with app.state.engine.begin() as connection:
            await connection.execute(text("SELECT 1"))
        safe_url = str(configuration.database_url).split("@")[-1]
        logger.info("Database connection successful: %s", safe_url)
    except Exception as exc:
        db_url = configuration.database_url
        error_msg = f"Failed to connect to database on startup: {exc}. Check DATABASE_URL={db_url}"
        raise RuntimeError(error_msg) from exc

    # COPIER:PUBLIC-BEGIN
    if getattr(app.state, "public_single_tenant_enabled", False) and public_single_tenant_enabled(configuration):
        try:
            async with app.state.async_session_maker.begin() as session:
                identity = await provision_single_tenant_identity(session)
        except ProgrammingError as exc:
            if getattr(exc.orig, "sqlstate", None) != _UNDEFINED_TABLE_SQLSTATE:
                raise
            error_msg = (
                'Database tables are missing: run "alembic upgrade head" before starting the app; '
                "public single-tenant mode provisions after migrations"
            )
            raise RuntimeError(error_msg) from exc
        app.state.single_tenant_identity = identity
    # COPIER:PUBLIC-END


async def _initialize_optional_services(app: FastAPI) -> None:
    """Initialize profile services and optional tracing for a ready app."""
    configuration: Settings = app.state.settings
    # COPIER:PROFILE-INTEGRATION-BEGIN
    sockets = realtime_server.init_sio(app.state.async_session_maker, configuration)
    sio_app = sockets[1]
    # COPIER:PROFILE-ORY-BEGIN
    app.state.socket_revocation_watcher = realtime_server.get_revocation_watcher(sockets[0])
    # COPIER:PROFILE-ORY-END
    app.mount("/ws", _restore_socket_slash(_lowercase_header_names(sio_app)))
    logger.info("socketio_mounted", extra={"path": SOCKET_PATH})

    # COPIER:PROFILE-INTEGRATION-END
    # COPIER:PROFILE-DEMO-BEGIN
    app.state.redis_client = await create_redis_client(configuration)
    if app.state.redis_client is not None:
        logger.info("Redis caching enabled")
    else:
        logger.warning("Redis caching disabled - cache operations will be no-ops")

    # COPIER:PROFILE-DEMO-END
    if configuration.otel_enabled:
        from fastapi_template.core.tracing import setup_tracing  # noqa: PLC0415

        app.state.tracer_provider = setup_tracing(app)
        logger.info("OpenTelemetry tracing enabled")
    else:
        app.state.tracer_provider = None


async def _shutdown_resources(app: FastAPI) -> None:
    """Close startup resources after normal shutdown or a failed startup."""
    if getattr(app.state, "tracer_provider", None) is not None:
        from fastapi_template.core.tracing import shutdown_tracing  # noqa: PLC0415

        shutdown_tracing(app, app.state.tracer_provider)
        logger.info("OpenTelemetry tracing shut down")
    # COPIER:PROFILE-ORY-BEGIN
    watcher = getattr(app.state, "socket_revocation_watcher", None)
    if isinstance(watcher, SocketRevocationWatcher):
        await watcher.close()
        app.state.socket_revocation_watcher = None
    # COPIER:PROFILE-ORY-END
    if getattr(app.state, "engine", None) is not None:
        logger.info("Shutting down: draining database connection pool")
        await app.state.engine.dispose()
    # COPIER:PUBLIC-BEGIN
    app.state.single_tenant_identity = None
    # COPIER:PUBLIC-END
    # COPIER:PROFILE-DEMO-BEGIN
    if getattr(app.state, "redis_client", None) is not None:
        await app.state.redis_client.aclose()
        cache_client.redis_client = None
        app.state.redis_client = None
        logger.info("Redis cache connection closed")
    # COPIER:PROFILE-DEMO-END
    logger.info("Shutdown complete: all database connections closed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Application lifespan - initialize and cleanup resources.

    Replaces deprecated @app.on_event("startup") and @app.on_event("shutdown").
    Initializes database engine and session maker, validates connectivity,
    and ensures proper cleanup on shutdown.

    This pattern is pytest-xdist compatible because each test worker can
    inject its own engine/session_maker into app.state via fixtures,
    rather than relying on module-level globals.

    Yields:
        None after startup completes, resumes for shutdown on context exit.
    """
    configuration: Settings = app.state.settings
    # Startup: Validate configuration first (fail fast on misconfiguration)
    try:
        config_warnings = configuration.validate_config()
        for warning in config_warnings:
            logger.warning("Configuration warning: %s", warning)
    except ConfigurationError:
        logger.exception("Configuration validation failed")
        raise

    try:
        await _initialize_database(app)
        await _initialize_optional_services(app)
    except Exception:
        await _shutdown_resources(app)
        raise

    # COPIER:PUBLIC-BEGIN
    if getattr(app.state, "single_tenant_identity", None) is not None:
        logger.info("Application running in single-tenant mode with shared default actor")
    # COPIER:PUBLIC-END

    try:
        yield
    finally:
        await _shutdown_resources(app)


# Rate Limiting Middleware
# Default limits: 100 requests/minute and 2000 requests/hour per remote address
# and URL path. With the locked FastAPI and SlowAPI versions, the middleware
# resolves directly registered routes such as /openapi.json, /docs,
# /docs/oauth2-redirect, and /redoc, but skips routes added through included
# routers or mounted ASGI applications. Explicit route decorators still apply
# their own limits; verify coverage for intended public routes and arrange edge
# enforcement where needed.
#
# Requires: pip install slowapi
#
# Storage backend follows REDIS_URL: set -> Redis-backed (shared across
# replicas/workers); unset -> in-process memory (per-worker only). Redis
# outages use slowapi's in-process fallback with the same default limits after
# the configured socket timeouts expire.
#
# Per-endpoint limits use the limiter owned by each app, so register a limited
# route inside create_app(), after application.state.limiter is set. Define the
# handler without a route decorator (not on a router as well); it must take a
# `request: Request` argument:
#   application.add_api_route(
#       "/sensitive-endpoint",
#       _route_limit(application, "10/minute")(sensitive_operation),
#       methods=["GET"],
#   )
#
# The handler must be a plain `def`, not `async def`. SlowAPI checks a decorated
# route inside its own wrapper (AsyncRateLimitMiddleware skips it) with blocking
# storage I/O. FastAPI runs a `def` handler's wrapper in the threadpool; an
# `async def` wrapper runs on the event loop, so slow Redis stalls the worker.
#
# Documentation: https://slowapi.readthedocs.io/
def _route_limit(
    application: FastAPI,
    limit_value: str,
) -> Callable[[Callable[..., object]], Callable[..., object]]:
    """Decorate one route with its app-owned SlowAPI limiter."""
    limiter = cast(_SlowAPILimiter, application.state.limiter)
    return limiter.limit(limit_value)


def _rate_limit_storage_uri(configuration: Settings | None = None) -> str | None:
    """Resolve the slowapi storage backend from REDIS_URL.

    Mirrors realtime.server's REDIS_URL-presence convention: set -> Redis-
    backed (shared across replicas/workers); unset -> in-process memory
    (per-worker limits only), which is safe only for a single-replica,
    single-worker deployment.
    """
    selected = configuration if configuration is not None else default_settings
    if not selected.redis_url:
        logger.warning(
            "Rate limiting storage is in-process memory (REDIS_URL not set) - "
            "limits are per-worker and NOT shared across replicas"
        )
        return None

    safe_url = selected.redis_url.split("@")[-1]
    logger.info("Rate limiting storage backend: Redis (%s)", safe_url)
    return selected.redis_url


class AsyncRateLimitMiddleware(BaseHTTPMiddleware):
    """Run slowapi's synchronous storage checks outside the event loop."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        app = request.app
        limiter: Limiter = app.state.limiter

        if not limiter.enabled:
            return await call_next(request)

        handler = _find_route_handler(app.routes, request.scope)
        if _should_exempt(limiter, handler):
            return await call_next(request)

        exception_handler, should_inject_headers, exc = await run_in_threadpool(
            _check_limits, limiter, request, handler, app
        )
        if exception_handler is not None and exc is not None:
            if inspect.iscoroutinefunction(exception_handler):
                async_response: Response = await exception_handler(request, exc)
                return async_response
            sync_response: Response = exception_handler(request, exc)
            return sync_response

        response = await call_next(request)
        if should_inject_headers:
            response = limiter._inject_headers(response, request.state.view_rate_limit)
        return response


def _rate_limit_storage_options(configuration: Settings | None = None) -> dict[str, int]:
    """Return numeric Redis socket timeouts required by redis-py."""
    selected = configuration if configuration is not None else default_settings
    return {
        "socket_connect_timeout": selected.redis_socket_connect_timeout,
        "socket_timeout": selected.redis_socket_timeout,
    }


# Global Exception Handlers
# These provide consistent error responses across the entire API


def _validation_details(
    exc: RequestValidationError | ValidationError,
) -> list[dict[str, object]]:
    """Return validation details without rejected input or exception context.

    Only each error's location, message, and type are exposed to callers.
    """
    return [
        {
            "loc": list(error["loc"]),
            "msg": error["msg"],
            "type": error["type"],
        }
        for error in exc.errors()
    ]


async def validation_exception_handler(
    request: Request,  # noqa: ARG001 - Required by FastAPI signature
    exc: Exception,
) -> JSONResponse:
    """Handle Pydantic validation errors from request payloads.

    Return location, message, and type for each error, omitting rejected input
    and exception context. FastAPI uses RequestValidationError for request body
    validation failures.
    """
    if not isinstance(exc, RequestValidationError):
        msg = "Request validation handler received an unexpected exception"
        raise TypeError(msg)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "status_code": status.HTTP_422_UNPROCESSABLE_CONTENT,
            "error_code": "VALIDATION_ERROR",
            "message": "Request validation failed",
            "details": _validation_details(exc),
        },
    )


async def pydantic_validation_exception_handler(
    request: Request,  # noqa: ARG001 - Required by FastAPI signature
    exc: Exception,
) -> JSONResponse:
    """Handle Pydantic validation errors from internal model validation.

    Return location, message, and type for each error, omitting rejected input
    and exception context. This catches ValidationError raised in the service
    layer or business logic.
    """
    if not isinstance(exc, ValidationError):
        msg = "Pydantic validation handler received an unexpected exception"
        raise TypeError(msg)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "status_code": status.HTTP_422_UNPROCESSABLE_CONTENT,
            "error_code": "VALIDATION_ERROR",
            "message": "Data validation failed",
            "details": _validation_details(exc),
        },
    )


async def value_error_exception_handler(
    request: Request,  # noqa: ARG001 - Required by FastAPI signature
    exc: Exception,
) -> JSONResponse:
    """Handle ValueError as 400 Bad Request.

    ValueError typically indicates invalid input data that passed initial
    validation but failed business logic validation (e.g., invalid UUID format,
    out-of-range values).
    """
    if not isinstance(exc, ValueError):
        msg = "ValueError handler received an unexpected exception"
        raise TypeError(msg)
    error_message = str(exc) if str(exc) else "Invalid value provided"
    logger.warning("ValueError in request: %s", error_message, exc_info=exc)
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "status_code": status.HTTP_400_BAD_REQUEST,
            "error_code": "INVALID_VALUE",
            "message": error_message,
        },
    )


async def type_error_exception_handler(
    request: Request,  # noqa: ARG001 - Required by FastAPI signature
    exc: Exception,
) -> JSONResponse:
    """Handle TypeError as 400 Bad Request.

    TypeError typically indicates incorrect data types in the request,
    which suggests a client error in how the API is being called.
    """
    if not isinstance(exc, TypeError):
        msg = "TypeError handler received an unexpected exception"
        raise TypeError(msg)
    error_message = str(exc) if str(exc) else "Invalid type provided"
    logger.warning("TypeError in request: %s", error_message, exc_info=exc)
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "status_code": status.HTTP_400_BAD_REQUEST,
            "error_code": "INVALID_TYPE",
            "message": error_message,
        },
    )


async def generic_exception_handler(
    request: Request,  # noqa: ARG001 - Required by FastAPI signature
    exc: Exception,
) -> JSONResponse:
    """Handle unexpected exceptions as 500 Internal Server Error.

    Logs full exception details for debugging but returns sanitized message
    to clients to avoid leaking internal implementation details.
    This is a catch-all handler for any unhandled exceptions.
    """
    # Log full exception details for debugging
    logger.exception("Unhandled exception in request", exc_info=exc)

    # Return sanitized error to client (no internal details)
    sanitized_message = "An internal server error occurred"
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
            "error_code": "INTERNAL_ERROR",
            "message": sanitized_message,
        },
    )


async def _rate_limit_exception_handler(request: Request, exc: Exception) -> Response:
    """Adapt slowapi's handler to Starlette's application exception contract."""
    if not isinstance(exc, RateLimitExceeded):
        msg = "Rate limit handler received an unexpected exception"
        raise TypeError(msg)
    return _rate_limit_exceeded_handler(request, exc)


def _create_limiter(configuration: Settings) -> Limiter:
    """Create limiter state owned by one application instance."""
    return Limiter(
        key_func=get_remote_address,
        default_limits=["100/minute", "2000/hour"],
        storage_uri=_rate_limit_storage_uri(configuration),
        # SlowAPI's annotation is string-only; the Redis backend requires numeric socket timeouts.
        storage_options=cast(dict[str, str], _rate_limit_storage_options(configuration)),
        in_memory_fallback=["100/minute", "2000/hour"],
        in_memory_fallback_enabled=True,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a fresh FastAPI application around one selected configuration."""
    configuration = settings if settings is not None else default_settings
    application = FastAPI(title=configuration.app_name, lifespan=lifespan)
    application.state.settings = configuration

    application.include_router(api_router)
    # COPIER:PROFILE-ORY-BEGIN
    # Internal/admin endpoints (/_admin namespace)
    # SECURITY: Must be blocked from external access via Traefik
    application.include_router(admin_internal_router)
    application.include_router(admin_webhooks_router)
    # COPIER:PROFILE-ORY-END
    configure_pagination(configuration)
    add_pagination(application)

    if configuration.enable_metrics:
        application.mount("/metrics", metrics_app)

    # Middleware is processed in reverse order: last added executes first.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=configuration.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Selected-Org"],
    )
    application.state.limiter = _create_limiter(configuration)
    application.add_middleware(AsyncRateLimitMiddleware)

    # COPIER:PUBLIC-BEGIN
    application.state.public_single_tenant_enabled = public_single_tenant_enabled(configuration)
    if application.state.public_single_tenant_enabled:
        application.add_middleware(TenantIsolationMiddleware, configuration=configuration)
    # COPIER:PUBLIC-END

    # COPIER:PROFILE-INTEGRATION-BEGIN
    # Tenant isolation and authentication remain opt-in, and tenant isolation
    # needs authentication. Add order is Tenant, then Auth, then Logging: the last
    # added executes first, so Auth sets request.state.user before Tenant reads it.
    # Uncomment the matching import at the top of this module too.
    # application.add_middleware(tenant_isolation.TenantIsolationMiddleware, configuration=configuration)
    # application.add_middleware(AuthMiddleware, configuration=configuration)

    # COPIER:PROFILE-INTEGRATION-END
    application.add_middleware(LoggingMiddleware, configuration=configuration)

    application.add_exception_handler(RateLimitExceeded, _rate_limit_exception_handler)
    application.add_exception_handler(RequestValidationError, validation_exception_handler)
    application.add_exception_handler(ValidationError, pydantic_validation_exception_handler)
    application.add_exception_handler(ValueError, value_error_exception_handler)
    application.add_exception_handler(TypeError, type_error_exception_handler)
    application.add_exception_handler(Exception, generic_exception_handler)
    return application


app = create_app()
