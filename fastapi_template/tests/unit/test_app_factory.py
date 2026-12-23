"""Factory tests for independent FastAPI application configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from slowapi.errors import RateLimitExceeded

from fastapi_template.core.config import Settings, settings
from fastapi_template.main import (
    _rate_limit_exception_handler,
    create_app,
    generic_exception_handler,
    pydantic_validation_exception_handler,
    type_error_exception_handler,
    validation_exception_handler,
    value_error_exception_handler,
)
from fastapi_template.main import (
    app as uvicorn_app,
)


def test_factory_keeps_the_export_and_instances_independent(
    test_settings_factory: Callable[..., Settings],
) -> None:
    default_app = create_app()
    none_app = create_app(None)
    first_settings = test_settings_factory(app_name="First", enable_metrics=False)
    second_settings = test_settings_factory(app_name="Second", enable_metrics=True)
    first = create_app(first_settings)
    second = create_app(second_settings)

    assert uvicorn_app.state.settings is settings
    assert default_app.state.settings is settings
    assert none_app.state.settings is settings
    assert first is not second
    assert first.title == "First"
    assert second.title == "Second"
    assert first.state.settings is first_settings
    assert second.state.settings is second_settings
    assert first.state.limiter is not second.state.limiter
    assert not any(getattr(route, "path", None) == "/metrics" for route in first.routes)
    assert any(getattr(route, "path", None) == "/metrics" for route in second.routes)

    first_paths = first.openapi()["paths"]
    assert any(path.startswith("/_admin/internal") for path in first_paths)
    assert "/_admin/webhooks/kratos/registration" in first_paths
    organization_parameters = first_paths["/organizations"]["get"]["parameters"]
    assert {parameter["name"] for parameter in organization_parameters} >= {"page", "size"}
    expected_handlers = {
        RateLimitExceeded: _rate_limit_exception_handler,
        Exception: generic_exception_handler,
        RequestValidationError: validation_exception_handler,
        ValidationError: pydantic_validation_exception_handler,
        ValueError: value_error_exception_handler,
        TypeError: type_error_exception_handler,
    }
    for exception_type, handler in expected_handlers.items():
        assert first.exception_handlers[exception_type] is handler
        assert second.exception_handlers[exception_type] is handler

    async def factory_only() -> dict[str, str]:
        return {"source": "first"}

    def dependency_key() -> str:
        return "base"

    def dependency_override() -> str:
        return "override"

    first.add_api_route("/factory-only", factory_only)
    first.dependency_overrides[dependency_key] = dependency_override
    assert any(getattr(route, "path", None) == "/factory-only" for route in first.routes)
    assert not any(getattr(route, "path", None) == "/factory-only" for route in second.routes)
    assert dependency_key in first.dependency_overrides
    assert dependency_key not in second.dependency_overrides
    assert dependency_key not in uvicorn_app.dependency_overrides


@pytest.mark.asyncio
async def test_request_context_uses_injected_header_and_resolves_user_after_dispatch(
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    configuration = test_settings_factory(
        request_id_header="X-Trace-Key",
        include_request_context_in_logs=True,
    )
    application = create_app(configuration)

    @application.get("/probe/{identity}")
    async def probe(identity: str, request: Request) -> dict[str, str]:
        if identity == "with-org":
            request.state.user = SimpleNamespace(id=42, organization_id=9)
        elif identity == "without-org":
            request.state.user = SimpleNamespace(id=43, organization_id=None)
        return {"identity": identity}

    caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")

    async def request(
        identity: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[str | None, list[logging.LogRecord]]:
        caplog.clear()
        transport = ASGITransport(app=application)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/probe/{identity}", headers=headers)
        records = [
            record
            for record in caplog.records
            if record.name == "fastapi_template.core.logging"
            and record.getMessage() in {"request_started", "request_completed"}
        ]
        return response.headers.get("X-Trace-Key"), records

    returned_id, records = await request("with-org", {"X-Trace-Key": "caller-id"})
    assert returned_id == "caller-id"
    assert [record.getMessage() for record in records] == ["request_started", "request_completed"]
    started, completed = records
    assert started.__dict__["request_id"] == "caller-id"
    assert started.__dict__["method"] == "GET"
    assert started.__dict__["path"] == "/probe/with-org"
    assert "user_id" not in started.__dict__
    assert completed.__dict__["request_id"] == "caller-id"
    assert completed.__dict__["user_id"] == "42"
    assert completed.__dict__["org_id"] == "9"
    assert completed.__dict__["status_code"] == 200

    returned_id, records = await request("without-org")
    assert returned_id is not None
    assert [record.getMessage() for record in records] == ["request_started", "request_completed"]
    started, completed = records
    assert started.__dict__["request_id"] == returned_id
    assert completed.__dict__["request_id"] == returned_id
    assert completed.__dict__["user_id"] == "43"
    assert completed.__dict__["org_id"] is None

    returned_id, records = await request("anonymous")
    assert returned_id is not None
    assert [record.getMessage() for record in records] == ["request_started", "request_completed"]
    completed = records[1]
    assert completed.__dict__["request_id"] == returned_id
    assert completed.__dict__["status_code"] == 200
    assert "user_id" not in completed.__dict__
    assert "org_id" not in completed.__dict__


@pytest.mark.asyncio
async def test_disabled_request_logging_still_returns_custom_request_id(
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    application = create_app(
        test_settings_factory(
            request_id_header="X-Trace-Key",
            include_request_context_in_logs=False,
        )
    )

    @application.get("/probe/{identity}")
    async def probe(identity: str, request: Request) -> dict[str, str]:
        if identity == "user":
            request.state.user = SimpleNamespace(id=44, organization_id=9)
        return {"identity": identity}

    caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        user_response = await client.get("/probe/user", headers={"X-Trace-Key": "disabled-id"})
        anonymous_response = await client.get("/probe/anonymous")

    assert user_response.headers["X-Trace-Key"] == "disabled-id"
    assert anonymous_response.headers.get("X-Trace-Key")
    assert not [record for record in caplog.records if record.name == "fastapi_template.core.logging"]


@pytest.mark.asyncio
async def test_factory_cors_preflight_uses_selected_origins(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(test_settings_factory(cors_allowed_origins_raw="https://ui.example"))
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.options(
            "/health",
            headers={
                "Origin": "https://ui.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://ui.example"
