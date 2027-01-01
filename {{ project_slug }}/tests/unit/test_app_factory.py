"""Factory tests for independent FastAPI application configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable
{% if profile == 'ory' %}from pathlib import Path
{% endif %}from types import SimpleNamespace
{% if profile in ['external', 'ory'] %}from typing import TYPE_CHECKING
{% endif %}from unittest.mock import (
{% if profile != 'minimal' %}    AsyncMock,
    MagicMock,
{% endif %}    patch,
)
{% if profile != 'minimal' %}from uuid import uuid4
{% endif %}
{% if profile in ['external', 'ory'] %}import jwt
{% endif %}import pytest
from fastapi import (
{% if profile != 'minimal' %}    FastAPI,
{% endif %}    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi_pagination import Page
from httpx import ASGITransport, AsyncClient
from pydantic import (
{% if profile in ['external', 'ory'] %}    SecretStr,
{% endif %}    ValidationError,
)
from slowapi.errors import RateLimitExceeded
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

{% if profile in ['external', 'ory'] %}from {{ project_slug }}.core.auth import AuthMiddleware
{% endif %}from {{ project_slug }}.core.config import (
{% if profile == 'ory' %}    ConfigurationError,
{% endif %}    Settings,
    settings,
)
from {{ project_slug }}.core.logging import LoggingMiddleware
{% if profile != 'minimal' %}from {{ project_slug }}.core.tenants import TenantIsolationMiddleware
{% endif %}from {{ project_slug }}.main import (
    _rate_limit_exception_handler,
    create_app,
    generic_exception_handler,
    pydantic_validation_exception_handler,
    type_error_exception_handler,
    validation_exception_handler,
    value_error_exception_handler,
)
from {{ project_slug }}.main import (
    app as uvicorn_app,
)
{% if profile == 'ory' %}from {{ project_slug }}.realtime.revocation import SocketRevocationWatcher
{% endif %}{% if profile != 'minimal' %}from {{ project_slug }}.services.identity_service import IdentityResolver
{% endif %}{% if profile in ['external', 'ory'] %}from {{ project_slug }}.tests import conftest as shared_fixtures

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from {{ project_slug }}.tests.conftest import GatewayTokenSigner, MockHTTPClientFactory
{% endif %}{% if profile in ['external', 'ory'] %}
GLOBAL_ISSUER = "https://global.test/"
INJECTED_ISSUER = "https://injected.test/"
{% endif %}

class FirstPage[T](Page[T]):
    """Page class selected by the first configuration."""


class SecondPage[T](Page[T]):
    """Page class selected by the second configuration."""


def test_factory_keeps_the_export_and_instances_independent(
    test_settings_factory: Callable[..., Settings],
) -> None:
    singleton_before = settings.model_dump()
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
    assert "/health" in first_paths
{% if profile == 'ory' %}    assert first.url_path_for("check_service") == "/_admin/internal/check-service"
    assert "/_admin/webhooks/kratos/registration" in first_paths
{% endif %}{% if profile != 'minimal' %}    organization_parameters = first_paths["/organizations"]["get"]["parameters"]
    assert {parameter["name"] for parameter in organization_parameters} >= {"page", "size"}
{% endif %}    expected_handlers = {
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
    assert settings.model_dump() == singleton_before


def test_factory_configures_the_injected_pagination_page_class(
    test_settings_factory: Callable[..., Settings],
) -> None:
    with patch("{{ project_slug }}.core.pagination.set_page") as set_page:
        create_app(test_settings_factory(pagination_page_class=f"{__name__}.FirstPage"))
        create_app(test_settings_factory(pagination_page_class=f"{__name__}.SecondPage"))

    assert [call.args for call in set_page.call_args_list] == [(FirstPage,), (SecondPage,)]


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

    caplog.set_level(logging.INFO, logger="{{ project_slug }}.core.logging")

    async def request(
        identity: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[str | None, list[logging.LogRecord]]:
        caplog.clear()
        transport = ASGITransport(app=application, client=("203.0.113.7", 4321))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/probe/{identity}", headers=headers)
        records = [
            record
            for record in caplog.records
            if record.name == "{{ project_slug }}.core.logging"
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
    assert started.__dict__["client_host"] == "203.0.113.7"
    assert "user_id" not in started.__dict__
    assert "org_id" not in started.__dict__
    assert completed.__dict__["request_id"] == "caller-id"
    assert completed.__dict__["user_id"] == "42"
    assert completed.__dict__["org_id"] == "9"
    assert completed.__dict__["status_code"] == 200
    assert completed.__dict__["method"] == "GET"
    assert completed.__dict__["path"] == "/probe/with-org"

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
    assert completed.__dict__["method"] == "GET"
    assert completed.__dict__["path"] == "/probe/anonymous"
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

    caplog.set_level(logging.INFO, logger="{{ project_slug }}.core.logging")
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        user_response = await client.get("/probe/user", headers={"X-Trace-Key": "disabled-id"})
        anonymous_response = await client.get("/probe/anonymous")

    assert user_response.headers["X-Trace-Key"] == "disabled-id"
    assert anonymous_response.headers.get("X-Trace-Key")
    assert not [record for record in caplog.records if record.name == "{{ project_slug }}.core.logging"]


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


@pytest.mark.asyncio
async def test_security_cors_rejects_unlisted_origin(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(test_settings_factory(cors_allowed_origins_raw="https://ui.example"))
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.options(
            "/health",
            headers={
                "Origin": "https://unlisted.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
{% if profile in ['external', 'ory'] %}

@pytest.mark.asyncio
async def test_lifespan_passes_the_app_settings_to_socketio(
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Without them, Socket.IO falls back to global trust, Redis URL and CORS."""
    configuration = test_settings_factory(cors_allowed_origins_raw="https://injected.test")
    application = create_app(configuration)
    engine = MagicMock()
    engine.begin.return_value.__aenter__.return_value = AsyncMock()
    engine.dispose = AsyncMock()

    with (
        patch("{{ project_slug }}.main.create_db_engine", return_value=engine),
        patch("{{ project_slug }}.main.create_session_maker") as create_maker,
        patch(
            "{{ project_slug }}.main.realtime_server.init_sio",
            return_value=(MagicMock(), Starlette()),
        ) as init_sio,
    ):
        async with application.router.lifespan_context(application):
            pass

    init_sio.assert_called_once_with(create_maker.return_value, configuration)
{% endif %}{% if profile == 'ory' %}

@pytest.mark.asyncio
async def test_lifespan_drains_socket_watchers_before_disposing_the_engine(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(test_settings_factory())
    order: list[str] = []
    engine = MagicMock()
    engine.begin.return_value.__aenter__.return_value = AsyncMock()
    engine.dispose = AsyncMock(side_effect=lambda: order.append("dispose"))
    watcher = MagicMock(spec=SocketRevocationWatcher)
    watcher.close = AsyncMock(side_effect=lambda: order.append("close"))

    with (
        patch("{{ project_slug }}.main.create_db_engine", return_value=engine),
        patch("{{ project_slug }}.main.create_session_maker"),
        patch("{{ project_slug }}.main.realtime_server.init_sio", return_value=(MagicMock(), Starlette())),
        patch("{{ project_slug }}.main.realtime_server.get_revocation_watcher", return_value=watcher),
    ):
        async with application.router.lifespan_context(application):
            pass

    assert order == ["close", "dispose"]
{% endif %}{% if profile in ['external', 'ory'] %}

def _identity_claims(issuer: str, audience: str | None = None) -> dict[str, str]:
    claims = {"sub": str(uuid4()), "email": "probe@example.com", "iss": issuer}
    if audience is not None:
        claims["aud"] = audience
    return claims
{% endif %}{% if profile != 'minimal' %}

async def _probe_statuses(application: FastAPI, *tokens: str) -> list[int]:
    """Probe token settings with mocked mappings; integration tests cover DB resolution."""

    @application.get("/auth-probe")
    async def auth_probe() -> dict[str, str]:
        return {"status": "ok"}

    # No lifespan runs here; the lookups below are patched, so the session is never used.
    application.state.async_session_maker = MagicMock()

    transport = ASGITransport(app=application)
    with (
        patch.object(
            IdentityResolver,
            "resolve_kratos",
            new_callable=AsyncMock,
            return_value=uuid4(),
        ),
        patch.object(
            IdentityResolver,
            "resolve_provider",
            new_callable=AsyncMock,
            return_value=uuid4(),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return [
                (await client.get("/auth-probe", headers={"Authorization": f"Bearer {token}"})).status_code
                for token in tokens
            ]
{% endif %}{% if profile in ['external', 'ory'] %}

def _authenticated_app(configuration: Settings) -> FastAPI:
    application = create_app(configuration)
    application.add_middleware(AuthMiddleware, configuration=configuration)
    return application


def _trust_globally(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    """Point the module singleton at a trust configuration the app must not use."""
    values: dict[str, object] = {
        "auth_provider_type": "ory",
        "auth_provider_url": None,
        "auth_provider_issuer": GLOBAL_ISSUER,
        "auth_provider_audience": None,
        "keycloak_client_id": None,
        "keycloak_client_secret": None,
        "jwt_public_key": None,
        "oathkeeper_jwks_url": None,
        "oathkeeper_issuer": None,
        "oathkeeper_audience": None,
    }
    values.update(overrides)
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)


@pytest.mark.asyncio
async def test_auth_middleware_verifies_local_tokens_with_injected_key_and_issuer(
    rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_key, global_public_key = rsa_key_pair_factory()
    injected_key, injected_public_key = rsa_key_pair_factory()
    _trust_globally(
        monkeypatch,
        auth_provider_audience="global-audience",
        jwt_public_key=global_public_key,
    )
    application = _authenticated_app(
        test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer=INJECTED_ISSUER,
            auth_provider_audience="injected-audience",
            jwt_public_key=injected_public_key,
        )
    )

    statuses = await _probe_statuses(
        application,
        jwt.encode(_identity_claims(GLOBAL_ISSUER, "global-audience"), global_key, algorithm="RS256"),
        jwt.encode(_identity_claims(GLOBAL_ISSUER, "injected-audience"), injected_key, algorithm="RS256"),
        jwt.encode(_identity_claims(INJECTED_ISSUER, "injected-audience"), injected_key, algorithm="RS256"),
        jwt.encode(_identity_claims(INJECTED_ISSUER), injected_key, algorithm="RS256"),
        jwt.encode(_identity_claims(INJECTED_ISSUER, "wrong-audience"), injected_key, algorithm="RS256"),
    )

    assert statuses == [401, 401, 200, 401, 401]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ory", "auth0", "keycloak"])
async def test_auth_middleware_calls_only_the_injected_provider(
    provider: str,
    test_settings_factory: Callable[..., Settings],
    mock_http_client_factory: MockHTTPClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each provider URL accepts only its own token."""
    global_url = "https://global-provider.test"
    injected_url = "https://injected-provider.test"
    accepted_tokens = {global_url: "global-token", injected_url: "injected-token"}

    def answer(url: str, token: str) -> MagicMock:
        accepted = any(url.startswith(f"{base}/") and token == known for base, known in accepted_tokens.items())
        response = MagicMock(status_code=200 if accepted else 401)
        response.json.return_value = {"active": accepted, **_identity_claims(INJECTED_ISSUER)}
        return response

    async def post(
        url: str,
        *,
        data: dict[str, str],
        headers: dict[str, str],
        auth: object | None = None,
    ) -> MagicMock:
        del headers
        assert (auth is not None) is (provider == "keycloak")
        return answer(url, data["token"])

    async def get(url: str, *, headers: dict[str, str]) -> MagicMock:
        return answer(url, headers["Authorization"].removeprefix("Bearer "))

    provider_client = mock_http_client_factory()
    provider_client.post = AsyncMock(side_effect=post)
    provider_client.get = AsyncMock(side_effect=get)
    _trust_globally(monkeypatch, auth_provider_type=provider, auth_provider_url=global_url)
    provider_credentials: dict[str, object] = {}
    if provider == "keycloak":
        provider_credentials = {
            "keycloak_client_id": "injected-client",
            "keycloak_client_secret": SecretStr("injected-secret"),
        }
    application = _authenticated_app(
        test_settings_factory(
            auth_provider_type=provider,
            auth_provider_url=injected_url,
            auth_provider_issuer=INJECTED_ISSUER,
            **provider_credentials,
        )
    )

    with patch("{{ project_slug }}.core.auth.http_client", return_value=provider_client):
        statuses = await _probe_statuses(application, "global-token", "injected-token")

    assert statuses == [401, 200]


@pytest.mark.asyncio
async def test_auth_middleware_checks_cognito_tokens_against_injected_issuer(
    gateway_signer_unconfigured: GatewayTokenSigner,
    test_settings_factory: Callable[..., Settings],
    mock_http_client_factory: MockHTTPClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = gateway_signer_unconfigured
    provider_url = "https://cognito.test/pool"
    _trust_globally(
        monkeypatch,
        auth_provider_type="cognito",
        auth_provider_url=provider_url,
        auth_provider_audience="global-audience",
    )
    application = _authenticated_app(
        test_settings_factory(
            auth_provider_type="cognito",
            auth_provider_url=provider_url,
            auth_provider_issuer=signer.issuer,
            auth_provider_audience=signer.audience,
        )
    )
    jwks_client = mock_http_client_factory(get_response=signer.public_jwks)

    with patch("{{ project_slug }}.core.auth.http_client", return_value=jwks_client):
        statuses = await _probe_statuses(
            application,
            signer.sign(claims=_identity_claims(GLOBAL_ISSUER)),
            signer.sign(claims=_identity_claims(signer.issuer)),
            signer.sign(claims=_identity_claims(signer.issuer), excluded_claims={"aud"}),
            signer.sign(claims={**_identity_claims(signer.issuer), "aud": "wrong-audience"}),
        )

    assert statuses == [401, 200, 401, 401]
    jwks_client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_auth_middleware_checks_gateway_tokens_against_injected_issuer(
    gateway_signer_unconfigured: GatewayTokenSigner,
    test_settings_factory: Callable[..., Settings],
    mock_http_client_factory: MockHTTPClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = gateway_signer_unconfigured
    _trust_globally(
        monkeypatch,
        oathkeeper_jwks_url=signer.jwks_url,
        oathkeeper_issuer=signer.issuer,
        oathkeeper_audience=signer.audience,
    )
    application = _authenticated_app(
        test_settings_factory(
            oathkeeper_jwks_url=signer.jwks_url,
            oathkeeper_issuer=INJECTED_ISSUER,
            oathkeeper_audience=signer.audience,
        )
    )
    jwks_client = mock_http_client_factory(get_response=signer.public_jwks)

    with patch("{{ project_slug }}.core.auth.http_client", return_value=jwks_client):
        statuses = await _probe_statuses(
            application,
            signer.sign(claims={"email": "probe@example.com"}),
            signer.sign(claims=_identity_claims(INJECTED_ISSUER)),
        )

    assert statuses == [401, 200]


@pytest.mark.asyncio
async def test_auth_middleware_added_without_configuration_uses_app_settings(
    rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_key, global_public_key = rsa_key_pair_factory()
    injected_key, injected_public_key = rsa_key_pair_factory()
    _trust_globally(monkeypatch, jwt_public_key=global_public_key)
    application = create_app(
        test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer=INJECTED_ISSUER,
            jwt_public_key=injected_public_key,
        )
    )
    application.add_middleware(AuthMiddleware)

    statuses = await _probe_statuses(
        application,
        jwt.encode(_identity_claims(GLOBAL_ISSUER), global_key, algorithm="RS256"),
        jwt.encode(_identity_claims(INJECTED_ISSUER), injected_key, algorithm="RS256"),
    )

    assert statuses == [401, 200]
{% endif %}{% if profile != 'minimal' %}

@pytest.mark.asyncio
async def test_tenant_middleware_added_without_configuration_uses_app_settings(
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "enforce_tenant_isolation", False)
    application = create_app(test_settings_factory(enforce_tenant_isolation=True))
    application.add_middleware(TenantIsolationMiddleware)

    assert await _probe_statuses(application, "unused") == [401]
{% endif %}

@pytest.mark.asyncio
async def test_logging_middleware_added_without_configuration_uses_app_settings(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = Starlette()
    application.state.settings = test_settings_factory(request_id_header="X-State-Key")
    application.add_middleware(LoggingMiddleware)

    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/missing", headers={"X-State-Key": "from-state"})

    assert response.headers["X-State-Key"] == "from-state"


@pytest.mark.asyncio
async def test_logging_middleware_around_a_bare_asgi_app_keeps_module_defaults() -> None:
    application = LoggingMiddleware(PlainTextResponse("ok"))

    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/", headers={settings.request_id_header: "bare"})

    assert response.headers[settings.request_id_header] == "bare"
{% if profile in ['external', 'ory'] %}

def test_install_test_auth_removes_the_real_auth_middleware(
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_app(test_settings_factory())
    application.add_middleware(AuthMiddleware)

    shared_fixtures._install_test_auth(application)

    stack: list[object] = [middleware.cls for middleware in application.user_middleware]
    assert AuthMiddleware not in stack
    assert shared_fixtures.TestAuthMiddleware in stack
{% endif %}{% if profile == 'ory' %}

def test_gateway_policy_configuration_is_optional_but_must_be_complete(
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Plain Postgres startup stays valid; partial or weak private trust fails."""
    test_settings_factory().validate_config()
    test_settings_factory(
        kratos_admin_url="http://kratos:4434",
        gateway_policy_token="a3f8c7e2d9b4f1a6c0e5d8b2a7f4c9e1",
    ).validate_config()
    invalid = (
        {"kratos_admin_url": "http://kratos:4434"},
        {"gateway_policy_token": "a3f8c7e2d9b4f1a6c0e5d8b2a7f4c9e1"},
        {
            "kratos_admin_url": "http://user:password@kratos:4434",
            "gateway_policy_token": "a3f8c7e2d9b4f1a6c0e5d8b2a7f4c9e1",
        },
        {"kratos_admin_url": "http://kratos:4434", "gateway_policy_token": "replace-me"},
    )
    for overrides in invalid:
        with pytest.raises(ConfigurationError):
            test_settings_factory(**overrides).validate_config()


def test_kratos_registration_token_is_optional_masked_and_independent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Keep ordinary startup token-free and mask the separately configured callback secret."""
    # Away from the repository, no developer .env file reaches this environment load.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KRATOS_ADMIN_URL", raising=False)
    monkeypatch.delenv("GATEWAY_POLICY_TOKEN", raising=False)
    monkeypatch.setenv("KRATOS_REGISTRATION_TOKEN", "Reg1stration.token-0123456789.ABC")

    environment_settings = Settings()
    environment_settings.validate_config()
    assert environment_settings.kratos_registration_token == SecretStr("Reg1stration.token-0123456789.ABC")
    assert "Reg1stration.token-0123456789.ABC" not in repr(environment_settings)
    assert "Reg1stration.token-0123456789.ABC" not in str(environment_settings.kratos_registration_token)

    test_settings_factory(kratos_registration_token=None).validate_config()
    test_settings_factory(kratos_registration_token=SecretStr("Reg1stration.token-0123456789.ABC")).validate_config()


@pytest.mark.parametrize(
    "registration_token",
    [
        "",
        "short",
        "Reg1stration.token-0123456789.A",
        "a" * 32,
        "Reg1stration.token-0123456789.AB!",
        "__KRATOS_REGISTRATION_TOKEN__",
    ],
    ids=["blank", "short", "one-below-minimum", "low-variety", "unsafe-character", "placeholder"],
)
def test_kratos_registration_token_rejects_invalid_values(
    registration_token: str,
    test_settings_factory: Callable[..., Settings],
) -> None:
    with pytest.raises(ConfigurationError) as failure:
        test_settings_factory(kratos_registration_token=SecretStr(registration_token)).validate_config()

    assert "KRATOS_REGISTRATION_TOKEN" in str(failure.value)
    # The empty string is a substring of every message, so it has no value to leak.
    assert not registration_token or registration_token not in str(failure.value)


def test_kratos_registration_token_cannot_reuse_the_policy_token(
    test_settings_factory: Callable[..., Settings],
) -> None:
    token = "Policy-token_0123456789.ABCDEFGH"

    with pytest.raises(ConfigurationError) as failure:
        test_settings_factory(
            kratos_admin_url="http://kratos:4434",
            gateway_policy_token=token,
            kratos_registration_token=SecretStr(token),
        ).validate_config()

    assert "KRATOS_REGISTRATION_TOKEN" in str(failure.value)
    assert token not in str(failure.value)
{% endif %}