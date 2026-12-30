"""Production-app coverage for generated anonymous single-tenant mode."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import col

from fastapi_template.api import documents, memberships, organizations
from fastapi_template.core.config import ConfigurationError, Settings, settings
from fastapi_template.core.storage import get_storage_service
from fastapi_template.core.storage_providers import LocalStorageService
from fastapi_template.core.tenants import TenantContext, TenantIsolationMiddleware, public_single_tenant_enabled
from fastapi_template.main import create_app
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import ProviderIdentity, User
from fastapi_template.services.single_tenant import (
    SHARED_ACTOR_EMAIL,
    SHARED_ACTOR_NAME,
    SHARED_ORGANIZATION_NAME,
    SingleTenantIdentity,
    SingleTenantInvariantError,
    provision_single_tenant_identity,
)

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class PublicTestContext:
    database_url: str
    storage_path: Path
    session_maker: async_sessionmaker[AsyncSession]
    other_organization: Organization
    other_document_id: UUID


class TenantCoreModule(Protocol):
    async def revalidate_shared_tenant(self, session: AsyncSession, tenant: TenantContext) -> None: ...


class RevalidationModule(Protocol):
    tenant_core: TenantCoreModule


def _has_tenant_middleware(application: FastAPI) -> bool:
    return any(
        isinstance(middleware.cls, type) and issubclass(middleware.cls, TenantIsolationMiddleware)
        for middleware in application.user_middleware
    )


@pytest.fixture(autouse=True)
def ordinary_app_stack() -> None:
    """Keep the rendered public-mode settings and middleware under test."""


@pytest.fixture(autouse=True)
async def default_auth_user_in_org() -> None:
    """Keep the production-app regression free of the shared test identity."""


@pytest.fixture
async def public_test_context(
    database_url: str,
    tmp_path: Path,
    session_maker: async_sessionmaker[AsyncSession],
    org_b_with_user_b: tuple[Organization, User],
) -> PublicTestContext:
    """Reuse worker session fixtures and the standard unrelated-tenant seed."""
    other_organization, _ = org_b_with_user_b
    other_organization_id = other_organization.id
    assert other_organization_id is not None
    async with session_maker.begin() as seed_session:
        other_document = Document(
            filename="foreign.txt",
            content_type="text/plain",
            file_size=7,
            organization_id=other_organization_id,
            storage_path="foreign/document",
            storage_url="/foreign/document",
        )
        seed_session.add(other_document)
        await seed_session.flush()
        assert other_document.id is not None
    return PublicTestContext(
        database_url=database_url,
        storage_path=tmp_path,
        session_maker=session_maker,
        other_organization=other_organization,
        other_document_id=other_document.id,
    )


def _public_configuration(
    database_url: str,
    storage_path: Path,
    **overrides: bool | str | None,
) -> Settings:
    """Build explicit public settings while retaining generated-render assertions."""
    values: dict[str, bool | str | None] = {
        "database_url": database_url,
        "storage_local_path": str(storage_path),
    }
    if os.getenv("GENERATED_TEMPLATE_EXPECTED") == "1":
        assert settings.public_single_tenant is True
        # COPIER:PROFILE-INTEGRATION-BEGIN
        assert settings.auth_provider_type == "none"
        # COPIER:PROFILE-INTEGRATION-END
        assert settings.enforce_tenant_isolation is False
    else:
        values.update(
            public_single_tenant=True,
            # COPIER:PROFILE-INTEGRATION-BEGIN
            auth_provider_type="none",
            # COPIER:PROFILE-INTEGRATION-END
            enforce_tenant_isolation=False,
        )
    values.update(overrides)
    return settings.model_copy(update=values)


async def test_real_app_provisions_and_serves_one_shared_workspace(
    public_test_context: PublicTestContext,
    session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exercise anonymous uploads and tenant reads with production middleware."""
    configuration = _configure_context(public_test_context, include_request_context_in_logs=True)
    existing_user = await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL))
    assert existing_user is None

    caplog.set_level(logging.INFO)
    app = _build_public_app(configuration, public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        async with public_test_context.session_maker() as read_session:
            identity = await _read_shared_identity(read_session)
            assert identity is not None
            assert app.state.single_tenant_identity == identity

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            document_id = await _exercise_primary_requests(
                client,
                identity,
                public_test_context.other_organization,
                public_test_context.other_document_id,
            )
            completion_events: list[logging.LogRecord] = []
            for record in caplog.records:
                if record.msg == "request_completed" and record.pathname.endswith("logging.py"):
                    completion_events.append(record)
            assert completion_events
            assert all(
                not hasattr(record, "user_id") and not hasattr(record, "org_id") for record in completion_events
            )
        await _exercise_second_anonymous_client(
            transport,
            identity,
            document_id,
            public_test_context.other_document_id,
        )

    startup_messages = [
        record.getMessage()
        for record in caplog.records
        if "single-tenant mode with shared default actor" in record.getMessage()
    ]
    assert startup_messages == ["Application running in single-tenant mode with shared default actor"]

    restarted_app = _build_public_app(configuration, public_test_context.storage_path)
    async with (
        restarted_app.router.lifespan_context(restarted_app),
        public_test_context.session_maker() as read_session,
    ):
        assert await _read_shared_identity(read_session) == identity
        membership_count = await read_session.scalar(
            select(func.count()).select_from(Membership).where(col(Membership.user_id) == identity.user_id)
        )
        assert membership_count == 1
    startup_messages = [
        record.getMessage()
        for record in caplog.records
        if "single-tenant mode with shared default actor" in record.getMessage()
    ]
    assert len(startup_messages) == 2


async def test_reserved_actor_provider_link_fails_public_app_startup(
    public_test_context: PublicTestContext,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    async with session_maker.begin() as session:
        identity = await provision_single_tenant_identity(session)
        session.add(
            ProviderIdentity(
                user_id=identity.user_id,
                issuer="https://direct.example/",
                subject="reserved-actor-subject",
            )
        )

    app = _build_public_app(_configure_context(public_test_context), public_test_context.storage_path)
    with pytest.raises(SingleTenantInvariantError):
        async with app.router.lifespan_context(app):
            pytest.fail("Startup accepted a provider link on the reserved shared actor")


async def test_reserved_actor_provider_link_fails_request_revalidation(
    public_test_context: PublicTestContext,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_public_app(_configure_context(public_test_context), public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        identity = app.state.single_tenant_identity
        assert isinstance(identity, SingleTenantIdentity)
        async with session_maker.begin() as session:
            session.add(
                ProviderIdentity(
                    user_id=identity.user_id,
                    issuer="https://direct.example/",
                    subject="reserved-actor-subject",
                )
            )
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/organizations")
        assert response.status_code == HTTPStatus.FORBIDDEN


def _configure_context(context: PublicTestContext, **overrides: bool | str | None) -> Settings:
    return _public_configuration(context.database_url, context.storage_path, **overrides)


def _build_public_app(configuration: Settings, storage_path: Path) -> FastAPI:
    application = create_app(configuration)
    application.dependency_overrides[get_storage_service] = lambda: LocalStorageService(base_path=str(storage_path))
    return application


async def _exercise_primary_requests(
    client: AsyncClient,
    identity: SingleTenantIdentity,
    other_organization: Organization,
    other_document_id: UUID,
) -> UUID:
    uploaded = await client.post(
        "/documents",
        files={"file": ("shared.txt", b"visible to every caller", "text/plain")},
    )
    assert uploaded.status_code == HTTPStatus.CREATED
    document_id = UUID(uploaded.json()["id"])
    assert UUID(uploaded.json()["organization_id"]) == identity.organization_id

    downloaded = await client.get(f"/documents/{document_id}")
    assert downloaded.status_code == HTTPStatus.OK
    assert downloaded.content == b"visible to every caller"
    organization = await client.get(f"/organizations/{identity.organization_id}")
    assert organization.status_code == HTTPStatus.OK
    assert UUID(organization.json()["id"]) == identity.organization_id
    assert organization.json()["caller_role"] is None
    assert (await client.get(f"/documents/{other_document_id}")).status_code == HTTPStatus.NOT_FOUND

    org_page = await client.get(
        "/organizations",
        params={"org_id": str(other_organization.id)},
        headers={"X-Organization-ID": str(other_organization.id)},
    )
    assert org_page.status_code == HTTPStatus.OK
    assert org_page.json()["total"] == 1
    assert UUID(org_page.json()["items"][0]["id"]) == identity.organization_id
    assert org_page.json()["items"][0]["caller_role"] is None
    assert len(org_page.json()["items"][0]["users"]) == 1

    membership_page = await client.get("/memberships")
    assert membership_page.status_code == HTTPStatus.OK
    assert membership_page.json()["total"] == 1
    shared_membership = membership_page.json()["items"][0]
    assert UUID(shared_membership["organization_id"]) == identity.organization_id
    assert shared_membership["role"] == MembershipRole.MEMBER.value
    membership_id = UUID(shared_membership["id"])
    assert (await client.delete(f"/memberships/{membership_id}")).status_code == HTTPStatus.FORBIDDEN
    assert (
        await client.patch(f"/memberships/{membership_id}", json={"role": MembershipRole.OWNER.value})
    ).status_code == HTTPStatus.FORBIDDEN
    membership_after = await client.get("/memberships")
    assert membership_after.status_code == HTTPStatus.OK
    assert membership_after.json()["total"] == 1
    assert membership_after.json()["items"][0]["role"] == MembershipRole.MEMBER.value
    assert (await client.get(f"/organizations/{other_organization.id}")).status_code == HTTPStatus.NOT_FOUND
    assert (await client.post("/organizations", json={"name": "Forbidden org"})).status_code == HTTPStatus.FORBIDDEN
    assert (
        await client.patch(
            f"/organizations/{identity.organization_id}",
            json={"name": "Forbidden update"},
        )
    ).status_code == HTTPStatus.FORBIDDEN
    assert (await client.delete(f"/documents/{document_id}")).status_code == HTTPStatus.FORBIDDEN
    return document_id


async def _exercise_second_anonymous_client(
    transport: ASGITransport,
    identity: SingleTenantIdentity,
    document_id: UUID,
    other_document_id: UUID,
) -> None:
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        org_page = await client.get("/organizations")
        assert org_page.status_code == HTTPStatus.OK
        assert org_page.json()["total"] == 1
        assert UUID(org_page.json()["items"][0]["id"]) == identity.organization_id
        assert (await client.get(f"/documents/{other_document_id}")).status_code == HTTPStatus.NOT_FOUND
        assert (await client.delete(f"/documents/{document_id}")).status_code == HTTPStatus.FORBIDDEN
        document = await client.get(f"/documents/{document_id}")
        assert document.status_code == HTTPStatus.OK
        assert document.content == b"visible to every caller"


async def test_forged_identity_headers_change_nothing(
    public_test_context: PublicTestContext,
    org_b_with_user_b: tuple[Organization, User],
) -> None:
    """Client-supplied identity never moves a request out of the shared workspace."""
    other_organization, other_user = org_b_with_user_b
    forged = {
        "X-User-ID": str(other_user.id),
        "X-Email": other_user.email,
        "X-Selected-Org": str(other_organization.id),
        "Authorization": "Bearer forged.identity.token",
    }
    app = _build_public_app(_configure_context(public_test_context), public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        identity = app.state.single_tenant_identity
        assert isinstance(identity, SingleTenantIdentity)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test", headers=forged) as client:
            # Shared reads, foreign 404s, denied writes and shared uploads.
            await _exercise_primary_requests(
                client,
                identity,
                other_organization,
                public_test_context.other_document_id,
            )


async def _read_shared_identity(session: AsyncSession) -> SingleTenantIdentity | None:
    user = await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL))
    if user is None or user.id is None:
        return None
    membership = await session.scalar(select(Membership).where(col(Membership.user_id) == user.id))
    if membership is None:
        return None
    return SingleTenantIdentity(user_id=user.id, organization_id=membership.organization_id)


async def test_concurrent_provisioning_uses_independent_transactions(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    async def provision() -> SingleTenantIdentity:
        async with session_maker.begin() as session:
            return await provision_single_tenant_identity(session)

    first, second = await asyncio.gather(provision(), provision())
    assert first == second

    async with session_maker() as session:
        assert await _read_shared_identity(session) == first
        assert (
            await session.scalar(select(func.count()).select_from(User).where(col(User.email) == SHARED_ACTOR_EMAIL))
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Organization)
                .where(col(Organization.name) == SHARED_ORGANIZATION_NAME)
            )
            == 1
        )


async def test_provisioning_rollback_leaves_no_shared_rows(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(RuntimeError, match="rollback probe"):
        await _provision_then_abort(session_maker)

    async with session_maker() as session:
        assert await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL)) is None
        assert (
            await session.scalar(select(Organization).where(col(Organization.name) == SHARED_ORGANIZATION_NAME))
            is None
        )


async def _provision_then_abort(session_maker: async_sessionmaker[AsyncSession]) -> None:
    rollback_message = "rollback probe"
    async with session_maker.begin() as session:
        await provision_single_tenant_identity(session)
        raise RuntimeError(rollback_message)


@pytest.mark.parametrize(
    "incompatible_record",
    ["wrong_name", "wrong_organization_name", "missing_membership", "linked", "owner", "extra_membership"],
)
async def test_provisioning_rejects_reserved_identity_conflicts(
    incompatible_record: str,
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> None:
    if incompatible_record in {"wrong_name", "wrong_organization_name", "linked"}:
        await tenant_factory(
            organization_name=(
                "Unexpected workspace"
                if incompatible_record == "wrong_organization_name"
                else SHARED_ORGANIZATION_NAME
            ),
            user_name="Unexpected name" if incompatible_record == "wrong_name" else SHARED_ACTOR_NAME,
            email=SHARED_ACTOR_EMAIL,
            kratos_identity_id=(
                UUID("00000000-0000-0000-0000-000000000099") if incompatible_record == "linked" else None
            ),
        )
    else:
        await _seed_incompatible_records(incompatible_record, session_maker)

    async with session_maker.begin() as session:
        with pytest.raises(SingleTenantInvariantError):
            await provision_single_tenant_identity(session)

    async with session_maker() as session:
        roles = list((await session.scalars(select(col(Membership.role)))).all())
        if incompatible_record == "missing_membership":
            assert roles == []
        else:
            assert roles[0] == (MembershipRole.OWNER if incompatible_record == "owner" else MembershipRole.MEMBER)
        expected_organization_name = (
            "Unexpected workspace" if incompatible_record == "wrong_organization_name" else SHARED_ORGANIZATION_NAME
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Organization)
                .where(col(Organization.name) == expected_organization_name)
            )
            == 1
        )


async def _seed_incompatible_records(
    incompatible_record: str,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    async with session_maker.begin() as session:
        user = User(
            email=SHARED_ACTOR_EMAIL,
            name=SHARED_ACTOR_NAME,
            kratos_identity_id=None,
        )
        organization = Organization(name=SHARED_ORGANIZATION_NAME)
        extra_organization = Organization(name="Unrelated workspace")
        session.add_all([user, organization, extra_organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        assert extra_organization.id is not None
        if incompatible_record != "missing_membership":
            session.add(
                Membership(
                    user_id=user.id,
                    organization_id=organization.id,
                    role=MembershipRole.OWNER if incompatible_record == "owner" else MembershipRole.MEMBER,
                )
            )
        if incompatible_record == "extra_membership":
            session.add(Membership(user_id=user.id, organization_id=extra_organization.id))

    async with session_maker.begin() as session:
        with pytest.raises(SingleTenantInvariantError):
            await provision_single_tenant_identity(session)

    async with session_maker() as session:
        roles = list((await session.scalars(select(col(Membership.role)))).all())
        if incompatible_record == "missing_membership":
            assert roles == []
        else:
            assert roles[0] == (MembershipRole.OWNER if incompatible_record == "owner" else MembershipRole.MEMBER)
        expected_organization_name = (
            "Unexpected workspace" if incompatible_record == "wrong_organization_name" else SHARED_ORGANIZATION_NAME
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Organization)
                .where(col(Organization.name) == expected_organization_name)
            )
            == 1
        )


@pytest.mark.usefixtures(
    "reset_db",
    # COPIER:PROFILE-INTEGRATION-BEGIN
    "gateway_signer_unconfigured",
    # COPIER:PROFILE-INTEGRATION-END
)
async def test_configured_gateway_disables_public_provisioning(
    public_test_context: PublicTestContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Complete Oathkeeper trust wins even when provider is none."""
    configuration = _configure_context(
        public_test_context,
        oathkeeper_jwks_url="https://oathkeeper.example/jwks.json",
        oathkeeper_issuer="https://oathkeeper.example/",
        oathkeeper_audience="fastapi-template",
    )
    assert not settings.oathkeeper_jwks_url
    app = _build_public_app(configuration, public_test_context.storage_path)
    caplog.set_level(logging.INFO)
    assert not _has_tenant_middleware(app)
    async with app.router.lifespan_context(app):
        assert getattr(app.state, "single_tenant_identity", None) is None
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/organizations")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async with public_test_context.session_maker() as session:
        assert await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL)) is None
    startup_announced = any(
        "single-tenant mode with shared default actor" in record.getMessage() for record in caplog.records
    )
    assert not startup_announced


@pytest.fixture
async def unmigrated_database_url(database_url: str) -> AsyncGenerator[str]:
    """Provide a throwaway database that has never been migrated."""
    name = f"unmigrated_{uuid4().hex}"
    admin_engine = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as connection:
            await connection.execute(text(f"CREATE DATABASE {name}"))
        try:
            yield make_url(database_url).set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin_engine.connect() as connection:
                await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    finally:
        await admin_engine.dispose()


async def test_unmigrated_database_fails_startup_with_remedy(
    unmigrated_database_url: str,
    tmp_path: Path,
) -> None:
    """Provisioning before migrations names the fix and publishes nothing."""
    app = _build_public_app(_public_configuration(unmigrated_database_url, tmp_path), tmp_path)
    with pytest.raises(RuntimeError, match='run "alembic upgrade head" before starting the app'):
        async with app.router.lifespan_context(app):
            pytest.fail("Startup accepted an unmigrated database")
    assert getattr(app.state, "single_tenant_identity", None) is None


@pytest.mark.parametrize(
    "trust_values",
    [
        ("https://gateway.test/jwks.json", None, None),
        ("https://gateway.test/jwks.json", " ", "template-test"),
        ("https://gateway.test/jwks.json", "https://gateway.test/", " "),
        (None, "https://gateway.test/", None),
        (None, None, "template-test"),
    ],
    ids=["partial", "blank_issuer", "blank_audience", "issuer_only", "audience_only"],
)
async def test_invalid_gateway_trust_fails_before_provisioning(
    trust_values: tuple[str | None, str | None, str | None],
    public_test_context: PublicTestContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Incomplete or blank trust is a configuration error that creates nothing."""
    jwks_url, issuer, audience = trust_values
    configuration = _configure_context(
        public_test_context,
        oathkeeper_jwks_url=jwks_url,
        oathkeeper_issuer=issuer,
        oathkeeper_audience=audience,
    )
    app = _build_public_app(configuration, public_test_context.storage_path)
    caplog.set_level(logging.INFO)
    with pytest.raises(ConfigurationError):
        async with app.router.lifespan_context(app):
            pytest.fail("Startup accepted invalid gateway trust")

    async with public_test_context.session_maker() as session:
        assert await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL)) is None
    assert not any("single-tenant mode with shared default actor" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "settings_values",
    [
        (False, False, "none"),
        (True, True, "none"),
        # COPIER:PROFILE-INTEGRATION-BEGIN
        (True, False, "ory"),
        # COPIER:PROFILE-INTEGRATION-END
    ],
)
async def test_ineligible_settings_do_not_provision_shared_identity(
    settings_values: tuple[bool, bool, str],
    public_test_context: PublicTestContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Opt-out, explicit isolation and authentication keep public mode off."""
    public_enabled, enforce_isolation = settings_values[:2]
    # COPIER:PROFILE-INTEGRATION-BEGIN
    auth_provider = settings_values[2]
    # COPIER:PROFILE-INTEGRATION-END
    overrides: dict[str, bool | str | None] = {
        "public_single_tenant": public_enabled,
        "enforce_tenant_isolation": enforce_isolation,
        # COPIER:PROFILE-INTEGRATION-BEGIN
        "auth_provider_type": auth_provider,
        # COPIER:PROFILE-INTEGRATION-END
    }
    # COPIER:PROFILE-INTEGRATION-BEGIN
    if auth_provider != "none":
        overrides["auth_provider_url"] = "https://test-ory.example.com"
        overrides["auth_provider_issuer"] = "https://test-ory.example.com"
    # COPIER:PROFILE-INTEGRATION-END
    app = _build_public_app(_configure_context(public_test_context, **overrides), public_test_context.storage_path)
    caplog.set_level(logging.INFO)
    assert not _has_tenant_middleware(app)
    async with app.router.lifespan_context(app):
        assert getattr(app.state, "single_tenant_identity", None) is None
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/organizations")).status_code == HTTPStatus.UNAUTHORIZED

    async with public_test_context.session_maker() as session:
        assert await session.scalar(select(User).where(col(User.email) == SHARED_ACTOR_EMAIL)) is None
    assert not any("single-tenant mode with shared default actor" in record.getMessage() for record in caplog.records)


def test_eligibility_requires_the_declared_provider_setting() -> None:
    """A renamed provider setting must break loudly, never read as no provider."""
    undeclared = SimpleNamespace(public_single_tenant=True, enforce_tenant_isolation=False)

    with pytest.raises(AttributeError, match="auth_provider_type"):
        public_single_tenant_enabled(cast(Settings, undeclared))


async def test_missing_initialized_public_identity_fails_closed(
    public_test_context: PublicTestContext,
) -> None:
    """Requests cannot use public middleware without a committed startup identity."""
    app = _build_public_app(_configure_context(public_test_context), public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        app.state.single_tenant_identity = None
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/organizations")
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


@pytest.mark.parametrize("mutation", ["deleted", "elevated", "extra_membership"])
async def test_membership_mutation_after_startup_denies_requests_and_restart(
    mutation: str,
    public_test_context: PublicTestContext,
) -> None:
    """Membership removal, elevation or expansion cannot retain public access."""
    configuration = _configure_context(public_test_context)
    app = _build_public_app(configuration, public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        identity = app.state.single_tenant_identity
        assert isinstance(identity, SingleTenantIdentity)
        async with public_test_context.session_maker.begin() as writer:
            membership = await writer.scalar(select(Membership).where(col(Membership.user_id) == identity.user_id))
            assert membership is not None
            if mutation == "deleted":
                await writer.delete(membership)
            elif mutation == "elevated":
                membership.role = MembershipRole.OWNER
            else:
                other_organization_id = public_test_context.other_organization.id
                assert other_organization_id is not None
                writer.add(
                    Membership(
                        user_id=identity.user_id,
                        organization_id=other_organization_id,
                        role=MembershipRole.MEMBER,
                    )
                )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/organizations")).status_code == HTTPStatus.FORBIDDEN

    restarted_app = _build_public_app(configuration, public_test_context.storage_path)
    with pytest.raises(SingleTenantInvariantError):
        async with restarted_app.router.lifespan_context(restarted_app):
            pytest.fail("Startup accepted incompatible shared-actor membership")
    assert getattr(restarted_app.state, "single_tenant_identity", None) is None


async def test_shared_actor_cannot_disable_organization_or_self(
    public_test_context: PublicTestContext,
) -> None:
    """The generated MEMBER identity cannot use either access-control action."""
    configuration = _configure_context(public_test_context)
    app = _build_public_app(configuration, public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        identity = app.state.single_tenant_identity
        assert isinstance(identity, SingleTenantIdentity)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            disable_organization = await client.post(f"/organizations/{identity.organization_id}/disable")
            # COPIER:PROFILE-INTEGRATION-BEGIN
            # Only profiles with user accounts have this route.
            disable_self = await client.post("/users/me/disable")
            assert disable_self.status_code == HTTPStatus.UNAUTHORIZED
            # COPIER:PROFILE-INTEGRATION-END

        assert disable_organization.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("disabled_record", ["user", "organization"])
async def test_disabled_shared_seed_fails_request_revalidation_and_restart(
    disabled_record: str,
    public_test_context: PublicTestContext,
) -> None:
    """A shared actor or organization disabled after startup cannot serve requests."""
    configuration = _configure_context(public_test_context)
    app = _build_public_app(configuration, public_test_context.storage_path)
    async with app.router.lifespan_context(app):
        identity = app.state.single_tenant_identity
        assert isinstance(identity, SingleTenantIdentity)
        async with public_test_context.session_maker.begin() as session:
            if disabled_record == "user":
                user = await session.get(User, identity.user_id)
                assert user is not None
                user.enabled = False
            else:
                organization = await session.get(Organization, identity.organization_id)
                assert organization is not None
                organization.enabled = False

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/organizations")
        assert response.status_code == HTTPStatus.FORBIDDEN

    restarted_app = _build_public_app(configuration, public_test_context.storage_path)
    with pytest.raises(SingleTenantInvariantError):
        async with restarted_app.router.lifespan_context(restarted_app):
            pytest.fail("Startup accepted a disabled shared-tenant seed")


@pytest.mark.parametrize("endpoint", ["organizations", "memberships", "detail", "download", "upload"])
async def test_membership_change_before_route_recheck_fails_closed(
    endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
    public_test_context: PublicTestContext,
) -> None:
    """A grant after middleware but before route validation yields 403."""
    configuration = _configure_context(public_test_context)
    app = _build_public_app(configuration, public_test_context.storage_path)
    route_module = _route_module(endpoint)
    original_recheck = route_module.tenant_core.revalidate_shared_tenant
    entered = asyncio.Event()
    release = asyncio.Event()
    pause_route = False

    async def pause_before_check(session: AsyncSession, tenant: TenantContext) -> None:
        if pause_route:
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=10)
        await original_recheck(session, tenant)

    monkeypatch.setattr(route_module.tenant_core, "revalidate_shared_tenant", pause_before_check)
    try:
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                baseline = await client.post(
                    "/documents",
                    files={"file": ("baseline.txt", b"baseline", "text/plain")},
                )
                assert baseline.status_code == HTTPStatus.CREATED
                baseline_id = baseline.json()["id"]
                identity = app.state.single_tenant_identity
                assert isinstance(identity, SingleTenantIdentity)
                async with public_test_context.session_maker() as observer:
                    document_count_before_request = await observer.scalar(select(func.count()).select_from(Document))
                assert document_count_before_request is not None
                stored_files_before_request = _stored_files(public_test_context.storage_path)
                assert stored_files_before_request
                pause_route = True

                request_task = asyncio.create_task(
                    _send_endpoint_request(client, endpoint, public_test_context.other_organization, baseline_id)
                )
                try:
                    await asyncio.wait_for(entered.wait(), timeout=10)
                    await _grant_additional_membership(public_test_context, identity)
                    release.set()
                    response = await asyncio.wait_for(request_task, timeout=10)
                finally:
                    release.set()
                    if not request_task.done():
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(request_task, timeout=10)

                assert response.status_code == HTTPStatus.FORBIDDEN
                await _assert_no_upload_side_effects(
                    public_test_context, document_count_before_request, stored_files_before_request
                )
                next_request = await client.get("/organizations")
                assert next_request.status_code == HTTPStatus.FORBIDDEN
    finally:
        release.set()


@pytest.mark.parametrize("endpoint", ["organizations", "memberships", "detail"])
async def test_membership_change_after_route_snapshot_cannot_expand_results(
    endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
    public_test_context: PublicTestContext,
) -> None:
    """Route recheck snapshot and explicit IDs keep current response scoped."""
    configuration = _configure_context(public_test_context)
    app = _build_public_app(configuration, public_test_context.storage_path)
    route_module = _route_module(endpoint)
    original_recheck = route_module.tenant_core.revalidate_shared_tenant
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pause_after_check(session: AsyncSession, tenant: TenantContext) -> None:
        await original_recheck(session, tenant)
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=10)

    monkeypatch.setattr(route_module.tenant_core, "revalidate_shared_tenant", pause_after_check)
    try:
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                identity = app.state.single_tenant_identity
                assert isinstance(identity, SingleTenantIdentity)

                request_task = asyncio.create_task(
                    _send_endpoint_request(client, endpoint, public_test_context.other_organization)
                )
                try:
                    await asyncio.wait_for(entered.wait(), timeout=10)
                    await _grant_additional_membership(public_test_context, identity)
                    release.set()
                    response = await asyncio.wait_for(request_task, timeout=10)
                finally:
                    release.set()
                    if not request_task.done():
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(request_task, timeout=10)

                if endpoint == "detail":
                    assert response.status_code == HTTPStatus.NOT_FOUND
                else:
                    assert response.status_code == HTTPStatus.OK
                    assert response.json()["total"] == 1
                    items = response.json()["items"]
                    assert len(items) == 1
                    item_org_id = UUID(items[0]["organization_id"] if endpoint == "memberships" else items[0]["id"])
                    assert item_org_id == identity.organization_id
                assert (await client.get("/organizations")).status_code == HTTPStatus.FORBIDDEN
    finally:
        release.set()


def _stored_files(storage_path: Path) -> set[Path]:
    return {path.relative_to(storage_path) for path in storage_path.rglob("*") if path.is_file()}


async def _assert_no_upload_side_effects(
    context: PublicTestContext,
    document_count: int,
    stored_files: set[Path],
) -> None:
    async with context.session_maker() as observer:
        assert await observer.scalar(select(func.count()).select_from(Document)) == document_count
    assert _stored_files(context.storage_path) == stored_files


async def _send_endpoint_request(
    client: AsyncClient,
    endpoint: str,
    other_organization: Organization,
    document_id: str | None = None,
) -> Response:
    if endpoint == "organizations":
        return await client.get("/organizations")
    if endpoint == "memberships":
        return await client.get("/memberships")
    if endpoint == "detail":
        return await client.get(f"/organizations/{other_organization.id}")
    if endpoint == "download" and document_id is not None:
        return await client.get(f"/documents/{document_id}")
    return await client.post(
        "/documents",
        files={"file": ("blocked.txt", b"must not store", "text/plain")},
    )


async def _grant_additional_membership(
    context: PublicTestContext,
    identity: SingleTenantIdentity,
) -> None:
    other_organization_id = context.other_organization.id
    assert other_organization_id is not None
    async with context.session_maker.begin() as writer:
        writer.add(
            Membership(
                user_id=identity.user_id,
                organization_id=other_organization_id,
                role=MembershipRole.MEMBER,
            )
        )
    async with context.session_maker() as observer:
        membership = await observer.scalar(
            select(Membership).where(
                col(Membership.user_id) == identity.user_id,
                col(Membership.organization_id) == other_organization_id,
            )
        )
        assert membership is not None


def _route_module(endpoint: str) -> RevalidationModule:
    if endpoint in {"organizations", "detail"}:
        return cast(RevalidationModule, organizations)
    if endpoint == "memberships":
        return cast(RevalidationModule, memberships)
    return cast(RevalidationModule, documents)
