"""Unit tests for the realtime module.

Tests cover:
- Pydantic event contracts (serialization, defaults, optional fields)
- Socket.IO server initialization and connect handler with JWT auth
- Event emission helpers
- Schema catalog endpoint (OpenAPI integration)
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine, Generator
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import jwt
import pytest
import socketio
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import fastapi_template.realtime.server as server_mod
from fastapi_template.api.realtime_schemas import get_realtime_event_catalog
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as app_settings
from fastapi_template.main import create_app
from fastapi_template.models.membership import MembershipRole
from fastapi_template.realtime.contracts import (
    TASK_COMPLETED,
    TASK_FAILED,
    TASK_PROGRESS,
    TASK_STATUS_CHANGED,
    TaskCompletedEvent,
    TaskFailedEvent,
    TaskProgressEvent,
    TaskStatusEvent,
)
from fastapi_template.realtime.events import emit_to_org
from fastapi_template.realtime.server import get_sio, init_sio

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services.gateway_policy import GatewayDecisionReason, GatewayPolicyDecision

# COPIER:PROFILE-ORY-END

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from fastapi_template.tests.conftest import GatewayTokenSigner

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_sio() -> Generator[None, None, None]:  # noqa: UP043
    """Reset Socket.IO module state between tests."""
    server_mod._sio = None
    server_mod._sio_app = None
    yield
    server_mod._sio = None
    server_mod._sio_app = None


@pytest.fixture(autouse=True)
def _configure_gateway_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_settings, "oathkeeper_jwks_url", "https://oathkeeper.example/jwks.json")
    monkeypatch.setattr(app_settings, "oathkeeper_issuer", "https://oathkeeper.example/")
    monkeypatch.setattr(app_settings, "oathkeeper_audience", "fastapi-template")


@pytest.fixture(autouse=True)
def _stub_revocation_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ordinary handler tests isolated from periodic database renewals."""

    class NoopWatcher:
        def __init__(self, *_args: object) -> None:
            pass

        async def watch(self, *_args: object) -> None:
            return None

        async def unwatch(self, _sid: str) -> None:
            return None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(server_mod, "SocketRevocationWatcher", NoopWatcher)


# COPIER:PROFILE-ORY-BEGIN
@pytest.fixture(autouse=True)
def _stub_gateway_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Ory handler tests isolated from database policy fixtures."""

    async def allow(*_args: object) -> GatewayPolicyDecision:
        return GatewayPolicyDecision(True, GatewayDecisionReason.ALLOWED, 1, 1, 0)

    monkeypatch.setattr(server_mod, "check_service_access", allow)


# COPIER:PROFILE-ORY-END


# ---------------------------------------------------------------------------
# Contract model tests
# ---------------------------------------------------------------------------


class TestTaskStatusEvent:
    """Tests for TaskStatusEvent serialization."""

    def test_task_status_event_serialization(self) -> None:
        """model_dump(mode='json') produces correct dict with UUID as string."""
        task_id = uuid4()
        tenant_id = uuid4()
        event = TaskStatusEvent(
            type=TASK_STATUS_CHANGED,
            task_id=task_id,
            task_name="process_document",
            status="running",
            total_steps=5,
            completed_steps=2,
            status_message="Processing page 2",
            tenant_id=tenant_id,
        )
        dumped = event.model_dump(mode="json")

        assert dumped["task_id"] == str(task_id)
        assert dumped["tenant_id"] == str(tenant_id)
        assert dumped["task_name"] == "process_document"
        assert dumped["status"] == "running"
        assert dumped["total_steps"] == 5
        assert dumped["completed_steps"] == 2
        assert dumped["status_message"] == "Processing page 2"
        assert dumped["error_detail"] is None
        assert dumped["type"] == TASK_STATUS_CHANGED


class TestTaskProgressEvent:
    """Tests for TaskProgressEvent defaults."""

    def test_task_progress_event_defaults(self) -> None:
        """Default values are set correctly for optional fields."""
        task_id = uuid4()
        event = TaskProgressEvent(type=TASK_PROGRESS, task_id=task_id, completed_steps=3)
        dumped = event.model_dump(mode="json")

        assert dumped["task_id"] == str(task_id)
        assert dumped["completed_steps"] == 3
        assert dumped["total_steps"] is None
        assert dumped["status_message"] is None
        assert dumped["type"] == TASK_PROGRESS


class TestTaskCompletedEvent:
    """Tests for TaskCompletedEvent field serialization."""

    def test_task_completed_event_fields(self) -> None:
        """All fields serialize correctly including optional result_url."""
        task_id = uuid4()
        tenant_id = uuid4()
        event = TaskCompletedEvent(
            type=TASK_COMPLETED,
            task_id=task_id,
            task_name="generate_report",
            result_url="https://storage.example.com/reports/abc.pdf",
            tenant_id=tenant_id,
        )
        dumped = event.model_dump(mode="json")

        assert dumped["task_id"] == str(task_id)
        assert dumped["task_name"] == "generate_report"
        assert dumped["result_url"] == "https://storage.example.com/reports/abc.pdf"
        assert dumped["tenant_id"] == str(tenant_id)
        assert dumped["type"] == TASK_COMPLETED


class TestTaskFailedEvent:
    """Tests for TaskFailedEvent optional error_detail."""

    def test_task_failed_event_optional_error(self) -> None:
        """error_detail is optional and defaults to None."""
        task_id = uuid4()
        tenant_id = uuid4()

        # Without error_detail
        event_no_error = TaskFailedEvent(
            type=TASK_FAILED,
            task_id=task_id,
            task_name="import_data",
            tenant_id=tenant_id,
        )
        assert event_no_error.error_detail is None
        dumped = event_no_error.model_dump(mode="json")
        assert dumped["error_detail"] is None
        assert dumped["type"] == TASK_FAILED

        # With error_detail
        event_with_error = TaskFailedEvent(
            type=TASK_FAILED,
            task_id=task_id,
            task_name="import_data",
            error_detail="Connection timeout after 30s",
            tenant_id=tenant_id,
        )
        assert event_with_error.error_detail == "Connection timeout after 30s"


class TestEventDiscriminatorRejectsMismatch:
    """Constructing an event with a mismatched `type` literal raises ValidationError."""

    def test_task_status_event_rejects_mismatch(self) -> None:
        with pytest.raises(ValidationError):
            TaskStatusEvent.model_validate(
                {
                    "type": "wrong_type",
                    "task_id": str(uuid4()),
                    "task_name": "process_document",
                    "status": "running",
                    "tenant_id": str(uuid4()),
                }
            )

    def test_task_progress_event_rejects_mismatch(self) -> None:
        with pytest.raises(ValidationError):
            TaskProgressEvent.model_validate(
                {
                    "type": "wrong_type",
                    "task_id": str(uuid4()),
                    "completed_steps": 1,
                }
            )

    def test_task_completed_event_rejects_mismatch(self) -> None:
        with pytest.raises(ValidationError):
            TaskCompletedEvent.model_validate(
                {
                    "type": "wrong_type",
                    "task_id": str(uuid4()),
                    "task_name": "generate_report",
                    "tenant_id": str(uuid4()),
                }
            )

    def test_task_failed_event_rejects_mismatch(self) -> None:
        with pytest.raises(ValidationError):
            TaskFailedEvent.model_validate(
                {
                    "type": "wrong_type",
                    "task_id": str(uuid4()),
                    "task_name": "import_data",
                    "tenant_id": str(uuid4()),
                }
            )


# ---------------------------------------------------------------------------
# Server tests
# ---------------------------------------------------------------------------


class TestInitSio:
    """Tests for init_sio() server creation."""

    @patch("fastapi_template.realtime.server.settings")
    def test_init_sio_creates_server(self, mock_settings: MagicMock) -> None:
        """init_sio() creates an AsyncServer and ASGIApp."""
        mock_settings.redis_url = None
        mock_settings.socketio_cors_origins = None
        mock_settings.cors_allowed_origins = ["http://localhost:3000"]

        sio, sio_app = init_sio()

        assert isinstance(sio, socketio.AsyncServer)
        assert isinstance(sio_app, socketio.ASGIApp)

    @patch("fastapi_template.realtime.server.socketio.AsyncRedisManager")
    @patch("fastapi_template.realtime.server.settings")
    def test_init_sio_with_redis_url(self, mock_settings: MagicMock, mock_redis_manager: MagicMock) -> None:
        """When redis_url is set, AsyncRedisManager is used."""
        mock_settings.redis_url = "redis://redis:6379/0"
        mock_settings.socketio_cors_origins = None
        mock_settings.cors_allowed_origins = ["http://localhost:3000"]
        mock_redis_manager.return_value = MagicMock()

        sio, _sio_app = init_sio()

        mock_redis_manager.assert_called_once_with("redis://redis:6379/0")
        assert isinstance(sio, socketio.AsyncServer)

    @patch("fastapi_template.realtime.server.socketio.AsyncRedisManager")
    def test_init_sio_uses_injected_redis_url_for_manager_and_redacted_event(
        self,
        mock_redis_manager: MagicMock,
        test_settings_factory: Callable[..., Settings],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        configuration = test_settings_factory(redis_url="redis://user:secret@redis.internal:6379/2")
        mock_redis_manager.return_value = MagicMock()

        with caplog.at_level(logging.INFO, logger="fastapi_template.realtime.server"):
            init_sio(configuration=configuration)

        mock_redis_manager.assert_called_once_with(configuration.redis_url)
        record = next(record for record in caplog.records if record.getMessage() == "socketio_redis_manager_enabled")
        assert record.__dict__["redis_url"] == "redis.internal:6379/2"
        assert "user:secret" not in str(record.__dict__["redis_url"])

    def test_init_sio_uses_injected_cors_origins(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        configuration = test_settings_factory(cors_allowed_origins_raw="https://injected.test")

        sio, _sio_app = init_sio(configuration=configuration)

        assert sio.eio.cors_allowed_origins == ["https://injected.test"]


class TestGetSio:
    """Tests for get_sio() accessor."""

    def test_get_sio_before_init_raises(self) -> None:
        """get_sio() raises RuntimeError when server is not initialized."""
        with pytest.raises(RuntimeError, match=r"Socket\.IO server not initialized"):
            get_sio()


# Handler signature matches fastapi_template.realtime.server's registered
# `connect` handler exactly (sid, environ, auth) -> bool | None, awaited via socketio.
_ConnectHandler = Callable[[str, dict[str, Any], dict[str, Any] | None], Coroutine[Any, Any, bool | None]]


class TestConnectHandler:
    """Tests for the Socket.IO connect handler with JWT auth."""

    @patch("fastapi_template.realtime.server.settings")
    def _init_sio_and_get_connect_handler(
        self,
        mock_settings: MagicMock,
        session_maker: object | None = None,
        configuration: Settings | None = None,
    ) -> tuple[socketio.AsyncServer, _ConnectHandler]:
        """Helper: init server and extract the connect handler."""
        mock_settings.redis_url = None
        mock_settings.socketio_cors_origins = None
        mock_settings.cors_allowed_origins = ["http://localhost:3000"]

        sio, _ = init_sio(cast(async_sessionmaker[AsyncSession] | None, session_maker), configuration)
        # The connect handler is registered on the sio instance's handlers
        connect_handler = sio.handlers["/"]["connect"]
        # A direct handler call has no live connection for the server to report.
        sio.manager.is_connected = MagicMock(return_value=True)
        return sio, connect_handler

    @pytest.mark.asyncio
    async def test_injected_settings_reject_global_only_gateway_trust(
        self,
        gateway_signer: GatewayTokenSigner,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """App auth dispatch follows injected trust even when singleton trusts the token."""
        configuration = test_settings_factory(
            auth_provider_type="none",
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        sio, _ = init_sio(configuration=configuration)
        handler = sio.handlers["/"]["connect"]
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()

        with patch(
            "fastapi_template.core.auth.verify_gateway_token",
            new_callable=AsyncMock,
        ) as verify_gateway_token:
            result = await handler(
                "injected-settings-sid",
                {"HTTP_AUTHORIZATION": f"Bearer {gateway_signer.sign()}"},
                {},
            )

        assert result is False
        verify_gateway_token.assert_not_awaited()
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_direct_token_is_verified_against_injected_trust(
        self,
        rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A payload token trusted only by the singleton is rejected by the app's verifier."""
        global_key, global_public_key = rsa_key_pair_factory()
        injected_key, injected_public_key = rsa_key_pair_factory()
        monkeypatch.setattr(app_settings, "auth_provider_type", "ory")
        monkeypatch.setattr(app_settings, "auth_provider_url", None)
        monkeypatch.setattr(app_settings, "auth_provider_issuer", "https://global.test/")
        monkeypatch.setattr(app_settings, "jwt_public_key", global_public_key)
        configuration = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer="https://injected.test/",
            jwt_public_key=injected_public_key,
        )
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        sio, _ = init_sio(cast(async_sessionmaker[AsyncSession], session_maker), configuration)
        handler = sio.handlers["/"]["connect"]
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        # A direct handler call has no live connection for the server to report.
        sio.manager.is_connected = MagicMock(return_value=True)

        def token(key: rsa.RSAPrivateKey, issuer: str) -> str:
            return jwt.encode(
                {
                    "sub": str(uuid4()),
                    "email": "provider@example.com",
                    "org_id": str(uuid4()),
                    "iss": issuer,
                },
                key,
                algorithm="RS256",
            )

        global_token = token(global_key, "https://global.test/")
        assert await handler("global-sid", {}, {"token": global_token}) is False
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()

        injected_token = token(injected_key, "https://injected.test/")
        with (
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_provider",
                new_callable=AsyncMock,
                return_value=uuid4(),
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
        ):
            assert await handler("injected-sid", {}, {"token": injected_token}) is True
        sio.save_session.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_gateway_token_is_verified_against_injected_issuer(
        self,
        gateway_signer: GatewayTokenSigner,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Both configurations trust a gateway, but only the injected issuer is accepted."""
        injected_issuer = "https://injected-gateway.test/"
        configuration = test_settings_factory(
            oathkeeper_jwks_url=gateway_signer.jwks_url,
            oathkeeper_issuer=injected_issuer,
            oathkeeper_audience=gateway_signer.audience,
        )
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        sio, _ = init_sio(cast(async_sessionmaker[AsyncSession], MagicMock(return_value=context)), configuration)
        handler = sio.handlers["/"]["connect"]
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        sio.manager.is_connected = MagicMock(return_value=True)
        selection = {"org_id": str(uuid4())}

        with (
            patch(
                "fastapi_template.core.auth.get_jwks_cached",
                new_callable=AsyncMock,
                return_value=gateway_signer.public_jwks,
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
                return_value=uuid4(),
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
        ):
            global_token = gateway_signer.sign()
            assert await handler("global-sid", {"HTTP_AUTHORIZATION": f"Bearer {global_token}"}, selection) is False
            sio.enter_room.assert_not_awaited()
            sio.save_session.assert_not_awaited()

            injected_token = gateway_signer.sign(claims={"iss": injected_issuer})
            assert await handler("injected-sid", {"HTTP_AUTHORIZATION": f"Bearer {injected_token}"}, selection) is True
        sio.save_session.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_without_auth_rejected(self) -> None:
        """Connection with auth=None is rejected."""
        _sio, handler = self._init_sio_and_get_connect_handler()
        result = await handler("test-sid", {}, None)
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_without_token_rejected(self) -> None:
        """Connection with auth={} (no 'token' key) is rejected."""
        _sio, handler = self._init_sio_and_get_connect_handler()
        result = await handler("test-sid", {}, {})
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_with_invalid_token_rejected(self) -> None:
        """Connection with invalid JWT token is rejected."""
        _sio, handler = self._init_sio_and_get_connect_handler()

        with patch(
            "fastapi_template.core.auth.verify_token",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = await handler("test-sid", {}, {"token": "bad-token"})
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_with_valid_mapped_token_is_accepted(
        self, test_settings_factory: Callable[..., Settings]
    ) -> None:
        """Connection with valid JWT token is accepted and enters org room."""
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer="https://direct.test/")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=session_maker,
            configuration=configuration,
        )

        org_id = str(uuid4())
        user_id = str(uuid4())
        claims = {
            "sub": "opaque-subject",
            "iss": "https://direct.test/",
            "email": "user@example.com",
            "org_id": org_id,
        }

        with (
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_provider",
                new_callable=AsyncMock,
                return_value=UUID(user_id),
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
        ):
            # Mock enter_room and save_session since they require actual sio internals
            sio.enter_room = AsyncMock()
            sio.save_session = AsyncMock()
            result = await handler("test-sid", {}, {"token": "valid-token"})

        assert result is True
        # Verify enter_room was called with the correct org room
        sio.enter_room.assert_called_once_with("test-sid", f"org:{org_id}")
        # Verify session was saved with correct data
        sio.save_session.assert_called_once_with(
            "test-sid",
            {"user_id": user_id, "subject": "opaque-subject", "issuer": "https://direct.test/", "org_id": org_id},
        )

    @pytest.mark.asyncio
    async def test_gateway_header_wins_and_authorizes_explicit_selection(
        self,
        caplog: pytest.LogCaptureFixture,
        gateway_signer: GatewayTokenSigner,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        caplog.set_level(logging.INFO)
        app_user_id = uuid4()
        subject = uuid4()
        selected_org_id = uuid4()
        session = MagicMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        configuration = test_settings_factory(
            oathkeeper_jwks_url=gateway_signer.jwks_url,
            oathkeeper_issuer=gateway_signer.issuer,
            oathkeeper_audience=gateway_signer.audience,
        )
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=session_maker,
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value={
                    "sub": str(subject),
                    "email": "user@example.com",
                    "iss": gateway_signer.issuer,
                    "org_id": str(uuid4()),
                },
            ) as gateway_verify,
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock) as direct_verify,
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
                return_value=app_user_id,
            ) as resolve_identity,
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ) as authorize,
        ):
            result = await handler(
                "gateway-sid",
                {"HTTP_AUTHORIZATION": "Bearer gateway-token"},
                {"token": "direct-token", "org_id": str(selected_org_id)},
            )

        assert result is True
        gateway_verify.assert_awaited_once_with("gateway-token", configuration)
        direct_verify.assert_not_awaited()
        resolve_identity.assert_awaited_once_with(session, str(subject), gateway_signer.issuer)
        authorize.assert_awaited_once_with(session, app_user_id, selected_org_id)
        sio.enter_room.assert_awaited_once_with("gateway-sid", f"org:{selected_org_id}")
        sio.save_session.assert_awaited_once_with(
            "gateway-sid",
            {
                "user_id": str(app_user_id),
                "subject": str(subject),
                "issuer": gateway_signer.issuer,
                "org_id": str(selected_org_id),
            },
        )
        assert any(
            record.message == "socketio_connected"
            and getattr(record, "auth_source", None) == "gateway"
            and getattr(record, "user_id", None) == str(app_user_id)
            and getattr(record, "org_id", None) == str(selected_org_id)
            and not hasattr(record, "subject")
            for record in caplog.records
        )

    # COPIER:PROFILE-ORY-BEGIN
    @pytest.mark.asyncio
    async def test_gateway_policy_denial_has_no_socket_side_effects(
        self,
        gateway_signer: GatewayTokenSigner,
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app_user_id = uuid4()
        subject_id = uuid4()
        org_id = uuid4()
        session = MagicMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        configuration = test_settings_factory(
            oathkeeper_jwks_url=gateway_signer.jwks_url,
            oathkeeper_issuer=gateway_signer.issuer,
            oathkeeper_audience=gateway_signer.audience,
        )
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=MagicMock(return_value=context),
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        watcher = server_mod.get_revocation_watcher(sio)
        assert watcher is not None
        watch = AsyncMock()
        monkeypatch.setattr(watcher, "watch", watch)

        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value={"sub": str(subject_id), "iss": gateway_signer.issuer},
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
                return_value=app_user_id,
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
            patch(
                "fastapi_template.realtime.server.check_service_access",
                new_callable=AsyncMock,
                return_value=GatewayPolicyDecision(False, GatewayDecisionReason.EXPLICIT_DENY, 3, 2, 1),
            ) as check_policy,
        ):
            result = await handler(
                "denied-sid",
                {"HTTP_AUTHORIZATION": "Bearer gateway-token"},
                {"org_id": str(org_id)},
            )

        assert result is False
        check_policy.assert_awaited_once_with(session, configuration, subject_id, "api")
        watch.assert_not_awaited()
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()

    # COPIER:PROFILE-ORY-END

    @pytest.mark.asyncio
    async def test_gateway_rejection_has_no_membership_or_socket_side_effects(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        session_maker = MagicMock()
        sio, handler = self._init_sio_and_get_connect_handler(session_maker=session_maker)
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        invalid_auth = {"HTTP_AUTHORIZATION": "Basic invalid"}

        with (
            patch("fastapi_template.core.auth.verify_gateway_token", new_callable=AsyncMock) as gateway_verify,
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock) as direct_verify,
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
            ) as resolve_identity,
        ):
            result = await handler("gateway-sid", invalid_auth, {"token": "valid-direct-token"})

        assert result is False
        gateway_verify.assert_not_awaited()
        direct_verify.assert_not_awaited()
        resolve_identity.assert_not_awaited()
        session_maker.assert_not_called()
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()
        rejected = [record for record in caplog.records if record.message == "socketio_connect_rejected"]
        assert len(rejected) == 1
        assert getattr(rejected[0], "reason", None) == "invalid_authorization"

    @pytest.mark.asyncio
    async def test_duplicate_gateway_headers_are_rejected_before_verification(self) -> None:
        session_maker = MagicMock()
        sio, handler = self._init_sio_and_get_connect_handler(session_maker=session_maker)
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        environ = {
            "asgi.scope": {
                "headers": [
                    (b"authorization", b"Bearer first-token"),
                    (b"authorization", b"Bearer second-token"),
                ]
            }
        }
        with (
            patch("fastapi_template.core.auth.verify_gateway_token", new_callable=AsyncMock) as gateway_verify,
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock) as direct_verify,
        ):
            result = await handler("gateway-sid", environ, {"token": "direct-token", "org_id": str(uuid4())})
        assert result is False
        gateway_verify.assert_not_awaited()
        direct_verify.assert_not_awaited()
        session_maker.assert_not_called()
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_gateway_bearer_is_rejected_before_verification(self) -> None:
        _sio, handler = self._init_sio_and_get_connect_handler()
        with (
            patch("fastapi_template.core.auth.verify_gateway_token", new_callable=AsyncMock) as gateway_verify,
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock) as direct_verify,
        ):
            result = await handler("gateway-sid", {"HTTP_AUTHORIZATION": "Bearer "}, {"token": "direct-token"})
        assert result is False
        gateway_verify.assert_not_awaited()
        direct_verify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gateway_header_failure_cannot_fall_back_to_valid_payload_token(self) -> None:
        _sio, handler = self._init_sio_and_get_connect_handler()
        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value=None,
            ) as gateway_verify,
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock) as direct_verify,
        ):
            result = await handler(
                "gateway-sid",
                {"HTTP_AUTHORIZATION": "Bearer invalid-gateway-token"},
                {"token": "valid-direct-token", "org_id": str(uuid4())},
            )
        assert result is False
        gateway_verify.assert_awaited_once_with("invalid-gateway-token")
        direct_verify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gateway_selector_validation_fails_before_database_access(self) -> None:
        session_maker = MagicMock()
        _sio, handler = self._init_sio_and_get_connect_handler(session_maker=session_maker)
        invalid_selectors: list[dict[str, Any] | None] = [None, {}, {"org_id": ""}, {"org_id": []}, {"org_id": "bad"}]
        with patch(
            "fastapi_template.core.auth.verify_gateway_token",
            new_callable=AsyncMock,
            return_value={"sub": str(uuid4()), "email": "user@example.com"},
        ) as gateway_verify:
            for selector in invalid_selectors:
                assert await handler("gateway-sid", {"HTTP_AUTHORIZATION": "Bearer gateway-token"}, selector) is False
        assert gateway_verify.await_count == len(invalid_selectors)
        session_maker.assert_not_called()

    @pytest.mark.asyncio
    async def test_gateway_unknown_identity_and_database_error_have_distinct_reasons(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        subject = uuid4()
        org_id = uuid4()
        session = MagicMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        sio, handler = self._init_sio_and_get_connect_handler(session_maker=session_maker)
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()

        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value={"sub": str(subject), "email": "user@example.com"},
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
                return_value=None,
            ) as identity_lookup,
        ):
            result = await handler(
                "unknown-sid",
                {"HTTP_AUTHORIZATION": "Bearer token"},
                {"org_id": str(org_id)},
            )
            assert result is False
        identity_lookup.assert_awaited_once()
        context.__aexit__.assert_awaited_once()

        broken_context = MagicMock()
        broken_context.__aenter__ = AsyncMock(side_effect=RuntimeError("db connection refused"))
        broken_context.__aexit__ = AsyncMock(return_value=None)
        broken_factory = MagicMock(return_value=broken_context)
        _sio_again, broken_handler = self._init_sio_and_get_connect_handler(session_maker=broken_factory)
        with patch(
            "fastapi_template.core.auth.verify_gateway_token",
            new_callable=AsyncMock,
            return_value={"sub": str(subject), "email": "user@example.com"},
        ):
            assert (
                await broken_handler(
                    "database-sid",
                    {"HTTP_AUTHORIZATION": "Bearer token"},
                    {"org_id": str(org_id)},
                )
                is False
            )
        reasons = [
            getattr(record, "reason", None)
            for record in caplog.records
            if record.message == "socketio_connect_rejected"
        ]
        assert "unknown_identity" in reasons
        assert "database_error" in reasons
        assert "db connection refused" not in str(caplog.records)

    @pytest.mark.asyncio
    async def test_gateway_missing_membership_closes_session_without_joining_room(self) -> None:
        subject = uuid4()
        user_id = uuid4()
        org_id = uuid4()
        session = MagicMock()
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        sio, handler = self._init_sio_and_get_connect_handler(session_maker=session_maker)
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()

        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value={"sub": str(subject), "email": "user@example.com"},
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_kratos",
                new_callable=AsyncMock,
                return_value=user_id,
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await handler(
                "gateway-sid",
                {"HTTP_AUTHORIZATION": "Bearer gateway-token"},
                {"org_id": str(org_id)},
            )

        assert result is False
        context.__aexit__.assert_awaited_once()
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_direct_token_without_org_keeps_session_without_room(
        self,
        caplog: pytest.LogCaptureFixture,
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caplog.set_level(logging.INFO)
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer="https://direct.test/")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        claims = {"sub": "opaque-subject", "iss": "https://direct.test/", "email": "user@example.com"}
        app_user_id = uuid4()

        class RecordingWatcher:
            def __init__(self, *_args: object) -> None:
                self.watched: list[tuple[str, object]] = []
                self.unwatched: list[str] = []

            async def watch(self, sid: str, snapshot: object) -> None:
                self.watched.append((sid, snapshot))

            async def unwatch(self, sid: str) -> None:
                self.unwatched.append(sid)

            async def close(self) -> None:
                return None

        monkeypatch.setattr(server_mod, "SocketRevocationWatcher", RecordingWatcher)
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=session_maker,
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        with (
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_provider",
                new_callable=AsyncMock,
                return_value=app_user_id,
            ),
        ):
            result = await handler("direct-sid", {}, {"token": "direct-token", "org_id": str(uuid4())})

        assert result is True
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_awaited_once_with(
            "direct-sid",
            {
                "user_id": str(app_user_id),
                "subject": claims["sub"],
                "issuer": claims["iss"],
                "org_id": None,
            },
        )
        direct_event = next(record for record in caplog.records if record.message == "socketio_connected")
        assert getattr(direct_event, "org_id", None) is None
        assert not hasattr(direct_event, "room")
        watcher = cast(RecordingWatcher, server_mod.get_revocation_watcher(sio))
        assert len(watcher.watched) == 1
        assert watcher.watched[0][0] == "direct-sid"
        disconnect_handler = sio.handlers["/"]["disconnect"]
        await disconnect_handler("direct-sid")
        assert watcher.unwatched == ["direct-sid"]

    @pytest.mark.asyncio
    async def test_direct_failed_watcher_registration_unwinds_room(
        self,
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer="https://direct.test/")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        app_user_id = uuid4()
        organization_id = uuid4()

        class FailingWatcher:
            def __init__(self, *_args: object) -> None:
                self.unwatched: list[str] = []

            async def watch(self, _sid: str, _snapshot: object) -> None:
                message = "registration refused"
                raise RuntimeError(message)

            async def unwatch(self, sid: str) -> None:
                self.unwatched.append(sid)

            async def close(self) -> None:
                return None

        monkeypatch.setattr(server_mod, "SocketRevocationWatcher", FailingWatcher)
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=MagicMock(return_value=context),
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.leave_room = AsyncMock()
        sio.save_session = AsyncMock()
        claims = {
            "sub": "opaque-subject",
            "iss": "https://direct.test/",
            "email": "user@example.com",
            "org_id": str(organization_id),
        }
        with (
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_provider",
                new_callable=AsyncMock,
                return_value=app_user_id,
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
        ):
            result = await handler("direct-failed-sid", {}, {"token": "direct-token"})

        assert result is False
        sio.enter_room.assert_awaited_once_with("direct-failed-sid", f"org:{organization_id}")
        sio.leave_room.assert_awaited_once_with("direct-failed-sid", f"org:{organization_id}")
        sio.save_session.assert_awaited_once()
        watcher = cast(FailingWatcher, server_mod.get_revocation_watcher(sio))
        assert watcher.unwatched == ["direct-failed-sid"]

    @pytest.mark.asyncio
    async def test_direct_disconnect_during_watcher_registration_unwinds_admission(
        self,
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer="https://direct.test/")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        app_user_id = uuid4()
        organization_id = uuid4()

        class RecordingWatcher:
            def __init__(self, *_args: object) -> None:
                self.watched: list[str] = []
                self.unwatched: list[str] = []

            async def watch(self, sid: str, _snapshot: object) -> None:
                self.watched.append(sid)

            async def unwatch(self, sid: str) -> None:
                self.unwatched.append(sid)

            async def close(self) -> None:
                return None

        monkeypatch.setattr(server_mod, "SocketRevocationWatcher", RecordingWatcher)
        sio, handler = self._init_sio_and_get_connect_handler(
            session_maker=MagicMock(return_value=context),
            configuration=configuration,
        )
        sio.manager.is_connected = MagicMock(side_effect=[True, False])
        sio.enter_room = AsyncMock()
        sio.leave_room = AsyncMock()
        sio.save_session = AsyncMock()
        claims = {
            "sub": "opaque-subject",
            "iss": "https://direct.test/",
            "email": "user@example.com",
            "org_id": str(organization_id),
        }
        with (
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.resolve_provider",
                new_callable=AsyncMock,
                return_value=app_user_id,
            ),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                new_callable=AsyncMock,
                return_value=MembershipRole.MEMBER,
            ),
        ):
            result = await handler("direct-race-sid", {}, {"token": "direct-token"})

        assert result is False
        sio.enter_room.assert_awaited_once_with("direct-race-sid", f"org:{organization_id}")
        sio.leave_room.assert_awaited_once_with("direct-race-sid", f"org:{organization_id}")
        sio.save_session.assert_awaited_once()
        watcher = cast(RecordingWatcher, server_mod.get_revocation_watcher(sio))
        assert watcher.watched == ["direct-race-sid"]
        assert watcher.unwatched == ["direct-race-sid"]


# ---------------------------------------------------------------------------
# Connect-attempt logging tests
# ---------------------------------------------------------------------------

_BEARER_SECRET = "secret-bearer-token-value"
_PAYLOAD_SECRET = "secret-payload-token-value"
_COOKIE_SECRET = "ory_session=secret-cookie-value"
_RAW_AUTH_SECRET = "secret-raw-auth-value"
_EXCEPTION_SECRET = "secret database exception text"
_SECRETS = (_BEARER_SECRET, _PAYLOAD_SECRET, _COOKIE_SECRET, _RAW_AUTH_SECRET, _EXCEPTION_SECRET)

_SUBJECT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_APP_USER_ID = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
_ORG_ID = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")

_STANDARD_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
_TERMINAL_EVENTS = {"socketio_connected", "socketio_connect_rejected"}


@dataclass(frozen=True)
class _Attempt:
    """One connect attempt and the terminal record it must produce."""

    level: int
    fields: dict[str, str]
    header: str | None = f"Bearer {_BEARER_SECRET}"
    auth: dict[str, Any] | None = field(default_factory=lambda: {"org_id": str(_ORG_ID)})
    event: str = "socketio_connect_rejected"
    verified: bool = True
    identity: str = "mapped"
    member: bool = True
    queries: bool = False


def _gateway_fields(reason: str | None, **known: str) -> dict[str, str]:
    fields = {"sid": "log-sid", "auth_source": "gateway", **known}
    if reason is not None:
        fields["reason"] = reason
    return fields


_SELECTED = {"org_id": str(_ORG_ID)}
_RESOLVED = {**_SELECTED, "user_id": str(_APP_USER_ID)}

_ATTEMPTS = {
    "gateway-accepted": _Attempt(
        logging.INFO,
        _gateway_fields(None, **_RESOLVED, room=f"org:{_ORG_ID}"),
        event="socketio_connected",
        auth={"org_id": str(_ORG_ID), "token": _PAYLOAD_SECRET, "note": _RAW_AUTH_SECRET},
        queries=True,
    ),
    "invalid-authorization": _Attempt(
        logging.WARNING,
        _gateway_fields("invalid_authorization"),
        header=f"Basic {_BEARER_SECRET}",
    ),
    "invalid-token": _Attempt(
        logging.WARNING,
        _gateway_fields("invalid_token"),
        auth={"org_id": str(_ORG_ID), "token": _PAYLOAD_SECRET},
        verified=False,
    ),
    "missing-org-id": _Attempt(
        logging.WARNING,
        _gateway_fields("missing_org_id"),
        auth={"token": _PAYLOAD_SECRET, "note": _RAW_AUTH_SECRET},
    ),
    "invalid-org-id": _Attempt(
        logging.WARNING,
        _gateway_fields("invalid_org_id"),
        auth={"org_id": _RAW_AUTH_SECRET},
    ),
    "unknown-identity": _Attempt(
        logging.WARNING,
        _gateway_fields("unknown_identity", **_SELECTED),
        identity="unknown",
        queries=True,
    ),
    "not-member": _Attempt(
        logging.WARNING,
        _gateway_fields("not_member", **_RESOLVED),
        member=False,
        queries=True,
    ),
    "database-error": _Attempt(
        logging.ERROR,
        _gateway_fields("database_error", **_SELECTED),
        identity="error",
        queries=True,
    ),
    "membership-database-error": _Attempt(
        logging.ERROR,
        _gateway_fields("database_error", **_RESOLVED),
        identity="membership-error",
        queries=True,
    ),
    "direct-accepted": _Attempt(
        logging.INFO,
        {
            "sid": "log-sid",
            "auth_source": "ory",
            "user_id": str(_APP_USER_ID),
            "org_id": str(_ORG_ID),
            "room": f"org:{_ORG_ID}",
        },
        header=None,
        auth={"token": _PAYLOAD_SECRET, "note": _RAW_AUTH_SECRET},
        event="socketio_connected",
        queries=True,
    ),
    "direct-database-error": _Attempt(
        logging.ERROR,
        {"sid": "log-sid", "auth_source": "ory", "org_id": str(_ORG_ID), "reason": "database_error"},
        header=None,
        auth={"token": _PAYLOAD_SECRET, "note": _RAW_AUTH_SECRET},
        identity="error",
        queries=True,
    ),
    "direct-membership-database-error": _Attempt(
        logging.ERROR,
        {
            "sid": "log-sid",
            "auth_source": "ory",
            "user_id": str(_APP_USER_ID),
            "org_id": str(_ORG_ID),
            "reason": "database_error",
        },
        header=None,
        auth={"token": _PAYLOAD_SECRET, "note": _RAW_AUTH_SECRET},
        identity="membership-error",
        queries=True,
    ),
    "direct-no-auth": _Attempt(
        logging.WARNING,
        {"sid": "log-sid", "reason": "no_auth"},
        header=None,
        auth=None,
    ),
    "direct-no-token": _Attempt(
        logging.WARNING,
        {"sid": "log-sid", "reason": "no_token"},
        header=None,
        auth={"note": _RAW_AUTH_SECRET},
    ),
    "direct-invalid-token": _Attempt(
        logging.WARNING,
        {"sid": "log-sid", "reason": "invalid_token"},
        header=None,
        auth={"token": _PAYLOAD_SECRET},
        verified=False,
    ),
}


def _assert_no_secrets(records: list[logging.LogRecord]) -> None:
    for record in records:
        rendered = " ".join(str(value) for value in record.__dict__.values())
        for secret in _SECRETS:
            assert secret not in rendered, f"{record.message} leaked {secret!r}"


def _assert_refusal_left_no_state(sio: socketio.AsyncServer, terminal: logging.LogRecord) -> None:
    """A refused attempt saves no session, joins no room and attaches no traceback."""
    assert terminal.exc_info is None
    if terminal.message == "socketio_connect_rejected":
        cast(AsyncMock, sio.save_session).assert_not_awaited()
        cast(AsyncMock, sio.enter_room).assert_not_awaited()


class TestConnectLogging:
    """Structured records emitted by the production connect handler."""

    @pytest.mark.parametrize("name", list(_ATTEMPTS))
    @pytest.mark.asyncio
    async def test_attempt_emits_one_sanitized_terminal_record(
        self,
        name: str,
        caplog: pytest.LogCaptureFixture,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        attempt = _ATTEMPTS[name]
        caplog.set_level(logging.DEBUG, logger="fastapi_template")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock())
        context.__aexit__ = AsyncMock(return_value=None)
        session_maker = MagicMock(return_value=context)
        configuration = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer="https://provider.test/",
            oathkeeper_jwks_url=app_settings.oathkeeper_jwks_url,
            oathkeeper_issuer=app_settings.oathkeeper_issuer,
            oathkeeper_audience=app_settings.oathkeeper_audience,
        )
        sio, handler = TestConnectHandler()._init_sio_and_get_connect_handler(
            session_maker=session_maker,
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        environ = {"HTTP_COOKIE": _COOKIE_SECRET}
        if attempt.header is not None:
            environ["HTTP_AUTHORIZATION"] = attempt.header
        kratos_lookup = AsyncMock(return_value=_APP_USER_ID)
        provider_lookup = AsyncMock(return_value=_APP_USER_ID)
        membership_lookup = AsyncMock(return_value=MembershipRole.MEMBER if attempt.member else None)
        if attempt.identity == "unknown":
            kratos_lookup.return_value = None
            provider_lookup.return_value = None
        elif attempt.identity == "error":
            kratos_lookup.side_effect = RuntimeError(_EXCEPTION_SECRET)
            provider_lookup.side_effect = RuntimeError(_EXCEPTION_SECRET)
        elif attempt.identity == "membership-error":
            membership_lookup.side_effect = RuntimeError(_EXCEPTION_SECRET)

        with (
            patch(
                "fastapi_template.core.auth.verify_gateway_token",
                new_callable=AsyncMock,
                return_value={"sub": str(_SUBJECT), "email": "user@example.com"} if attempt.verified else None,
            ),
            patch(
                "fastapi_template.core.auth.verify_token",
                new_callable=AsyncMock,
                return_value={
                    "sub": "opaque-provider-subject",
                    "iss": "https://provider.test/",
                    "email": "user@example.com",
                    "org_id": str(_ORG_ID),
                }
                if attempt.verified
                else None,
            ),
            patch("fastapi_template.realtime.server.IdentityResolver.resolve_kratos", kratos_lookup),
            patch("fastapi_template.realtime.server.IdentityResolver.resolve_provider", provider_lookup),
            patch(
                "fastapi_template.realtime.server.IdentityResolver.membership_role",
                membership_lookup,
            ),
            patch(
                "fastapi_template.services.membership_service.create_membership", new_callable=AsyncMock
            ) as create_membership,
        ):
            accepted = await handler("log-sid", environ, attempt.auth)

        assert accepted is (attempt.event == "socketio_connected")
        terminal = [record for record in caplog.records if record.message in _TERMINAL_EVENTS]
        assert [(record.message, record.levelno) for record in terminal] == [(attempt.event, attempt.level)]
        fields = {key: value for key, value in terminal[0].__dict__.items() if key not in _STANDARD_RECORD_FIELDS}
        assert fields == attempt.fields
        _assert_no_secrets(caplog.records)
        _assert_refusal_left_no_state(sio, terminal[0])
        create_membership.assert_not_awaited()
        if not attempt.queries:
            session_maker.assert_not_called()
            kratos_lookup.assert_not_awaited()
            provider_lookup.assert_not_awaited()
            membership_lookup.assert_not_awaited()

        selections = [record for record in caplog.records if record.message == "organization_selected"]
        if name == "gateway-accepted":
            assert [(record.levelno, record.__dict__["source"]) for record in selections] == [
                (logging.DEBUG, "socketio.auth.org_id")
            ]
            assert selections[0].__dict__["user_id"] == str(_APP_USER_ID)
            assert selections[0].__dict__["organization_id"] == str(_ORG_ID)
        elif name == "direct-accepted":
            assert [(record.levelno, record.__dict__["source"]) for record in selections] == [
                (logging.DEBUG, "direct-token")
            ]
            assert selections[0].__dict__["user_id"] == str(_APP_USER_ID)
            assert selections[0].__dict__["organization_id"] == str(_ORG_ID)
        else:
            assert selections == []

    @pytest.mark.asyncio
    async def test_direct_connect_without_a_session_maker_is_refused(
        self,
        caplog: pytest.LogCaptureFixture,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="fastapi_template")
        configuration = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer="https://provider.test/",
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        sio, handler = TestConnectHandler()._init_sio_and_get_connect_handler(
            session_maker=None,
            configuration=configuration,
        )
        sio.enter_room = AsyncMock()
        sio.save_session = AsyncMock()
        claims = {"sub": "opaque-provider-subject", "iss": "https://provider.test/", "org_id": str(_ORG_ID)}

        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            accepted = await handler("log-sid", {}, {"token": _PAYLOAD_SECRET})

        assert accepted is False
        sio.enter_room.assert_not_awaited()
        sio.save_session.assert_not_awaited()
        terminal = [record for record in caplog.records if record.message in _TERMINAL_EVENTS]
        assert [(record.message, record.levelno) for record in terminal] == [
            ("socketio_connect_rejected", logging.ERROR)
        ]
        fields = {key: value for key, value in terminal[0].__dict__.items() if key not in _STANDARD_RECORD_FIELDS}
        assert fields == {"sid": "log-sid", "auth_source": "ory", "org_id": str(_ORG_ID), "reason": "database_error"}
        _assert_no_secrets(caplog.records)

    @pytest.mark.asyncio
    async def test_rejected_gateway_token_is_not_logged_by_the_real_verifier(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="fastapi_template")
        monkeypatch.setattr(app_settings, "oathkeeper_jwks_url", "https://oathkeeper.test/jwks.json")
        monkeypatch.setattr(app_settings, "oathkeeper_issuer", "https://oathkeeper.test/")
        monkeypatch.setattr(app_settings, "oathkeeper_audience", "fastapi-template-test")
        session_maker = MagicMock()
        _sio, handler = TestConnectHandler()._init_sio_and_get_connect_handler(session_maker=session_maker)

        accepted = await handler(
            "log-sid",
            {"HTTP_AUTHORIZATION": f"Bearer {_BEARER_SECRET}", "HTTP_COOKIE": _COOKIE_SECRET},
            {"org_id": str(_ORG_ID), "token": _PAYLOAD_SECRET},
        )

        assert accepted is False
        session_maker.assert_not_called()
        assert [
            (record.message, record.levelno, record.__dict__["reason"])
            for record in caplog.records
            if record.message in {"gateway_token_rejected", "socketio_connect_rejected"}
        ] == [
            ("gateway_token_rejected", logging.WARNING, "malformed_token"),
            ("socketio_connect_rejected", logging.WARNING, "invalid_token"),
        ]
        _assert_no_secrets(caplog.records)


# ---------------------------------------------------------------------------
# Events tests
# ---------------------------------------------------------------------------


class TestEmitToOrg:
    """Tests for emit_to_org() helper."""

    @pytest.mark.asyncio
    async def test_emit_to_org_calls_sio_emit(self) -> None:
        """emit_to_org() calls sio.emit with correct room and serialized payload."""
        org_id = uuid4()
        task_id = uuid4()
        event_data = TaskStatusEvent(
            type=TASK_STATUS_CHANGED,
            task_id=task_id,
            task_name="test_task",
            status="running",
            tenant_id=org_id,
        )

        mock_sio = AsyncMock()
        with patch("fastapi_template.realtime.events.get_sio", return_value=mock_sio):
            await emit_to_org(org_id, "task_status_changed", event_data)

        expected_payload = event_data.model_dump(mode="json")
        mock_sio.emit.assert_called_once_with(
            "task_status_changed",
            expected_payload,
            room=f"org:{org_id}",
        )

    @pytest.mark.asyncio
    async def test_emit_to_org_handles_exception(self) -> None:
        """emit_to_org() swallows exceptions from sio.emit without propagating."""
        org_id = uuid4()
        task_id = uuid4()
        event_data = TaskStatusEvent(
            type=TASK_STATUS_CHANGED,
            task_id=task_id,
            task_name="test_task",
            status="failed",
            tenant_id=org_id,
        )

        mock_sio = AsyncMock()
        mock_sio.emit.side_effect = ConnectionError("Redis connection lost")
        with patch("fastapi_template.realtime.events.get_sio", return_value=mock_sio):
            # Should not raise
            await emit_to_org(org_id, "task_status_changed", event_data)

    @pytest.mark.asyncio
    async def test_emit_to_org_payload_validates_against_schema(self) -> None:
        """The emitted payload round-trips through the Pydantic model, including `type`."""
        org_id = uuid4()
        task_id = uuid4()
        event_data = TaskProgressEvent(type=TASK_PROGRESS, task_id=task_id, completed_steps=3)

        mock_sio = AsyncMock()
        with patch("fastapi_template.realtime.events.get_sio", return_value=mock_sio):
            await emit_to_org(org_id, TASK_PROGRESS, event_data)

        emitted_payload = mock_sio.emit.call_args.args[1]
        assert emitted_payload["type"] == TASK_PROGRESS
        assert TaskProgressEvent.model_validate(emitted_payload) == event_data


# ---------------------------------------------------------------------------
# Schema endpoint tests
# ---------------------------------------------------------------------------


class TestRealtimeSchemaEndpoint:
    """Tests for the /realtime/events schema catalog endpoint."""

    @pytest.mark.asyncio
    async def test_realtime_events_endpoint_raises_not_implemented(self) -> None:
        """The endpoint handler raises NotImplementedError (schema-only endpoint)."""
        with pytest.raises(NotImplementedError, match="OpenAPI schema generation only"):
            await get_realtime_event_catalog()

    @pytest.mark.asyncio
    async def test_realtime_schema_in_openapi(self, test_settings_factory: Callable[..., Settings]) -> None:
        """OpenAPI spec includes TaskStatusEvent and related schemas."""
        app = create_app(test_settings_factory())
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/openapi.json")

        assert response.status_code == HTTPStatus.OK
        openapi = response.json()
        schemas = openapi["components"]["schemas"]

        assert "TaskStatusEvent" in schemas
        assert "TaskProgressEvent" in schemas
        assert "TaskCompletedEvent" in schemas
        assert "TaskFailedEvent" in schemas
        assert "RealtimeEventCatalogResponse" in schemas

        assert schemas["TaskStatusEvent"]["properties"]["type"]["const"] == TASK_STATUS_CHANGED
        assert schemas["TaskProgressEvent"]["properties"]["type"]["const"] == TASK_PROGRESS
        assert schemas["TaskCompletedEvent"]["properties"]["type"]["const"] == TASK_COMPLETED
        assert schemas["TaskFailedEvent"]["properties"]["type"]["const"] == TASK_FAILED
        assert "type" in schemas["TaskStatusEvent"]["required"]
        assert "type" in schemas["TaskProgressEvent"]["required"]
        assert "type" in schemas["TaskCompletedEvent"]["required"]
        assert "type" in schemas["TaskFailedEvent"]["required"]
