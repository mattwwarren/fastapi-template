"""Integration checks for the public, operator, and machine listener boundaries."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from http import HTTPStatus
from typing import Protocol, cast
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

# COPIER:PROFILE-ORY-BEGIN
from pydantic import SecretStr

# COPIER:PROFILE-ORY-END
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.api import admin as admin_api

# COPIER:PROFILE-ORY-END
from fastapi_template.core.config import Settings
from fastapi_template.core.logging import LoggingMiddleware

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.machine_api import create_machine_app

# COPIER:PROFILE-ORY-END
# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.main import create_app

# COPIER:PROFILE-INTEGRATION-END
from fastapi_template.operator_api import (
    OPERATOR_ACCESS_DESCRIPTION,
    OPERATOR_ACCESS_RESPONSE_DESCRIPTION,
    create_operator_app,
)

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services.gateway_policy import GatewayDecisionReason, GatewayPolicyDecision

# COPIER:PROFILE-ORY-END
from fastapi_template.tests.conftest import snapshot_tenant_state

POLICY_TOKEN = "Policy-token_0123456789.ABCDEFGH"
REGISTRATION_TOKEN = "Reg1stration.token-0123456789.ABC"
PRIVATE_NAMES = {
    "checkOperatorAccess",
    "GatewayServiceCheck",
    "KratosRegistrationPayload",
    "KratosIdentity",
    "KratosIdentityTraits",
    "admin-internal",
    "admin-webhooks",
    "operator-access",
}


class _RouteContext(Protocol):
    original_route: APIRoute
    path: str


def _method_paths(application: FastAPI) -> set[tuple[str, str]]:
    method_paths: set[tuple[str, str]] = set()
    for route in application.routes:
        if isinstance(route, APIRoute):
            method_paths.update((method, route.path) for method in route.methods or set())
            continue
        effective_route_contexts = getattr(route, "effective_route_contexts", None)
        if callable(effective_route_contexts):
            contexts = cast(Callable[[], Iterable[_RouteContext]], effective_route_contexts)()
            for context in contexts:
                method_paths.update((method, context.path) for method in context.original_route.methods or set())
    return method_paths


def _assert_request_events(
    records: list[logging.LogRecord],
    request_id: str,
    method: str,
    path: str,
    status_code: int,
) -> None:
    events = [
        record
        for record in records
        if record.name == "fastapi_template.core.logging"
        and record.getMessage() in {"request_started", "request_completed"}
    ]
    assert [record.getMessage() for record in events] == ["request_started", "request_completed"]
    started, completed = events
    assert started.__dict__["request_id"] == request_id
    assert started.__dict__["method"] == method
    assert started.__dict__["path"] == path
    assert completed.__dict__["request_id"] == request_id
    assert completed.__dict__["method"] == method
    assert completed.__dict__["path"] == path
    assert completed.__dict__["status_code"] == status_code
    assert "user_id" not in completed.__dict__
    assert "org_id" not in completed.__dict__


def test_operator_contract_is_one_deny_only_operation(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_operator_app(test_settings_factory())
    schema = application.openapi()
    operation = schema["paths"]["/_admin/platform/v1/me"]["get"]

    assert schema["paths"].keys() == {"/_admin/platform/v1/me"}
    assert operation["operationId"] == "checkOperatorAccess"
    assert operation["tags"] == ["operator-access"]
    assert operation["description"] == OPERATOR_ACCESS_DESCRIPTION
    assert operation["responses"].keys() == {"403"}
    assert operation["responses"]["403"]["description"] == OPERATOR_ACCESS_RESPONSE_DESCRIPTION
    assert schema.get("components", {}).get("securitySchemes", {}) == {}
    assert _method_paths(application) == {
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("GET", "/_admin/platform/v1/me"),
    }
    assert application.docs_url is None
    assert application.redoc_url is None
    assert application.openapi_url is None
    assert application.router.redirect_slashes is False
    assert len(application.user_middleware) == 1
    assert str(application.user_middleware[0].cls) == str(LoggingMiddleware)
    assert not any(getattr(route, "path", "").startswith("/metrics") for route in application.routes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="anonymous"),
        pytest.param({"Authorization": "Bearer opaque-token"}, id="bearer"),
        pytest.param({"Cookie": "session=opaque-cookie"}, id="cookie"),
        pytest.param({"X-User-ID": str(uuid4()), "X-Email": "spoofed@example.com"}, id="spoofed-identity"),
        pytest.param({"X-Selected-Org": str(uuid4())}, id="spoofed-tenant"),
        pytest.param({"X-Gateway-Policy": POLICY_TOKEN}, id="machine-policy-secret"),
        pytest.param({"X-Kratos-Registration": REGISTRATION_TOKEN}, id="machine-registration-secret"),
    ],
)
async def test_operator_listener_refuses_every_credential_and_identity_source(
    test_settings_factory: Callable[..., Settings],
    headers: dict[str, str],
) -> None:
    application = create_operator_app(test_settings_factory())
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        response = await client.get("/_admin/platform/v1/me", headers=headers)

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json() == {"detail": "Operator access denied"}
    assert ("GET", "/_admin/platform/v1/me/") not in _method_paths(application)


@pytest.mark.asyncio
async def test_public_admin_namespace_is_absent_and_refused_before_cors(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(
        test_settings_factory(
            database_url=database_url,
            cors_allowed_origins_raw="https://console.example",
        )
    )
    before = await snapshot_tenant_state(session_maker)
    paths = (
        "/_admin",
        "/_admin/platform/v1",
        "/_admin/platform/v1/me",
        "/_admin/internal/check-service",
        "/_admin/webhooks/kratos/registration",
        "/_admin/internal/check-service/child",
        "/_admin/platform/v1/me/",
        "/%5Fadmin/platform/v1/me",
        "/_admin/webhooks/kratos/registration?source=probe",
    )
    methods = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
    registration_payload = {
        "identity": {
            "id": str(uuid4()),
            "traits": {"email": f"private-route-{uuid4()}@example.com", "name": {"first": "Probe"}},
        }
    }
    policy_payload = {"subject": str(uuid4()), "service_id": "api"}
    callback_headers = {
        "X-Gateway-Policy": POLICY_TOKEN,
        "X-Kratos-Registration": REGISTRATION_TOKEN,
    }
    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        for path in paths:
            for method in methods:
                headers = dict(callback_headers)
                if method == "OPTIONS":
                    headers.update(
                        {
                            "Origin": "https://console.example",
                            "Access-Control-Request-Method": "POST",
                        }
                    )
                response = await client.request(
                    method,
                    path,
                    headers=headers,
                    json=registration_payload if "webhooks/kratos" in path else policy_payload,
                )
                assert response.status_code == HTTPStatus.NOT_FOUND, (method, path, response.text)
                assert "access-control-allow-origin" not in response.headers

        public_preflight = await client.options(
            "/ping",
            headers={
                "Origin": "https://console.example",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert public_preflight.status_code == HTTPStatus.OK
    assert public_preflight.headers["access-control-allow-origin"] == "https://console.example"
    assert not any(path.startswith("/_admin") for _method, path in _method_paths(application))
    schema = application.openapi()
    assert not any(path.startswith("/_admin") for path in schema["paths"])
    assert not any(name in str(schema) for name in PRIVATE_NAMES)
    assert await snapshot_tenant_state(session_maker) == before


@pytest.mark.asyncio
async def test_public_factory_does_not_register_callback_paths(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(test_settings_factory())
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        await _assert_public_callbacks_404(client)


async def _assert_public_callbacks_404(client: AsyncClient) -> None:
    policy_payload = {"subject": str(uuid4()), "service_id": "api"}
    registration_payload = {"identity": {"id": str(uuid4()), "traits": {"email": "public@example.com"}}}
    for path, payload in (
        ("/_admin/internal/check-service", policy_payload),
        ("/_admin/webhooks/kratos/registration", registration_payload),
    ):
        response = await client.post(
            path,
            headers={
                "X-Gateway-Policy": POLICY_TOKEN,
                "X-Kratos-Registration": REGISTRATION_TOKEN,
            },
            json=payload,
        )
        assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_operator_lifespan_uses_worker_database_and_logs_no_spoofed_identity(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    configuration = test_settings_factory(
        database_url=database_url,
        include_request_context_in_logs=True,
    )
    application = create_operator_app(configuration)
    before = await snapshot_tenant_state(session_maker)
    caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")
    request_id = "operator-private-probe"

    async with (
        application.router.lifespan_context(application),
        AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client,
    ):
        response = await client.get(
            "/_admin/platform/v1/me",
            headers={
                "X-Request-ID": request_id,
                "X-User-ID": str(uuid4()),
                "X-Email": "spoofed@example.com",
                "X-Selected-Org": str(uuid4()),
            },
        )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json() == {"detail": "Operator access denied"}
    assert response.headers["X-Request-ID"] == request_id
    _assert_request_events(caplog.records, request_id, "GET", "/_admin/platform/v1/me", HTTPStatus.FORBIDDEN)
    assert await snapshot_tenant_state(session_maker) == before


# COPIER:PROFILE-ORY-BEGIN
@pytest.mark.asyncio
async def test_machine_lifespan_denial_rolls_back_without_identity_context(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Session events use get_logging_context and omit spoofed private caller data."""
    configuration = test_settings_factory(
        database_url=database_url,
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        kratos_registration_token=SecretStr(REGISTRATION_TOKEN),
        include_request_context_in_logs=True,
    )
    application = create_machine_app(configuration)
    before = await snapshot_tenant_state(session_maker)
    caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")
    caplog.set_level(logging.DEBUG, logger="fastapi_template.db.session")
    request_id = "machine-private-denial"
    policy_payload = {"subject": str(uuid4()), "service_id": "api"}

    async with (
        application.router.lifespan_context(application),
        AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client,
    ):
        response = await client.post(
            "/_admin/internal/check-service",
            json=policy_payload,
            headers={
                "X-Request-ID": request_id,
                "Cookie": "operator-session=opaque-cookie",
                "X-User-ID": str(uuid4()),
                "X-Email": "spoofed@example.com",
                "X-Selected-Org": str(uuid4()),
            },
        )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json() == {"detail": "Policy caller rejected"}
    assert response.headers["X-Request-ID"] == request_id
    _assert_request_events(caplog.records, request_id, "POST", "/_admin/internal/check-service", HTTPStatus.FORBIDDEN)
    session_events = [
        record
        for record in caplog.records
        if record.name == "fastapi_template.db.session"
        and record.getMessage() in {"session_created", "session_completed", "session_rollback"}
    ]
    assert [record.getMessage() for record in session_events] == ["session_created", "session_rollback"]
    for record in session_events:
        assert record.__dict__["request_id"] == request_id
        assert record.__dict__.get("user_id") is None
        assert record.__dict__.get("org_id") is None
    assert "spoofed@example.com" not in caplog.text
    assert POLICY_TOKEN not in caplog.text
    assert REGISTRATION_TOKEN not in caplog.text
    assert policy_payload["subject"] not in caplog.text
    assert await snapshot_tenant_state(session_maker) == before


@pytest.mark.asyncio
async def test_machine_lifespan_success_and_authority_failure_omit_spoofed_identity(
    database_url: str,
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration = test_settings_factory(
        database_url=database_url,
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        kratos_registration_token=SecretStr(REGISTRATION_TOKEN),
        include_request_context_in_logs=True,
    )
    application = create_machine_app(configuration)
    decisions = iter(
        (
            GatewayPolicyDecision(True, GatewayDecisionReason.ALLOWED, 1, 1, 0),
            GatewayPolicyDecision(False, GatewayDecisionReason.AUTHORITY_UNAVAILABLE, 0, 0, 0),
        )
    )

    async def decide(*_args: object) -> GatewayPolicyDecision:
        return next(decisions)

    monkeypatch.setattr(admin_api, "check_service_access", decide)
    caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")
    caplog.set_level(logging.DEBUG, logger="fastapi_template.db.session")
    async with (
        application.router.lifespan_context(application),
        AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client,
    ):
        for request_id, expected_status in (
            ("machine-policy-allowed", HTTPStatus.OK),
            ("machine-policy-authority-failed", HTTPStatus.SERVICE_UNAVAILABLE),
        ):
            caplog.clear()
            response = await client.post(
                "/_admin/internal/check-service",
                json={"subject": str(uuid4()), "service_id": "api"},
                headers={
                    "X-Gateway-Policy": POLICY_TOKEN,
                    "X-Request-ID": request_id,
                    "X-User-ID": str(uuid4()),
                    "X-Email": "spoofed@example.com",
                    "X-Selected-Org": str(uuid4()),
                },
            )
            assert response.status_code == expected_status
            assert response.headers["X-Request-ID"] == request_id
            _assert_request_events(
                caplog.records,
                request_id,
                "POST",
                "/_admin/internal/check-service",
                expected_status,
            )
            session_events = [
                record
                for record in caplog.records
                if record.name == "fastapi_template.db.session"
                and record.getMessage() in {"session_created", "session_completed", "session_rollback"}
            ]
            assert session_events
            for record in session_events:
                assert record.__dict__.get("user_id") is None
                assert record.__dict__.get("org_id") is None
            assert "spoofed@example.com" not in caplog.text


@pytest.mark.asyncio
async def test_machine_and_operator_apps_do_not_publish_or_serve_each_others_routes(
    test_settings_factory: Callable[..., Settings],
) -> None:
    operator = create_operator_app(settings=test_settings_factory())
    machine = create_machine_app(
        settings=test_settings_factory(
            kratos_admin_url="http://kratos.test",
            gateway_policy_token=POLICY_TOKEN,
            kratos_registration_token=SecretStr(REGISTRATION_TOKEN),
        )
    )
    operator_paths = _method_paths(operator)
    machine_paths = _method_paths(machine)
    assert operator_paths == {
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("GET", "/_admin/platform/v1/me"),
    }
    assert machine_paths == {
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("POST", "/_admin/internal/check-service"),
        ("POST", "/_admin/webhooks/kratos/registration"),
    }
    assert machine.openapi()["paths"] == {}
    async with (
        AsyncClient(transport=ASGITransport(app=operator), base_url="http://operator") as operator_client,
        AsyncClient(transport=ASGITransport(app=machine), base_url="http://machine") as machine_client,
    ):
        for callback_path in (
            "/_admin/internal/check-service",
            "/_admin/webhooks/kratos/registration",
        ):
            for header_name, token in (
                ("X-Gateway-Policy", POLICY_TOKEN),
                ("X-Kratos-Registration", REGISTRATION_TOKEN),
            ):
                response = await operator_client.post(
                    callback_path,
                    headers={header_name: token},
                    json={"subject": str(uuid4()), "service_id": "api"},
                )
                assert response.status_code == HTTPStatus.NOT_FOUND

        machine_response = await machine_client.get(
            "/_admin/platform/v1/me",
            headers={
                "X-Gateway-Policy": POLICY_TOKEN,
                "X-Kratos-Registration": REGISTRATION_TOKEN,
            },
        )
        assert machine_response.status_code == HTTPStatus.NOT_FOUND

    for application in (operator, machine):
        assert application.docs_url is None
        assert application.redoc_url is None
        assert application.openapi_url is None
        assert application.router.redirect_slashes is False
        assert len(application.user_middleware) == 1
        assert str(application.user_middleware[0].cls) == str(LoggingMiddleware)


@pytest.mark.asyncio
async def test_machine_http_policy_still_requires_its_caller_token_when_gateway_trust_is_configured(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> None:
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=None,
        kratos_registration_token=None,
        oathkeeper_jwks_url="http://oathkeeper.test/.well-known/jwks.json",
        oathkeeper_issuer="http://oathkeeper.test/",
        oathkeeper_audience="api",
    )
    application = create_machine_app(configuration)
    application.state.async_session_maker = session_maker

    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://machine") as client:
        response = await client.post(
            "/_admin/internal/check-service",
            json={"subject": str(uuid4()), "service_id": "api"},
        )

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json() == {"detail": "Policy authority unavailable"}


# COPIER:PROFILE-ORY-END
