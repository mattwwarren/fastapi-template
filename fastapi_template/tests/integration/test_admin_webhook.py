"""Integration tests for the private Kratos registration webhook."""

import logging
from collections.abc import AsyncGenerator, Callable
from http import HTTPStatus
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.config import Settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.machine_api import create_machine_app
from fastapi_template.main import create_app
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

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
    registration_token: SecretStr | None,
) -> FastAPI:
    configuration = settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token=POLICY_TOKEN,
        kratos_registration_token=registration_token,
        include_request_context_in_logs=True,
    )
    application = create_machine_app(configuration)
    application.state.async_session_maker = sessions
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
        registration_token=SecretStr(REGISTRATION_TOKEN),
    )
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as test_client:
        yield test_client


@pytest.fixture
async def public_client(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    configuration = test_settings_factory(
        database_url=database_url,
        enforce_tenant_isolation=True,
        oathkeeper_jwks_url="http://oathkeeper.test/.well-known/jwks.json",
        oathkeeper_issuer="http://oathkeeper.test/",
        oathkeeper_audience="api",
    )
    application = create_app(configuration)
    application.state.async_session_maker = session_maker
    # Tenant first, then Auth, as documented: the last added runs first.
    application.add_middleware(TenantIsolationMiddleware, configuration=configuration)
    application.add_middleware(AuthMiddleware, configuration=configuration)
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as test_client:
        yield test_client


@pytest.fixture
async def public_unprotected_client(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
) -> AsyncGenerator[AsyncClient]:
    application = create_app(test_settings_factory())
    application.state.async_session_maker = session_maker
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
    async def test_registration_is_idempotent_on_machine_and_absent_from_public(
        self,
        client: AsyncClient,
        public_client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The machine owns registration while customer middleware protects the public app."""
        identity_id = uuid4()
        email = f"webhook-idem-{identity_id}@example.com"
        headers = {"X-Kratos-Registration": REGISTRATION_TOKEN}
        headers.update(
            {
                "X-User-ID": str(uuid4()),
                "X-Email": "spoofed@example.com",
                "X-Selected-Org": str(uuid4()),
            }
        )

        caplog.set_level(logging.INFO, logger="fastapi_template.core.logging")
        caplog.set_level(logging.DEBUG, logger="fastapi_template.db.session")
        first = await client.post(
            REGISTRATION_URL,
            headers={**headers, "X-Request-ID": "registration-created"},
            json=_payload(str(identity_id), email),
        )
        assert first.status_code == HTTPStatus.OK
        first_body = first.json()
        assert set(first_body) == {"status", "user_id", "organization_id"}
        assert first_body["status"] == "created"
        assert UUID(first_body["user_id"])
        assert UUID(first_body["organization_id"])
        self._assert_registration_logs(caplog.records, "registration-created", HTTPStatus.OK)
        after_first = await _registration_counts(session_maker)
        assert after_first == (1, 1, 1)

        caplog.clear()
        second = await client.post(
            REGISTRATION_URL,
            headers={**headers, "X-Request-ID": "registration-replayed"},
            json=_payload(str(identity_id), email),
        )
        assert second.status_code == HTTPStatus.OK
        second_body = second.json()

        assert set(second_body) == {"status", "user_id", "organization_id"}
        assert second_body["status"] == "already_exists"
        assert second_body["user_id"] == first_body["user_id"]
        assert second_body["organization_id"] == first_body["organization_id"]
        self._assert_registration_logs(caplog.records, "registration-replayed", HTTPStatus.OK)
        assert await _registration_counts(session_maker) == after_first

        caplog.clear()
        rejected = await client.post(
            REGISTRATION_URL,
            headers={
                "X-Request-ID": "registration-denied",
                "X-User-ID": str(uuid4()),
                "X-Email": "spoofed@example.com",
                "X-Selected-Org": str(uuid4()),
            },
            json=_payload(str(uuid4()), f"rejected-{uuid4()}@example.com"),
        )
        assert rejected.status_code == HTTPStatus.FORBIDDEN
        self._assert_registration_logs(
            caplog.records,
            "registration-denied",
            HTTPStatus.FORBIDDEN,
            expect_session=False,
        )
        assert "spoofed@example.com" not in caplog.text
        assert await _registration_counts(session_maker) == after_first

        public = await public_client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(uuid4()), f"public-{uuid4()}@example.com"),
        )
        assert public.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
        assert await _registration_counts(session_maker) == after_first

    @pytest.mark.asyncio
    async def test_replay_without_owner_membership_returns_empty_organization(
        self,
        client: AsyncClient,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        identity_id = uuid4()
        user = User(email=f"ownerless-{identity_id}@example.com", name="Ownerless", kratos_identity_id=identity_id)
        session.add(user)
        await session.commit()
        before = await _registration_counts(session_maker)

        response = await client.post(
            REGISTRATION_URL,
            headers={"X-Kratos-Registration": REGISTRATION_TOKEN},
            json=_payload(str(identity_id), user.email),
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "status": "already_exists",
            "user_id": str(user.id),
            "organization_id": "",
        }
        assert await _registration_counts(session_maker) == before

    @staticmethod
    def _assert_registration_logs(
        records: list[logging.LogRecord],
        request_id: str,
        status_code: int,
        *,
        expect_session: bool = True,
    ) -> None:
        events = [
            record
            for record in records
            if record.name == "fastapi_template.core.logging"
            and record.getMessage() in {"request_started", "request_completed"}
        ]
        assert [record.getMessage() for record in events] == ["request_started", "request_completed"]
        started, completed = events
        for record in (started, completed):
            assert record.__dict__["request_id"] == request_id
            assert record.__dict__["method"] == "POST"
            assert record.__dict__["path"] == REGISTRATION_URL
        assert completed.__dict__["status_code"] == status_code
        assert "user_id" not in completed.__dict__
        assert "org_id" not in completed.__dict__
        session_events = [
            record
            for record in records
            if record.name == "fastapi_template.db.session"
            and record.getMessage() in {"session_created", "session_completed", "session_rollback"}
        ]
        assert bool(session_events) is expect_session
        for record in session_events:
            assert record.__dict__.get("user_id") is None
            assert record.__dict__.get("org_id") is None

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
            pytest.param([("Cookie", "operator-session=opaque-cookie")], id="operator-session-cookie-only"),
            pytest.param([("X-User-ID", str(uuid4()))], id="identity-only"),
            pytest.param([("X-Gateway-Policy", POLICY_TOKEN)], id="policy-only"),
            pytest.param([("X-Kratos-Registration", POLICY_TOKEN)], id="policy-token-not-registration-token"),
        ],
    )
    async def test_invalid_registration_credentials_do_not_provision_rows(
        self,
        client: AsyncClient,
        public_unprotected_client: AsyncClient,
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
        public = await public_unprotected_client.post(
            REGISTRATION_URL,
            headers=headers,
            json=_payload(str(identity_id), f"invalid-{identity_id}@example.com"),
        )
        assert public.status_code == HTTPStatus.NOT_FOUND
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
