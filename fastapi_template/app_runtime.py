"""Shared database startup, disposal, and HTTP error handling for app factories."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from importlib import import_module
from typing import cast

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text

from fastapi_template.core.config import ConfigurationError, Settings
from fastapi_template.db.session import PoolConfig, create_db_engine, create_session_maker

logger = logging.getLogger(__name__)


async def initialize_database(app: FastAPI) -> None:
    """Create one app's engine and session maker, then verify its database."""
    configuration: Settings = app.state.settings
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

    safe_url = str(configuration.database_url).split("@")[-1]
    try:
        async with app.state.engine.begin() as connection:
            await connection.execute(text("SELECT 1"))
        logger.info("Database connection successful: %s", safe_url)
    except Exception as exc:
        error_msg = f"Failed to connect to database on startup: {exc}. Check DATABASE_URL={safe_url}"
        raise RuntimeError(error_msg) from exc


async def shutdown_runtime(app: FastAPI) -> None:
    """Stop optional tracing and dispose of this app's database engine."""
    tracer_provider = getattr(app.state, "tracer_provider", None)
    if tracer_provider is not None:
        tracing_module = import_module("fastapi_template.core.tracing")
        shutdown_tracing = cast(Callable[[FastAPI, object], None], tracing_module.shutdown_tracing)
        shutdown_tracing(app, tracer_provider)
        app.state.tracer_provider = None
        logger.info("OpenTelemetry tracing shut down")

    engine = getattr(app.state, "engine", None)
    if engine is not None:
        logger.info("Shutting down: draining database connection pool")
        await engine.dispose()
        app.state.engine = None
    logger.info("Shutdown complete: all database connections closed")


async def _initialize_tracing(app: FastAPI) -> None:
    """Start tracing after the app's database engine exists."""
    configuration: Settings = app.state.settings
    app.state.tracer_provider = None
    if configuration.otel_enabled:
        tracing_module = import_module("fastapi_template.core.tracing")
        setup_tracing = cast(Callable[[FastAPI], object], tracing_module.setup_tracing)
        app.state.tracer_provider = setup_tracing(app)
        logger.info("OpenTelemetry tracing enabled")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Manage shared startup and cleanup for private app factories."""
    configuration: Settings = app.state.settings
    try:
        for warning in configuration.validate_config():
            logger.warning("Configuration warning: %s", warning)
    except ConfigurationError:
        logger.exception("Configuration validation failed")
        raise

    app.state.engine = None
    app.state.tracer_provider = None
    try:
        await initialize_database(app)
        await _initialize_tracing(app)
        yield
    finally:
        await shutdown_runtime(app)


def _validation_details(exc: RequestValidationError | ValidationError) -> list[dict[str, object]]:
    """Return validation details without rejected input or exception context."""
    return [
        {
            "loc": list(error["loc"]),
            "msg": error["msg"],
            "type": error["type"],
        }
        for error in exc.errors()
    ]


async def validation_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Return sanitized request validation errors."""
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


async def pydantic_validation_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Return sanitized service-layer Pydantic validation errors."""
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


async def value_error_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Translate a business validation ValueError into a sanitized 400."""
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


async def type_error_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Translate a bad request type into a sanitized 400."""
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


async def generic_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Log full server details but return a sanitized 500 envelope."""
    logger.exception("Unhandled exception in request", exc_info=exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
            "error_code": "INTERNAL_ERROR",
            "message": "An internal server error occurred",
        },
    )


def install_exception_handlers(application: FastAPI) -> None:
    """Install the shared, non-rate-limit HTTP exception adapters."""
    application.add_exception_handler(RequestValidationError, validation_exception_handler)
    application.add_exception_handler(ValidationError, pydantic_validation_exception_handler)
    application.add_exception_handler(ValueError, value_error_exception_handler)
    application.add_exception_handler(TypeError, type_error_exception_handler)
    application.add_exception_handler(Exception, generic_exception_handler)
