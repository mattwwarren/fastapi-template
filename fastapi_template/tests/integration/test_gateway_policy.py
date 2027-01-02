"""PostgreSQL-backed service-admission policy checks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.config import Settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.machine_api import create_machine_app
from fastapi_template.main import create_app
from fastapi_template.models.gateway_policy import (
    GatewayDeny,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.services import gateway_policy
from fastapi_template.services.gateway_policy import check_service_access
from fastapi_template.services.kratos_admin import KratosIdentityEvidence
from fastapi_template.tests.conftest import (
    GatewayPolicyFactory,
    GatewayPolicySeed,
    GatewayPolicySeedOptions,
    KratosIdentityTransport,
)

POLICY_TOKEN = "policy-test-token-3e62113f-8bca-4fc0-9fe4"
REGISTRATION_TOKEN = "registration-only-token-0123456789.ABC"
POLICY_PATH = "/_admin/internal/check-service"


def _configuration(factory: Callable[..., Settings]) -> Settings:
    return factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_default_member_and_scoped_deny_do_not_require_tenant_mapping(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = _configuration(test_settings_factory)

    async with session_maker() as session, session.begin():
        control = GatewayService(service_id="reports", required_role="member", enabled=True)
        session.add(control)
        await session.flush()
        assert control.id is not None
        session.add(GatewayDeny(subject_id=seed.subject_id, service_id=control.id, denied=True))

    async with session_maker() as session:
        api_access = await check_service_access(session, configuration, seed.identity_id, "api")
        reports_access = await check_service_access(session, configuration, seed.identity_id, "reports")
        unknown_service = await check_service_access(session, configuration, seed.identity_id, "missing")

    assert api_access.allowed
    assert not reports_access.allowed
    assert reports_access.reason == "explicit_deny"
    assert not unknown_service.allowed
    assert unknown_service.reason == "missing_policy"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_in_process_policy_allows_and_revokes_without_machine_callback_secrets(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
) -> None:
    seed = await gateway_policy_factory()
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=None,
        kratos_registration_token=None,
        oathkeeper_jwks_url="http://oathkeeper.test/.well-known/jwks.json",
        oathkeeper_issuer="http://oathkeeper.test/",
        oathkeeper_audience="api",
    )
    assert configuration.kratos_registration_token is None

    async with session_maker() as session:
        allowed = await check_service_access(session, configuration, seed.identity_id, seed.service_id)
    assert allowed.allowed

    async with session_maker() as session, session.begin():
        session.add(GatewayDeny(subject_id=seed.subject_id, service_id=seed.service_row_id, denied=True))
    async with session_maker() as session:
        revoked = await check_service_access(session, configuration, seed.identity_id, seed.service_id)
    assert not revoked.allowed
    assert revoked.reason == "explicit_deny"

    machine = create_machine_app(configuration)
    machine.state.async_session_maker = session_maker
    async with AsyncClient(transport=ASGITransport(app=machine), base_url="http://machine") as client:
        response = await client.post(
            POLICY_PATH,
            json={"subject": str(seed.identity_id), "service_id": seed.service_id},
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "Policy authority unavailable"}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_service_role_restriction_and_live_identity_fail_closed(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="staff", required_role="operator"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = _configuration(test_settings_factory)
    async with session_maker() as session:
        missing_role = await check_service_access(session, configuration, seed.identity_id, "staff")
    assert not missing_role.allowed
    assert missing_role.reason == "role_required"

    async with session_maker() as session, session.begin():
        subject = await session.get(GatewaySubject, seed.subject_id)
        assert subject is not None
        subject.roles = ["member", "operator"]
    async with session_maker() as session:
        allowed = await check_service_access(session, configuration, seed.identity_id, "staff")
    assert allowed.allowed

    kratos_identity_transport.identities[str(seed.identity_id)]["state"] = "inactive"
    async with session_maker() as session:
        inactive = await check_service_access(session, configuration, seed.identity_id, "staff")
    assert not inactive.allowed
    assert inactive.reason == "identity_inactive"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_expired_pending_and_unresolved_subjects_are_denied_before_identity_lookup(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
    kratos_identity_transport: KratosIdentityTransport,
) -> None:
    identity_id = uuid4()
    subject_id = uuid4()
    email = f"pending-{identity_id.hex}@example.com"
    async with session_maker() as session, session.begin():
        service = GatewayService(service_id="pending-check", required_role="member", enabled=True)
        session.add(service)
        subject = GatewaySubject(
            id=subject_id,
            kratos_identity_id=identity_id,
            invited_email=email,
            state=GatewaySubjectState.PENDING,
            invitation_expires_at=datetime.now(UTC) - timedelta(seconds=1),
            roles=["member"],
            remote_sync_status=GatewaySyncStatus.PENDING,
        )
        session.add(subject)
        await session.flush()

    configuration = _configuration(test_settings_factory)
    async with session_maker() as session:
        decision = await check_service_access(session, configuration, identity_id, "pending-check")
    assert not decision.allowed
    assert decision.reason == "subject_inactive"
    assert not kratos_identity_transport.requests


@pytest.mark.integration
@pytest.mark.asyncio
async def test_internal_service_route_requires_private_header_and_strict_body(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
    kratos_identity_transport: KratosIdentityTransport,
    gateway_policy_factory: GatewayPolicyFactory,
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = _configuration(test_settings_factory)
    application = create_machine_app(configuration)
    application.state.async_session_maker = session_maker
    policy_token = configuration.gateway_policy_token
    assert policy_token is not None
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        spoofed = await client.post(
            "/_admin/internal/check-service",
            json={"subject": str(seed.identity_id), "service_id": "api"},
            headers={"X-User-ID": str(seed.identity_id)},
        )
        extra = await client.post(
            "/_admin/internal/check-service",
            json={"subject": str(seed.identity_id), "service_id": "api", "role": "member"},
            headers={"X-Gateway-Policy": policy_token},
        )
        accepted = await client.post(
            "/_admin/internal/check-service",
            json={"subject": str(seed.identity_id), "service_id": "api"},
            headers={"X-Gateway-Policy": policy_token},
        )

    assert spoofed.status_code == 403
    assert extra.status_code == 422
    assert accepted.status_code == 200
    assert accepted.json() == {"allowed": True}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_policy_authority_timeout_fails_closed(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    gateway_policy_deadlines: Callable[[float], None],
    test_settings_factory: Callable[..., Settings],
) -> None:
    seed: GatewayPolicySeed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active")
    gateway_policy_deadlines(0.01)

    async def delayed(*_args: object) -> KratosIdentityEvidence:
        await asyncio.sleep(0.05)
        return KratosIdentityEvidence(seed.identity_id, True, seed.email, True, True)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(gateway_policy, "get_identity_evidence", delayed)
        async with session_maker() as session:
            decision = await check_service_access(
                session, _configuration(test_settings_factory), seed.identity_id, "api"
            )
    assert not decision.allowed
    assert decision.reason == "authority_unavailable"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_policy_check_holds_no_database_connection_during_the_kratos_call(
    database_url: str,
    gateway_policy_factory: GatewayPolicyFactory,
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await gateway_policy_factory()
    engine = create_async_engine(database_url, pool_size=1, max_overflow=0, pool_timeout=2)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    asked = asyncio.Event()
    release = asyncio.Event()

    async def blocked(*_args: object) -> KratosIdentityEvidence:
        asked.set()
        await release.wait()
        return KratosIdentityEvidence(seed.identity_id, True, seed.email, True, True)

    monkeypatch.setattr(gateway_policy, "get_identity_evidence", blocked)
    try:
        async with maker() as session:
            check = asyncio.create_task(
                check_service_access(session, _configuration(test_settings_factory), seed.identity_id, "api")
            )
            await asyncio.wait_for(asked.wait(), timeout=5)
            try:
                async with maker() as other:
                    assert await other.scalar(text("SELECT 1")) == 1
            finally:
                release.set()
            assert (await check).allowed
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_subjects_are_independent_and_a_database_failure_denies_until_recovery(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
) -> None:
    denied = await gateway_policy_factory(GatewayPolicySeedOptions(denied=True))
    allowed = await gateway_policy_factory()
    for seed in (denied, allowed):
        kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = _configuration(test_settings_factory)
    unreachable = create_async_engine(make_url(database_url).set(port=1), poolclass=NullPool)

    async def reason(maker: async_sessionmaker[AsyncSession], identity_id: UUID) -> str:
        async with maker() as session:
            return (await check_service_access(session, configuration, identity_id, "api")).reason

    try:
        assert await reason(session_maker, denied.identity_id) == "explicit_deny"
        assert await reason(async_sessionmaker(unreachable), allowed.identity_id) == "authority_unavailable"
        assert await reason(session_maker, allowed.identity_id) == "allowed"
    finally:
        await unreachable.dispose()

    del kratos_identity_transport.identities[str(allowed.identity_id)]
    assert await reason(session_maker, allowed.identity_id) == "identity_not_found"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_non_ascii_caller_credential_is_refused(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> None:
    application = create_machine_app(_configuration(test_settings_factory))
    application.state.async_session_maker = session_maker

    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        response = await client.post(
            "/_admin/internal/check-service", content=b"{}", headers=[(b"X-Gateway-Policy", b"caf\xe9")]
        )

    assert response.status_code == 403


@pytest.fixture
async def machine_client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    """A machine listener with its real callback router and test database."""
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        kratos_registration_token=SecretStr(REGISTRATION_TOKEN),
    )
    application = create_machine_app(configuration)
    application.state.async_session_maker = session_maker
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield client


@pytest.fixture
async def protected_public_client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        enforce_tenant_isolation=True,
        oathkeeper_jwks_url="http://oathkeeper.test/.well-known/jwks.json",
        oathkeeper_issuer="http://oathkeeper.test/",
        oathkeeper_audience="api",
    )
    application = create_app(configuration)
    application.state.async_session_maker = session_maker
    application.add_middleware(TenantIsolationMiddleware, configuration=configuration)
    application.add_middleware(AuthMiddleware, configuration=configuration)
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield client


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("denied", "expected"),
    [
        pytest.param(False, (200, {"allowed": True}), id="allowed"),
        pytest.param(True, (403, {"detail": "Service access denied"}), id="denied"),
    ],
)
async def test_the_policy_call_reaches_the_evaluator_through_the_machine_factory(
    machine_client: AsyncClient,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    denied: bool,
    expected: tuple[int, dict[str, object]],
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api", denied=denied))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)

    response = await machine_client.post(
        POLICY_PATH,
        headers={"X-Gateway-Policy": POLICY_TOKEN},
        json={"subject": str(seed.identity_id), "service_id": "api"},
    )

    assert (response.status_code, response.json()) == expected


@pytest.mark.integration
@pytest.mark.asyncio
async def test_missing_kratos_identity_is_forbidden_through_the_policy_route(
    machine_client: AsyncClient,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    identity_id = str(seed.identity_id)
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    request_headers = {"X-Gateway-Policy": POLICY_TOKEN}
    request_body = {"subject": identity_id, "service_id": "api"}
    identity_path = f"/admin/identities/{identity_id}"

    accepted = await machine_client.post(POLICY_PATH, headers=request_headers, json=request_body)

    assert (accepted.status_code, accepted.json()) == (200, {"allowed": True})
    assert ("GET", identity_path) in kratos_identity_transport.requests

    kratos_identity_transport.requests.clear()
    del kratos_identity_transport.identities[identity_id]
    refused = await machine_client.post(POLICY_PATH, headers=request_headers, json=request_body)

    assert (refused.status_code, refused.json()) == (403, {"detail": "Service access denied"})
    assert ("GET", identity_path) in kratos_identity_transport.requests
    assert identity_id not in kratos_identity_transport.identities


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"X-Gateway-Policy": "wrong-policy-token-0123456789abcdefgh"}, id="wrong"),
        pytest.param({"X-Gateway-Policy": REGISTRATION_TOKEN}, id="registration-secret-as-policy"),
        pytest.param({"Authorization": "Bearer not-the-policy-credential"}, id="bearer-only"),
        pytest.param({"X-Kratos-Registration": REGISTRATION_TOKEN}, id="registration-secret-only"),
    ],
)
async def test_the_exempt_policy_route_still_requires_its_own_credential(
    machine_client: AsyncClient,
    kratos_identity_transport: KratosIdentityTransport,
    headers: dict[str, str],
) -> None:
    response = await machine_client.post(
        POLICY_PATH, headers=headers, json={"subject": str(uuid4()), "service_id": "api"}
    )

    assert (response.status_code, response.json()) == (403, {"detail": "Policy caller rejected"})
    assert kratos_identity_transport.requests == []


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/_admin",
        "/_admin/internal",
        f"{POLICY_PATH}/",
        f"{POLICY_PATH}/extra",
        f"{POLICY_PATH}s",
        "/_admin/internal/check-org-membership",
        "/_admin/webhooks/kratos",
        "/_admin/webhooks/kratos/registration/",
        "/_admin/webhooks/kratos/registration/child",
        "/_admin/webhooks/kratos/registrations",
        "/_ADMIN/webhooks/kratos/registration",
    ],
)
async def test_neighbouring_admin_paths_still_require_authentication(
    protected_public_client: AsyncClient,
    path: str,
) -> None:
    response = await protected_public_client.post(path, headers={"X-Gateway-Policy": POLICY_TOKEN}, json={})

    assert (response.status_code, response.json()) == (401, {"detail": "Missing or invalid Authorization header"})
