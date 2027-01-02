"""Tests for main.py exception handlers and lifespan events.

Tests the global exception handlers that provide consistent
error responses across the API. Handler tests invoke these adapters directly
and do not need the database fixtures overridden by unit/conftest.py.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError, field_validator
from pydantic_core import InitErrorDetails, PydanticCustomError
from starlette.requests import Request
from starlette.responses import Response

from fastapi_template.app_runtime import (
    generic_exception_handler,
    pydantic_validation_exception_handler,
    type_error_exception_handler,
    validation_exception_handler,
    value_error_exception_handler,
)
from fastapi_template.core.config import ConfigurationError, Settings
from fastapi_template.main import _rate_limit_exception_handler, lifespan

MAX_NAME_LENGTH = 64


class ValidationProbe(BaseModel):
    """Local validation contract for response redaction coverage."""

    email: str
    name: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        if "@" not in value:
            message = "Email must contain @"
            raise ValueError(message)
        return value

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if len(value) > MAX_NAME_LENGTH:
            message = f"Name must be {MAX_NAME_LENGTH} characters or fewer"
            raise ValueError(message)
        return value


def _invalid_user_validation() -> tuple[ValidationError, str, str]:
    invalid_email = "rejected-invalid-email"
    invalid_name = "RejectedSensitiveName-" + ("x" * MAX_NAME_LENGTH)

    with pytest.raises(ValidationError) as exc_info:
        ValidationProbe(email=invalid_email, name=invalid_name)

    errors = exc_info.value.errors()
    assert len(errors) == 2
    assert [error["loc"] for error in errors] == [("email",), ("name",)]
    context = errors[1].get("ctx")
    assert isinstance(context, dict)
    assert isinstance(context.get("error"), ValueError)
    return exc_info.value, invalid_email, invalid_name


def _expected_details(
    validation_error: ValidationError,
    prefix: tuple[str, ...] = (),
) -> list[dict[str, object]]:
    return [
        {"loc": [*prefix, *error["loc"]], "msg": error["msg"], "type": error["type"]}
        for error in validation_error.errors()
    ]


class TestValidationExceptionHandler:
    """Tests for RequestValidationError handler."""

    @pytest.mark.asyncio
    async def test_returns_422_with_details(self) -> None:
        """Should return 422 with validation error details."""
        mock_request = MagicMock()
        validation_error, invalid_email, invalid_name = _invalid_user_validation()
        errors = validation_error.errors()
        request_errors = [{**error, "loc": ("body", *error["loc"])} for error in errors]
        exc = RequestValidationError(errors=request_errors)

        response = await validation_exception_handler(mock_request, exc)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body = json.loads(bytes(response.body))
        assert body == {
            "status_code": HTTPStatus.UNPROCESSABLE_ENTITY,
            "error_code": "VALIDATION_ERROR",
            "message": "Request validation failed",
            "details": _expected_details(validation_error, ("body",)),
        }
        assert all(set(detail) == {"loc", "msg", "type"} for detail in body["details"])
        response_text = bytes(response.body).decode()
        assert not any(value in response_text for value in (invalid_email, invalid_name))


class TestPydanticValidationExceptionHandler:
    """Tests for Pydantic ValidationError handler."""

    @pytest.mark.asyncio
    async def test_returns_422_with_details(self) -> None:
        """Should return 422 with validation error details."""
        mock_request = MagicMock()
        validation_error, invalid_email, invalid_name = _invalid_user_validation()

        response = await pydantic_validation_exception_handler(mock_request, validation_error)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body = json.loads(bytes(response.body))
        assert body == {
            "status_code": HTTPStatus.UNPROCESSABLE_ENTITY,
            "error_code": "VALIDATION_ERROR",
            "message": "Data validation failed",
            "details": _expected_details(validation_error),
        }
        assert all(set(detail) == {"loc", "msg", "type"} for detail in body["details"])
        response_text = bytes(response.body).decode()
        assert not any(value in response_text for value in (invalid_email, invalid_name))

        # Keep a focused input-redaction case for a serializable Pydantic error.
        error = InitErrorDetails(
            type=PydanticCustomError("value_error", "Invalid value"),
            loc=("field",),
            input="bad_value",
        )
        exc = ValidationError.from_exception_data("TestModel", [error])

        response = await pydantic_validation_exception_handler(mock_request, exc)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body = json.loads(bytes(response.body))
        assert body == {
            "status_code": HTTPStatus.UNPROCESSABLE_ENTITY,
            "error_code": "VALIDATION_ERROR",
            "message": "Data validation failed",
            "details": [{"loc": ["field"], "msg": "Invalid value", "type": "value_error"}],
        }
        assert "bad_value" not in bytes(response.body).decode()


class TestValueErrorExceptionHandler:
    """Tests for ValueError handler."""

    @pytest.mark.asyncio
    async def test_returns_400_with_message(self) -> None:
        """Should return 400 with error message."""
        mock_request = MagicMock()
        exc = ValueError("Invalid UUID format")

        response = await value_error_exception_handler(mock_request, exc)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        body = bytes(response.body).decode()
        assert "INVALID_VALUE" in body
        assert "Invalid UUID format" in body

    @pytest.mark.asyncio
    async def test_returns_400_with_default_message_for_empty_error(self) -> None:
        """Should return default message for empty ValueError."""
        mock_request = MagicMock()
        exc = ValueError("")

        response = await value_error_exception_handler(mock_request, exc)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        body = bytes(response.body).decode()
        assert "Invalid value provided" in body


class TestTypeErrorExceptionHandler:
    """Tests for TypeError handler."""

    @pytest.mark.asyncio
    async def test_returns_400_with_message(self) -> None:
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        exc = TypeError("Invalid limit")

        response = await type_error_exception_handler(request, exc)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        body = json.loads(bytes(response.body))
        assert body == {
            "status_code": HTTPStatus.BAD_REQUEST,
            "error_code": "INVALID_TYPE",
            "message": "Invalid limit",
        }

    @pytest.mark.asyncio
    async def test_returns_400_with_default_message_for_empty_error(self) -> None:
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        exc = TypeError("")

        response = await type_error_exception_handler(request, exc)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        body = json.loads(bytes(response.body))
        assert body == {
            "status_code": HTTPStatus.BAD_REQUEST,
            "error_code": "INVALID_TYPE",
            "message": "Invalid type provided",
        }


@pytest.mark.parametrize(
    ("handler", "diagnostic"),
    [
        pytest.param(
            validation_exception_handler,
            "Request validation handler received an unexpected exception",
            id="request-validation",
        ),
        pytest.param(
            pydantic_validation_exception_handler,
            "Pydantic validation handler received an unexpected exception",
            id="pydantic-validation",
        ),
        pytest.param(
            value_error_exception_handler,
            "ValueError handler received an unexpected exception",
            id="value-error",
        ),
        pytest.param(
            type_error_exception_handler,
            "TypeError handler received an unexpected exception",
            id="type-error",
        ),
        pytest.param(
            _rate_limit_exception_handler,
            "Rate limit handler received an unexpected exception",
            id="rate-limit",
        ),
    ],
)
@pytest.mark.asyncio
async def test_typed_exception_handlers_reject_unrelated_errors(
    handler: Callable[[Request, Exception], Awaitable[Response]],
    diagnostic: str,
) -> None:
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})

    with pytest.raises(TypeError, match=f"^{diagnostic}$"):
        await handler(request, RuntimeError("unrelated failure"))


class TestGenericExceptionHandler:
    """Tests for generic Exception handler."""

    @pytest.mark.asyncio
    async def test_returns_500_with_sanitized_message(self) -> None:
        """Should return 500 with sanitized error message."""
        mock_request = MagicMock()
        exc = Exception("Internal database connection failed with password=secret123")

        response = await generic_exception_handler(mock_request, exc)

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        body = bytes(response.body).decode()
        assert "INTERNAL_ERROR" in body
        assert "An internal server error occurred" in body
        # Should NOT expose internal details
        assert "secret123" not in body
        assert "database" not in body


class TestLifespanEvents:
    """Tests for application lifespan startup/shutdown."""

    @pytest.mark.asyncio
    async def test_lifespan_startup_validates_config(
        self,
        test_settings_factory: Callable[..., Settings],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should validate configuration on startup."""
        mock_app = MagicMock()
        mock_app.state = MagicMock()
        database_url = "postgresql+psycopg://startup_user_164:startup_password_164@host:5432/db"
        mock_app.state.settings = test_settings_factory(database_url=database_url)
        # COPIER:PUBLIC-BEGIN
        mock_app.state.public_single_tenant_enabled = False
        # COPIER:PUBLIC-END

        mock_engine = AsyncMock()
        mock_engine.begin = MagicMock()

        # Create a proper async context manager for begin()
        mock_connection = AsyncMock()
        mock_connection.execute = AsyncMock()

        mock_context = AsyncMock()
        mock_context.__aenter__ = AsyncMock(return_value=mock_connection)
        mock_context.__aexit__ = AsyncMock(return_value=None)
        mock_engine.begin.return_value = mock_context
        mock_engine.dispose = AsyncMock()

        with (
            patch.object(
                Settings,
                "validate_config",
                autospec=True,
                return_value=["Warning 1", "Warning 2"],
            ) as validate_config,
            patch("fastapi_template.app_runtime.create_db_engine", return_value=mock_engine),
            patch("fastapi_template.app_runtime.create_session_maker"),
            patch("fastapi_template.main._initialize_optional_services", new=AsyncMock()),
        ):
            caplog.set_level("INFO", logger="fastapi_template.app_runtime")
            async with lifespan(mock_app):
                pass

            validate_config.assert_called_once_with(mock_app.state.settings)
            mock_engine.dispose.assert_called_once()
            assert any(
                record.getMessage() == "Database connection successful: host:5432/db" for record in caplog.records
            )

    @pytest.mark.asyncio
    async def test_lifespan_startup_raises_on_config_error(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Should raise ConfigurationError on invalid config."""
        mock_app = MagicMock()
        mock_app.state.settings = test_settings_factory()

        with (
            patch.object(Settings, "validate_config", side_effect=ConfigurationError("Invalid")),
            pytest.raises(ConfigurationError),
        ):
            async with lifespan(mock_app):
                pass

    @pytest.mark.asyncio
    async def test_lifespan_startup_raises_on_db_connection_failure(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Should raise RuntimeError on database connection failure."""
        mock_app = MagicMock()
        mock_app.state = MagicMock()
        database_url = "postgresql+psycopg://startup_user_164:startup_password_164@host:5432/db"
        mock_app.state.settings = test_settings_factory(database_url=database_url)

        mock_engine = AsyncMock()
        connection_error = ConnectionError("Connection refused")
        mock_context = MagicMock()
        mock_context.__aenter__ = AsyncMock(side_effect=connection_error)
        mock_context.__aexit__ = AsyncMock(return_value=None)
        mock_engine.begin = MagicMock(return_value=mock_context)
        mock_engine.dispose = AsyncMock()

        with (
            patch("fastapi_template.app_runtime.create_db_engine", return_value=mock_engine),
            patch("fastapi_template.app_runtime.create_session_maker"),
            patch.object(Settings, "validate_config", return_value=[]),
        ):
            with pytest.raises(RuntimeError, match="Failed to connect to database") as exc_info:
                async with lifespan(mock_app):
                    pass

            error_message = str(exc_info.value)
            assert "Check DATABASE_URL=host:5432/db" in error_message
            assert "Connection refused" in error_message
            assert "startup_password_164" not in error_message
            assert "startup_user_164" not in error_message
            assert database_url not in error_message
            assert exc_info.value.__cause__ is connection_error
            mock_engine.dispose.assert_awaited_once()
