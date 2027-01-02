"""Tests for the shared, layer-specific middleware route policy."""

from __future__ import annotations

from http import HTTPStatus

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from starlette.middleware.base import BaseHTTPMiddleware

from fastapi_template.core import auth as auth_module
from fastapi_template.core import config as config_module
from fastapi_template.core import tenants as tenants_module
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.config import Settings
from fastapi_template.core.exemptions import is_exempt_path
from fastapi_template.core.tenants import TenantIsolationMiddleware

EXEMPTION_CASES = (
    pytest.param("/health", True, True, id="health"),
    pytest.param("/health/", True, True, id="health-trailing-slash"),
    pytest.param("/healthz", True, True, id="healthz"),
    pytest.param("/healthz/", True, True, id="healthz-trailing-slash"),
    pytest.param("/ping", True, True, id="ping"),
    pytest.param("/ping/", True, True, id="ping-trailing-slash"),
    pytest.param("/docs", True, True, id="docs"),
    pytest.param("/docs/", True, True, id="docs-trailing-slash"),
    pytest.param("/docs/oauth2-redirect", True, True, id="docs-oauth-redirect"),
    pytest.param("/docs/oauth2-redirect/", True, True, id="docs-oauth-redirect-trailing-slash"),
    pytest.param("/openapi.json", True, True, id="openapi"),
    pytest.param("/openapi.json/", True, True, id="openapi-trailing-slash"),
    pytest.param("/metrics", True, True, id="metrics"),
    pytest.param("/metrics/", True, True, id="metrics-trailing-slash"),
    pytest.param("/metrics/export", True, True, id="metrics-subtree"),
    pytest.param("/metrics/ready/live", True, True, id="metrics-nested-subtree"),
    pytest.param("/redoc", False, True, id="redoc-tenant-only"),
    pytest.param("/redoc/", False, True, id="redoc-tenant-only-trailing-slash"),
    pytest.param("/healthcare", False, False, id="health-prefix-collision"),
    pytest.param("/health/jobs", False, False, id="health-subpath"),
    pytest.param("/pingback", False, False, id="ping-prefix-collision"),
    pytest.param("/docs-private", False, False, id="docs-prefix-collision"),
    pytest.param("/docs/other", False, False, id="docs-subpath"),
    pytest.param("/openapiXjson", False, False, id="openapi-prefix-collision"),
    pytest.param("/metrics-old", False, False, id="metrics-prefix-collision"),
    pytest.param("/redocx", False, False, id="redoc-prefix-collision"),
    pytest.param("/redoc/other", False, False, id="redoc-subpath"),
    pytest.param("/users", False, False, id="users"),
    pytest.param("/_admin", False, False, id="admin"),
    pytest.param("/_admin/internal/check-service", False, False, id="machine-policy-is-protected"),
    pytest.param("/_admin/webhooks/kratos/registration", False, False, id="machine-webhook-is-protected"),
    pytest.param("/_admin/platform/v1/me", False, False, id="operator-is-protected"),
    pytest.param("/_admin/internal/check-service/", False, False, id="policy-trailing-slash-protected"),
    pytest.param("/_admin/webhooks/kratos/registration/", False, False, id="webhook-trailing-slash-protected"),
    pytest.param("/Health", False, False, id="case-sensitive"),
    pytest.param("/_admin/internal/check-service/other", False, False, id="policy-subpath-protected"),
    pytest.param("/_admin/internal/check-services", False, False, id="policy-prefix-protected"),
    pytest.param("/_admin/internal", False, False, id="admin-internal-protected"),
    pytest.param("/_admin/webhooks/kratos", False, False, id="webhook-parent-protected"),
    pytest.param("/_admin/webhooks/kratos/registration/child", False, False, id="webhook-subpath-protected"),
    pytest.param("/_admin/webhooks/kratos/registrations", False, False, id="webhook-prefix-protected"),
    pytest.param("/_ADMIN/webhooks/kratos/registration", False, False, id="admin-case-protected"),
)


@pytest.fixture(autouse=True)
def middleware_settings(
    monkeypatch: pytest.MonkeyPatch,
    test_settings_with_auth: Settings,
) -> None:
    """Enable auth and tenant enforcement in each module under test."""
    for module in (config_module, auth_module, tenants_module):
        monkeypatch.setattr(module, "settings", test_settings_with_auth)


def _middleware_app(
    middleware: type[BaseHTTPMiddleware],
    state_field: str,
) -> tuple[FastAPI, list[str]]:
    handled: list[str] = []
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.add_middleware(middleware)

    @app.get("/{path:path}")
    async def record_request(request: Request, path: str) -> dict[str, object]:
        handled.append(path)
        return {"middleware_state": getattr(request.state, state_field, "missing")}

    return app, handled


@pytest.mark.parametrize(("path", "auth_exempt", "tenant_exempt"), EXEMPTION_CASES)
def test_shared_route_policy_is_explicit_per_layer(
    path: str,
    auth_exempt: bool,
    tenant_exempt: bool,
) -> None:
    assert is_exempt_path(path, layer="auth") is auth_exempt
    assert is_exempt_path(path, layer="tenant") is tenant_exempt


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "auth_exempt", "tenant_exempt"), EXEMPTION_CASES)
@pytest.mark.parametrize(
    "middleware_case",
    [
        pytest.param((AuthMiddleware, "auth", "user"), id="auth"),
        pytest.param((TenantIsolationMiddleware, "tenant", "tenant"), id="tenant"),
    ],
)
async def test_each_middleware_uses_its_layer_policy(
    path: str,
    auth_exempt: bool,
    tenant_exempt: bool,
    middleware_case: tuple[type[BaseHTTPMiddleware], str, str],
) -> None:
    middleware, layer, state_field = middleware_case
    app, handled = _middleware_app(middleware, state_field)
    exempt = auth_exempt if layer == "auth" else tenant_exempt

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path)

    if exempt:
        assert response.status_code == HTTPStatus.OK
        assert len(handled) == 1
        assert response.json()["middleware_state"] is None
    else:
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert handled == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("middleware", "state_field", "path"),
    [
        pytest.param(AuthMiddleware, "user", "/health?probe=ready", id="auth-health-query"),
        pytest.param(TenantIsolationMiddleware, "tenant", "/health?probe=ready", id="tenant-health-query"),
        pytest.param(AuthMiddleware, "user", "/metrics/ready?probe=1", id="auth-metrics-query"),
        pytest.param(TenantIsolationMiddleware, "tenant", "/redoc/?probe=1", id="tenant-redoc-query"),
    ],
)
async def test_query_string_does_not_change_route_exemption(
    middleware: type[BaseHTTPMiddleware],
    state_field: str,
    path: str,
) -> None:
    app, handled = _middleware_app(middleware, state_field)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path)

    assert response.status_code == HTTPStatus.OK
    assert len(handled) == 1
    assert response.json()["middleware_state"] is None
