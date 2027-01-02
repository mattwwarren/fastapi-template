"""Integration tests for the private Kratos registration webhook."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from http import HTTPStatus
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.auth import AuthMiddleware, IdentityNamespace, _VerifiedIdentity
from fastapi_template.core.config import Settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.db.session import get_session
from fastapi_template.main import create_app
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.platform_operator import PlatformRole
from fastapi_template.models.user import User
from fastapi_template.services.platform_operator import bind_platform_operator, is_external_identity_claim_conflict
from fastapi_template.tests.conftest import wait_for_session_blocker

REGISTRATION_URL = "/_admin/webhooks/kratos/registration"
REGISTRATION_TOKEN = "Reg1stration.token-0123456789.ABC"
POLICY_TOKEN = "Policy-token_0123456789.ABCDEFGH"
CALLER_REJECTED = {"detail": "Registration caller rejected"}


def _payload(identity_id: str, email: str) -> dict[str, object]:
    return {
        "identity": {
            "id": identity_id,
            "traits": {
                "email": email,
                "name": {"first": "Jane", "last": "Doe"},
            },
        }
    }


def _registration_app(
    settings_factory: Callable[..., Settings],
    sessions: async_sessionmaker[AsyncSession],
    *,
    protected: bool,
    registration_token: SecretStr | None,
) -> FastAPI:
    configuration = settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        kratos_registration_token=registration_token,
        enforce_tenant_isolation=protected,
        oathkeeper_jwks_url="http://oathkeeper.test/.well-known/jwks.json" if protected else None,
        oathkeeper_issuer="http://oathkeeper.test/" if protected else None,
        oathkeeper_audience="api" if protected else None,
    )
    application = create_app(configuration)
    application.state.async_session_maker = sessions
    if protected:
        # Tenant first, then Auth, as documented: the last added runs first.
        application.add_middleware(TenantIsolationMiddleware, configuration=configuration)
        application.add_middleware(AuthMiddleware, configuration=configuration)
    return application


@pytest.fixture(autouse=True)
async def default_auth_user_in_org(reset_db: None) -> None:
    """Use the autouse reset_db fixture without seeding unrelated tenant rows."""
    assert reset_db is None


@pytest.fixture
async def client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    application = _registration_app(
        test_settings_factory,
        session_maker,
        protected=False,
        registration_token=SecretStr(REGISTRATION_TOKEN),
    )
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as test_client:
        yield test_client


@pytest.fixture
async def protected_client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    application = _registration_app(
        test_settings_factory,
        session_maker,
        protected=True,
        registration_token=SecretStr(REGISTRATION_TOKEN),
    )
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as test_client:
        yield test_client


@pytest.fixture
async def unconfigured_client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    application = _registration_app(
        test_settings_factory,
        session_maker,
        protected=False,
        registration_token=None,
    )
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as test_client:
        yield test_client


async def _registration_counts(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int, int]:
    async with sessions() as session:
        users = await session.scalar(select(func.count()).select_from(User))
        organizations = await session.scalar(select(func.count()).select_from(Organization))
        memberships = await session.scalar(select(func.count()).select_from(Membership))
    assert users is not None
    assert organizations is not None
    assert memberships is not None
    return users, organizations, memberships


async def _wait_for_tagged_registration_backend(
    sessions: async_sessionmaker[AsyncSession],
    tag: str,
    holder_pid: int,
) -> int:
    """Match the webhook's single tagged backend to the operator lock holder."""
    async with asyncio.timeout(5):
        waiter_pid: int | None = None
        while waiter_pid is None:
            async with sessions() as observer:
                pids = list(
                    (
                        await observer.scalars(
                            text(
                                "SELECT pid FROM pg_stat_activity "
                                "WHERE datname = current_database() AND application_name = :tag"
                            ),
                            {"tag": tag},
                        )
                    ).all()
                )
            if pids:
                assert len(pids) == 1
                waiter_pid = pids[0]
            else:
                await asyncio.sleep(0.01)
        assert waiter_pid != holder_pid
        await wait_for_session_blocker(sessions, waiter_pid, holder_pid)
        async with sessions() as observer:
            current_pids = list(
                (
                    await observer.scalars(
                        text(
                            "SELECT pid FROM pg_stat_activity "
                            "WHERE datname = current_database() AND application_name = :tag"
                        ),
                        {"tag": tag},
                    )
                ).all()
            )
        assert current_pids == [waiter_pid]
        return waiter_pid


def _tag_registration_session(
    application: FastAPI,
    sessions: async_sessionmaker[AsyncSession],
    expected_tag: str,
) -> Callable[[], None]:
    """Tag only the matching request's own session and preserve rollback."""

    async def tagged_session(request: Request) -> AsyncGenerator[AsyncSession]:
        async with sessions() as request_session:
            if request.headers.get("X-Test-Request-ID") == expected_tag:
                await request_session.execute(
                    text("SELECT set_config('application_name', :tag, true)"), {"tag": expected_tag}
                )
                await request_session.execute(
                    text("SELECT set_config('statement_timeout', :timeout, true)"), {"timeout": "8000ms"}
                )
            try:
                yield request_session
            except Exception:
                await request_session.rollback()
                raise

    previous_override = application.dependency_overrides.get(get_session)
    application.dependency_overrides[get_session] = tagged_session

    def restore_override() -> None:
        if previous_override is None:
            application.dependency_overrides.pop(get_session, None)
        else:
            application.dependency_overrides[get_session] = previous_override

    return restore_override


async def _finish_registration_call(call: asyncio.Task[Response]) -> Response:
    """Join a request after releasing its holder, and bound failure cleanup."""
    try:
        return await asyncio.wait_for(asyncio.shield(call), timeout=10)
    except TimeoutError:
        call.cancel()
        await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), timeout=1)
        if call.done() and not call.cancelled():
            call.result()
        raise


async def _cleanup_registration_race(
    holder: AsyncSession,
    call: asyncio.Task[Response] | None,
    restore_override: Callable[[], None] | None,
) -> None:
    try:
        if holder.in_transaction():
            await holder.rollback()
    finally:
        try:
            if call is not None and not call.done():
                await _finish_registration_call(call)
            elif call is not None and not call.cancelled():
                call.result()
        finally:
            try:
                await holder.close()
            finally:
                if restore_override is not None:
                    restore_override()


class TestKratosRegistrationWebhook:
    """Test credential enforcement, provisioning and idempotency through FastAPI."""

    @pytest.mark.asyncio
    async def test_registration_creates_user_org_and_owner_membership(
        self,
        client: AsyncClient,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A credentialed hook creates one user, organization, and OWNER membership."""
        identity_id = uuid4()
        email = f"webhook-{identity_id}@example.com"

        response = await client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(identity_id), email),
        )

        assert response.status_code == HTTPStatus.OK
        body = response.json()
        assert body["status"] == "created"

        user = (await session.execute(select(User).where(col(User.kratos_identity_id) == identity_id))).scalar_one()
        assert str(user.id) == body["user_id"]
        assert user.email == email

        org = (
            await session.execute(select(Organization).where(col(Organization.id) == UUID(body["organization_id"])))
        ).scalar_one_or_none()
        assert org is not None
        assert str(org.id) == body["organization_id"]

        membership = (
            await session.execute(
                select(Membership).where(
                    col(Membership.user_id) == user.id,
                    col(Membership.organization_id) == org.id,
                )
            )
        ).scalar_one()
        assert membership.role == MembershipRole.OWNER
        assert await _registration_counts(session_maker) == (1, 1, 1)

    @pytest.mark.asyncio
    async def test_registration_is_idempotent_with_production_middlewares(
        self,
        protected_client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The exact callback exemption leaves its own credential check in place."""
        identity_id = uuid4()
        email = f"webhook-idem-{identity_id}@example.com"
        headers = {"X-Kratos-Registration": REGISTRATION_TOKEN}

        first = await protected_client.post(REGISTRATION_URL, headers=headers, json=_payload(str(identity_id), email))
        assert first.status_code == HTTPStatus.OK
        first_body = first.json()
        assert first_body["status"] == "created"
        after_first = await _registration_counts(session_maker)
        assert after_first == (1, 1, 1)

        second = await protected_client.post(REGISTRATION_URL, headers=headers, json=_payload(str(identity_id), email))
        assert second.status_code == HTTPStatus.OK
        second_body = second.json()

        assert second_body["status"] == "already_exists"
        assert second_body["user_id"] == first_body["user_id"]
        assert second_body["organization_id"] == first_body["organization_id"]
        assert await _registration_counts(session_maker) == after_first

        rejected = await protected_client.post(
            REGISTRATION_URL,
            json=_payload(str(uuid4()), f"rejected-{uuid4()}@example.com"),
        )
        assert rejected.status_code == HTTPStatus.FORBIDDEN
        assert await _registration_counts(session_maker) == after_first

        neighbor = await protected_client.post(
            f"{REGISTRATION_URL}/",
            headers=headers,
            json=_payload(str(uuid4()), f"neighbor-{uuid4()}@example.com"),
        )
        assert neighbor.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers",
        [
            pytest.param([], id="missing"),
            pytest.param([("X-Kratos-Registration", "")], id="empty"),
            pytest.param([("X-Kratos-Registration", "wrong-registration-token-0000000000")], id="wrong"),
            pytest.param(
                [
                    ("X-Kratos-Registration", REGISTRATION_TOKEN),
                    ("X-Kratos-Registration", REGISTRATION_TOKEN),
                ],
                id="duplicate-correct",
            ),
            pytest.param(
                [
                    ("X-Kratos-Registration", REGISTRATION_TOKEN),
                    ("X-Kratos-Registration", "wrong-registration-token-0000000000"),
                ],
                id="duplicate-mixed",
            ),
            pytest.param([(b"X-Kratos-Registration", b"\xff")], id="non-ascii-byte"),
            pytest.param([("Authorization", "Bearer ignored-token")], id="bearer-only"),
            pytest.param([("X-User-ID", str(uuid4()))], id="identity-only"),
            pytest.param([("X-Gateway-Policy", POLICY_TOKEN)], id="policy-only"),
            pytest.param([("X-Kratos-Registration", POLICY_TOKEN)], id="policy-token-not-registration-token"),
        ],
    )
    async def test_invalid_registration_credentials_do_not_provision_rows(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        headers: list[tuple[str, str]] | list[tuple[bytes, bytes]],
    ) -> None:
        identity_id = uuid4()
        # The default capture level would hide an INFO or DEBUG record that carries a credential.
        caplog.set_level(logging.DEBUG)
        response = await client.post(
            REGISTRATION_URL,
            headers=headers,
            json=_payload(str(identity_id), f"invalid-{identity_id}@example.com"),
        )

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.json() == CALLER_REJECTED
        assert await _registration_counts(session_maker) == (0, 0, 0)
        assert REGISTRATION_TOKEN not in response.text + caplog.text
        assert POLICY_TOKEN not in response.text + caplog.text

    @pytest.mark.asyncio
    async def test_unconfigured_registration_credential_returns_503(
        self,
        unconfigured_client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        response = await unconfigured_client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(uuid4()), "unconfigured@example.com"),
        )

        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert response.json() == {"detail": "Registration authority unavailable"}
        assert await _registration_counts(session_maker) == (0, 0, 0)
        assert REGISTRATION_TOKEN not in response.text + caplog.text
        assert POLICY_TOKEN not in response.text + caplog.text

    @pytest.mark.asyncio
    async def test_valid_registration_credential_keeps_payload_validation(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        response = await client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(uuid4()), "invalid-email"),
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert await _registration_counts(session_maker) == (0, 0, 0)

    @pytest.mark.asyncio
    async def test_empty_body_probe_separates_credential_from_payload(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """The deployment guide verifies a rollout with this probe, which must provision nothing."""
        rejected = await client.post(REGISTRATION_URL, json={})
        accepted = await client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json={},
        )

        assert rejected.status_code == HTTPStatus.FORBIDDEN
        assert accepted.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert await _registration_counts(session_maker) == (0, 0, 0)

    @pytest.mark.asyncio
    async def test_registration_propagates_unrelated_integrity_failure(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """A duplicate customer email stays an integrity error, not an identity refusal."""
        identity_id = uuid4()
        existing_identity_id = uuid4()
        email = f"duplicate-email-{uuid4()}@example.com"
        async with session_maker() as setup_session:
            setup_session.add(
                User(
                    email=email,
                    name="Existing customer",
                    kratos_identity_id=existing_identity_id,
                )
            )
            await setup_session.commit()

        before_counts = await _registration_counts(session_maker)
        with pytest.raises(IntegrityError) as failure:
            await client.post(
                REGISTRATION_URL,
                headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
                json=_payload(str(identity_id), email),
            )

        constraint_name = getattr(getattr(failure.value.orig, "diag", None), "constraint_name", None)
        assert constraint_name == "uq_app_user_email"
        assert not is_external_identity_claim_conflict(failure.value)
        assert await _registration_counts(session_maker) == before_counts
        async with session_maker() as session:
            existing = await session.scalar(select(User).where(col(User.email) == email))
        assert existing is not None
        assert existing.kratos_identity_id == existing_identity_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operator_commits", [True, False], ids=["operator-commit", "operator-rollback"])
    async def test_registration_waits_on_the_operator_claim(
        self,
        operator_commits: bool,
        session_maker: async_sessionmaker[AsyncSession],
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """The real webhook session is the tagged backend blocked by the held claim."""
        identity_id = uuid4()
        email = f"claim-race-{identity_id}@example.com"
        tag = f"registration-{uuid4().hex}"
        holder = session_maker()
        transaction = await holder.begin()
        call: asyncio.Task[Response] | None = None
        restore_override: Callable[[], None] | None = None
        try:
            await bind_platform_operator(
                holder,
                _VerifiedIdentity(
                    subject=str(identity_id),
                    issuer="https://ory.example/",
                    email=None,
                    organization_id=None,
                    namespace=IdentityNamespace.KRATOS,
                    auth_source="registration-race-test",
                ),
                PlatformRole.PLATFORM_ADMIN,
            )
            holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            assert holder_pid is not None

            application = _registration_app(
                test_settings_factory,
                session_maker,
                protected=True,
                registration_token=SecretStr(REGISTRATION_TOKEN),
            )

            restore_override = _tag_registration_session(application, session_maker, tag)
            async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
                call = asyncio.create_task(
                    client.post(
                        REGISTRATION_URL,
                        headers={
                            "X-Kratos-Registration": REGISTRATION_TOKEN,
                            "X-Test-Request-ID": tag,
                        },
                        json=_payload(str(identity_id), email),
                    )
                )
                waiter_pid = await _wait_for_tagged_registration_backend(session_maker, tag, holder_pid)
                assert waiter_pid != holder_pid
                assert not call.done()

                if operator_commits:
                    await transaction.commit()
                else:
                    await transaction.rollback()
                response = await _finish_registration_call(call)
                if operator_commits:
                    assert response.status_code == HTTPStatus.CONFLICT
                    assert response.json() == {"detail": "External identity is unavailable."}
                    assert await _registration_counts(session_maker) == (0, 0, 0)
                else:
                    assert response.status_code == HTTPStatus.OK
                    assert response.json()["status"] == "created"
                    replay = await client.post(
                        REGISTRATION_URL,
                        headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
                        json=_payload(str(identity_id), email),
                    )
                    assert replay.status_code == HTTPStatus.OK
                    assert replay.json()["status"] == "already_exists"
                    assert await _registration_counts(session_maker) == (1, 1, 1)
        finally:
            await _cleanup_registration_race(holder, call, restore_override)

    @pytest.mark.asyncio
    async def test_committed_registration_prevents_operator_binding(
        self,
        protected_client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        identity_id = uuid4()
        response = await protected_client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(identity_id), f"committed-{identity_id}@example.com"),
        )
        assert response.status_code == HTTPStatus.OK

        async with session_maker() as session:
            with pytest.raises(IntegrityError) as rejected:
                async with session.begin_nested():
                    await bind_platform_operator(
                        session,
                        _VerifiedIdentity(
                            subject=str(identity_id),
                            issuer="https://ory.example/",
                            email=None,
                            organization_id=None,
                            namespace=IdentityNamespace.KRATOS,
                            auth_source="registration-commit-test",
                        ),
                        PlatformRole.PLATFORM_ADMIN,
                    )
            assert is_external_identity_claim_conflict(rejected.value)
