"""End-to-end integration test for Socket.IO real-time event delivery.

Validates the full round-trip:
  Write-only emitter (simulating worker)
    → AsyncRedisManager (Redis pub/sub)
      → Full AsyncServer (simulating FastAPI)
        → Connected AsyncClient (simulating browser/mobile)

Requires Docker Redis (started by tests/docker-compose.yml).
"""

from __future__ import annotations

import asyncio
import socket as stdlib_socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import socketio
import uvicorn
from fastapi import FastAPI
from socketio.exceptions import ConnectionError as SocketIOConnectionError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp

from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.realtime import server as realtime_server
from fastapi_template.realtime.contracts import (
    TASK_COMPLETED,
    TASK_FAILED,
    TASK_STATUS_CHANGED,
    TaskCompletedEvent,
    TaskFailedEvent,
    TaskStatusEvent,
)
from fastapi_template.services.user_service import get_user_by_kratos_identity_id

if TYPE_CHECKING:
    from fastapi_template.tests.conftest import GatewayTokenSigner, MockHTTPClientFactory

# Fixed event ID; organization room IDs are per-test to isolate xdist workers.
TASK_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
TASK_ID_UUID = UUID(TASK_ID)

# Seconds to wait for events
EVENT_TIMEOUT = 5.0
# Short wait to confirm events do NOT arrive
NO_EVENT_WAIT = 0.5


def _find_free_port() -> int:
    """Find a free TCP port on localhost."""
    with stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _build_server_app(redis_url: str) -> tuple[socketio.ASGIApp, socketio.AsyncServer]:
    """Build a minimal Socket.IO ASGI app for testing.

    The connect handler accepts any ``auth.token`` value and joins
    the room ``org:{auth.org_id}``.  No real JWT validation — this
    test validates the pub/sub transport, not authentication.
    """
    sio = socketio.AsyncServer(
        async_mode="asgi",
        client_manager=socketio.AsyncRedisManager(redis_url),
        cors_allowed_origins="*",
        logger=False,
        engineio_logger=False,
    )

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def connect(
        sid: str,
        environ: dict[str, Any],  # noqa: ARG001 - Required by python-socketio
        auth: dict[str, Any] | None = None,
    ) -> bool:
        if not auth or not auth.get("token"):
            return False
        org_id = auth.get("org_id")
        if org_id:
            await sio.enter_room(sid, f"org:{org_id}")
        return True

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def disconnect(sid: str) -> None:
        pass

    sio_asgi = socketio.ASGIApp(sio, socketio_path="socket.io")
    return sio_asgi, sio


async def _start_server(app: ASGIApp, port: int) -> tuple[uvicorn.Server, asyncio.Task[None]]:
    """Start uvicorn in a background task, wait until it is accepting."""
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())

    # Wait for the server to start accepting connections
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    else:
        msg = "uvicorn did not start in time"
        raise RuntimeError(msg)

    return server, task


async def _connect_client(port: int, org_id: str) -> socketio.AsyncClient:
    """Connect a Socket.IO client to the test server, joining an org room."""
    client = socketio.AsyncClient(logger=False, engineio_logger=False)
    await client.connect(
        f"http://127.0.0.1:{port}",
        socketio_path="socket.io",
        transports=["websocket"],
        auth={"token": "test-token", "org_id": org_id},
        wait_timeout=EVENT_TIMEOUT,
    )
    return client


def _tenant_rooms(sio: socketio.AsyncServer, sid: str) -> list[str]:
    return [room for room in sio.rooms(sid) if room.startswith("org:")]


class _EventCollector:
    """Collect Socket.IO events into a list, signalling on receipt."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._got_event = asyncio.Event()

    def handler(self, event_name: str) -> Callable[[dict[str, Any]], Coroutine[Any, Any, None]]:
        """Return a handler function that records events under *event_name*."""

        async def _handler(data: dict[str, Any]) -> None:
            self.events.append((event_name, data))
            self._got_event.set()

        return _handler

    async def wait(self, *, timeout: float = EVENT_TIMEOUT) -> None:
        """Wait until at least one event has been collected."""
        await asyncio.wait_for(self._got_event.wait(), timeout=timeout)

    async def wait_none(self, *, duration: float = NO_EVENT_WAIT) -> None:
        """Wait briefly and assert NO events arrived."""
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(self._got_event.wait(), timeout=duration)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestRealtimeRoundTrip:
    """Full pub/sub round-trip via Redis."""

    @pytest.fixture(autouse=True)
    def reset_db(self) -> None:
        """Redis transport tests do not use the database."""

    @pytest.fixture(autouse=True)
    async def default_auth_user_in_org(self) -> None:
        """Redis transport tests do not use the database."""

    @pytest.fixture
    async def server_stack(self, redis_url: str) -> AsyncGenerator[tuple[int, socketio.AsyncServer], None]:  # noqa: UP043
        """Start a test Socket.IO server backed by Redis."""
        port = _find_free_port()
        app, sio = _build_server_app(redis_url)
        server, task = await _start_server(app, port)
        yield port, sio
        server.should_exit = True
        await task

    @pytest.fixture
    async def emitter(self, redis_url: str) -> socketio.AsyncServer:
        """Create a write-only emitter backed by the same Redis."""
        mgr = socketio.AsyncRedisManager(redis_url, write_only=True)
        return socketio.AsyncServer(async_mode="asgi", client_manager=mgr)

    async def test_emitter_to_client_round_trip(
        self, server_stack: tuple[int, socketio.AsyncServer], emitter: socketio.AsyncServer
    ) -> None:
        """Event emitted by write-only server reaches a connected client via Redis."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id))

        collector = _EventCollector()
        client.on(TASK_COMPLETED, collector.handler(TASK_COMPLETED))

        # Allow Redis pub/sub listener to fully initialize
        await asyncio.sleep(1)

        # Emit from the write-only emitter (simulating worker)
        event = TaskCompletedEvent(
            type=TASK_COMPLETED,
            task_id=TASK_ID_UUID,
            task_name="process_document",
            result_url="s3://bucket/result.pdf",
            tenant_id=org_id,
        )
        await emitter.emit(
            TASK_COMPLETED,
            event.model_dump(mode="json"),
            room=f"org:{org_id}",
        )

        await collector.wait()

        assert len(collector.events) == 1
        name, data = collector.events[0]
        assert name == TASK_COMPLETED
        assert data["type"] == TASK_COMPLETED
        received = TaskCompletedEvent.model_validate(data)
        assert received == event

        await client.disconnect()

    async def test_tenant_isolation(
        self, server_stack: tuple[int, socketio.AsyncServer], emitter: socketio.AsyncServer
    ) -> None:
        """Events for org A do NOT reach clients connected to org B."""
        port, _sio = server_stack
        org_a_id = uuid4()
        org_b_id = uuid4()

        # Client A in org A, Client B in org B
        client_a = await _connect_client(port, str(org_a_id))
        client_b = await _connect_client(port, str(org_b_id))

        collector_a = _EventCollector()
        collector_b = _EventCollector()
        client_a.on(TASK_STATUS_CHANGED, collector_a.handler(TASK_STATUS_CHANGED))
        client_b.on(TASK_STATUS_CHANGED, collector_b.handler(TASK_STATUS_CHANGED))

        # Emit to org A only
        event = TaskStatusEvent(
            type=TASK_STATUS_CHANGED,
            task_id=TASK_ID_UUID,
            task_name="process_document",
            status="RUNNING",
            tenant_id=org_a_id,
        )
        await emitter.emit(
            TASK_STATUS_CHANGED,
            event.model_dump(mode="json"),
            room=f"org:{org_a_id}",
        )

        # Client A should receive it
        await collector_a.wait()
        assert len(collector_a.events) == 1
        _, data = collector_a.events[0]
        received = TaskStatusEvent.model_validate(data)
        assert received == event

        # Client B should NOT receive it
        await collector_b.wait_none()
        assert len(collector_b.events) == 0

        await client_a.disconnect()
        await client_b.disconnect()

    async def test_multiple_events(
        self, server_stack: tuple[int, socketio.AsyncServer], emitter: socketio.AsyncServer
    ) -> None:
        """Multiple event types are delivered correctly."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id))

        collector = _EventCollector()
        client.on(TASK_STATUS_CHANGED, collector.handler(TASK_STATUS_CHANGED))
        client.on(TASK_COMPLETED, collector.handler(TASK_COMPLETED))
        client.on(TASK_FAILED, collector.handler(TASK_FAILED))

        # Emit status change
        status_event = TaskStatusEvent(
            type=TASK_STATUS_CHANGED,
            task_id=TASK_ID_UUID,
            task_name="etl_pipeline",
            status="RUNNING",
            tenant_id=org_id,
        )
        await emitter.emit(
            TASK_STATUS_CHANGED,
            status_event.model_dump(mode="json"),
            room=f"org:{org_id}",
        )
        await collector.wait()

        # Reset event and emit completion
        collector._got_event.clear()
        completed_event = TaskCompletedEvent(
            type=TASK_COMPLETED,
            task_id=TASK_ID_UUID,
            task_name="etl_pipeline",
            tenant_id=org_id,
        )
        await emitter.emit(
            TASK_COMPLETED,
            completed_event.model_dump(mode="json"),
            room=f"org:{org_id}",
        )
        await collector.wait()

        assert len(collector.events) == 2
        assert TaskStatusEvent.model_validate(collector.events[0][1]) == status_event
        assert TaskCompletedEvent.model_validate(collector.events[1][1]) == completed_event

        await client.disconnect()

    async def test_pydantic_serialization_round_trip(
        self, server_stack: tuple[int, socketio.AsyncServer], emitter: socketio.AsyncServer
    ) -> None:
        """Pydantic model_dump(mode='json') payloads deserialize correctly on client."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id))

        collector = _EventCollector()
        client.on(TASK_FAILED, collector.handler(TASK_FAILED))

        original = TaskFailedEvent(
            type=TASK_FAILED,
            task_id=TASK_ID_UUID,
            task_name="import_csv",
            error_detail="ValueError: invalid column 'foo'",
            tenant_id=org_id,
        )
        await emitter.emit(
            TASK_FAILED,
            original.model_dump(mode="json"),
            room=f"org:{org_id}",
        )

        await collector.wait()

        _, data = collector.events[0]
        assert data["type"] == TASK_FAILED
        received = TaskFailedEvent.model_validate(data)
        assert received == original

        await client.disconnect()

    async def test_no_auth_rejected(self, server_stack: tuple[int, socketio.AsyncServer]) -> None:
        """Client without auth token is rejected."""
        port, _sio = server_stack
        client = socketio.AsyncClient(logger=False, engineio_logger=False)
        with pytest.raises(SocketIOConnectionError):
            await client.connect(
                f"http://127.0.0.1:{port}",
                socketio_path="socket.io",
                transports=["websocket"],
                wait_timeout=EVENT_TIMEOUT,
            )


@pytest.mark.integration
class TestGatewayRealtime:
    """Exercise the production connect handler through the mounted FastAPI path."""

    @pytest.fixture
    async def gateway_server_stack(
        self,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> AsyncGenerator[tuple[int, socketio.AsyncServer]]:
        previous_server = realtime_server._sio
        previous_app = realtime_server._sio_app
        sio, sio_app = realtime_server.init_sio(session_maker)
        mounted_app = FastAPI()
        mounted_app.mount("/ws", sio_app)
        port = _find_free_port()
        server, task = await _start_server(mounted_app, port)
        try:
            yield port, sio
        finally:
            server.should_exit = True
            await task
            realtime_server._sio = previous_server
            realtime_server._sio_app = previous_app

    @pytest.fixture
    async def gateway_tenants(
        self,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
    ) -> tuple[Organization, User, Organization, User]:
        org_b, user_b = await tenant_factory(
            "Gateway Organization B",
            "Gateway User B",
            "gateway_user_b@example.com",
            kratos_identity_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        )
        assert org_b.id is not None
        assert org_b.id is not None
        org_a, user_a = await tenant_factory(
            "Gateway Organization A",
            "Gateway User A",
            "gateway_user_a@example.com",
            kratos_identity_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            additional_organization_ids=[org_b.id],
        )
        assert user_a.kratos_identity_id is not None
        async with session_maker() as fresh_session:
            mapped = await get_user_by_kratos_identity_id(fresh_session, user_a.kratos_identity_id)
            assert mapped is not None
            assert mapped.id == user_a.id
        assert user_a.kratos_identity_id != user_a.id
        assert user_b.kratos_identity_id != user_b.id
        return org_a, user_a, org_b, user_b

    async def _connect_gateway(
        self,
        port: int,
        token: str | None,
        org_id: str | None,
    ) -> socketio.AsyncClient:
        auth: dict[str, Any] = {} if org_id is None else {"org_id": org_id}
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        return await self._connect(port, auth=auth, headers=headers)

    async def _connect(
        self,
        port: int,
        *,
        auth: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        query: str = "",
        client: socketio.AsyncClient | None = None,
    ) -> socketio.AsyncClient:
        client = client or socketio.AsyncClient(logger=False, engineio_logger=False)
        await client.connect(
            f"http://127.0.0.1:{port}{query}",
            socketio_path="ws/socket.io",
            transports=["websocket"],
            auth=auth,
            headers=headers or {},
            wait_timeout=EVENT_TIMEOUT,
        )
        return client

    async def _assert_namespace_rejected(
        self,
        port: int,
        sio: socketio.AsyncServer,
        *,
        auth: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        query: str = "",
    ) -> None:
        """Assert the handler refused the namespace and left no authenticated state.

        The server's own rejection payload tells a refusal apart from a wrong
        mount path or failed upgrade, which also raise ConnectionError.
        """
        client = socketio.AsyncClient(logger=False, engineio_logger=False)
        errors: list[Any] = []
        client.on("connect_error", errors.append)
        with (
            patch.object(sio, "enter_room", wraps=sio.enter_room) as enter_room,
            patch.object(sio, "save_session", wraps=sio.save_session) as save_session,
        ):
            try:
                with pytest.raises(SocketIOConnectionError, match="namespaces failed to connect"):
                    await self._connect(port, auth=auth, headers=headers, query=query, client=client)
            finally:
                await client.disconnect()
        assert errors == [{"message": "Connection rejected by server"}]
        enter_room.assert_not_awaited()
        save_session.assert_not_awaited()
        assert not [room for room in sio.manager.rooms.get("/", {}) if str(room).startswith("org:")]

    @pytest.mark.asyncio
    async def test_gateway_identity_joins_only_selected_member_rooms_and_delivers_events(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, org_b, _user_b = gateway_tenants
        assert org_a.id is not None
        assert org_b.id is not None
        assert user_a.kratos_identity_id is not None
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            client_a = await self._connect_gateway(
                port,
                gateway_signer.sign(subject=user_a.kratos_identity_id, claims={"org_id": str(org_b.id)}),
                str(org_a.id),
            )
        try:
            sid_a = client_a.get_sid()
            saved = await sio.get_session(sid_a)
            rooms = sio.rooms(sid_a)
            assert saved == {"user_id": str(user_a.kratos_identity_id), "org_id": str(org_a.id)}
            assert f"org:{org_a.id}" in rooms
            assert f"org:{org_b.id}" not in rooms

            collector = _EventCollector()
            client_a.on(TASK_STATUS_CHANGED, collector.handler(TASK_STATUS_CHANGED))
            event = TaskStatusEvent(
                type=TASK_STATUS_CHANGED,
                task_id=TASK_ID_UUID,
                task_name="gateway-auth",
                status="RUNNING",
                tenant_id=org_a.id,
            )
            await sio.emit(TASK_STATUS_CHANGED, event.model_dump(mode="json"), room=f"org:{org_a.id}")
            await collector.wait()
            assert len(collector.events) == 1
        finally:
            await client_a.disconnect()

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            client_b = await self._connect_gateway(
                port,
                gateway_signer.sign(subject=user_a.kratos_identity_id),
                str(org_b.id),
            )
        try:
            sid_b = client_b.get_sid()
            saved_b = await sio.get_session(sid_b)
            assert saved_b["org_id"] == str(org_b.id)
            assert f"org:{org_b.id}" in sio.rooms(sid_b)
            collector_b = _EventCollector()
            client_b.on(TASK_STATUS_CHANGED, collector_b.handler(TASK_STATUS_CHANGED))
            await sio.emit(TASK_STATUS_CHANGED, event.model_dump(mode="json"), room=f"org:{org_a.id}")
            await collector_b.wait_none()
        finally:
            await client_b.disconnect()

    @pytest.mark.asyncio
    async def test_gateway_rejects_nonmember_and_missing_selector_on_mounted_path(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> None:
        port, _sio = gateway_server_stack
        org_a, _user_a, org_b, user_b = gateway_tenants
        assert org_a.id is not None
        assert user_b.kratos_identity_id is not None
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            with pytest.raises(SocketIOConnectionError):
                await self._connect_gateway(
                    port,
                    gateway_signer.sign(subject=user_b.kratos_identity_id),
                    str(org_a.id),
                )
            with pytest.raises(SocketIOConnectionError):
                await self._connect_gateway(port, gateway_signer.sign(subject=user_b.kratos_identity_id), None)
            with pytest.raises(SocketIOConnectionError):
                await self._connect_gateway(
                    port,
                    gateway_signer.sign(claims={"aud": "wrong-audience"}),
                    str(org_a.id),
                )
            with pytest.raises(SocketIOConnectionError):
                await self._connect_gateway(port, None, None)
            with pytest.raises(SocketIOConnectionError):
                await self._connect(
                    port,
                    auth={},
                    headers={
                        "Authorization": f"Bearer {gateway_signer.sign(subject=user_b.kratos_identity_id)}",
                        "X-Selected-Org": str(org_a.id),
                    },
                    query=f"?org_id={org_b.id}",
                )

    @pytest.mark.asyncio
    async def test_direct_token_joins_claim_room_and_ignores_payload_org(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, org_b, _user_b = gateway_tenants
        claims = {"sub": str(user_a.id), "org_id": str(org_a.id)}
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims) as verify:
            client = await self._connect(port, auth={"token": "provider-token", "org_id": str(org_b.id)})
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {"user_id": str(user_a.id), "org_id": str(org_a.id)}
            assert _tenant_rooms(sio, sid) == [f"org:{org_a.id}"]
            verify.assert_awaited_once_with("provider-token")
        finally:
            await client.disconnect()

    @pytest.mark.asyncio
    async def test_direct_token_without_org_claim_joins_no_tenant_room(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        claims = {"sub": str(user_a.id)}
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            client = await self._connect(port, auth={"token": "provider-token", "org_id": str(org_a.id)})
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {"user_id": str(user_a.id), "org_id": None}
            assert _tenant_rooms(sio, sid) == []
        finally:
            await client.disconnect()

    @pytest.mark.parametrize(
        "auth",
        [
            pytest.param({"token": "rejected-token"}, id="invalid-token"),
            pytest.param({"org_id": "11111111-1111-1111-1111-111111111111"}, id="missing-token"),
        ],
    )
    @pytest.mark.asyncio
    async def test_direct_rejected_credential_is_refused(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        auth: dict[str, str],
    ) -> None:
        port, sio = gateway_server_stack
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=None):
            await self._assert_namespace_rejected(port, sio, auth=auth)

    @pytest.mark.asyncio
    async def test_gateway_header_and_selector_override_direct_credentials(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, org_b, user_b = gateway_tenants
        assert user_a.kratos_identity_id is not None
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        direct_claims = {"sub": str(user_b.id), "org_id": str(org_b.id)}
        with (
            patch("fastapi_template.core.auth.http_client", return_value=mock_client),
            patch(
                "fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=direct_claims
            ) as direct_verify,
        ):
            client = await self._connect(
                port,
                auth={"token": "provider-token", "org_id": str(org_a.id)},
                headers={"Authorization": f"Bearer {gateway_signer.sign(subject=user_a.kratos_identity_id)}"},
            )
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {
                "user_id": str(user_a.kratos_identity_id),
                "org_id": str(org_a.id),
            }
            assert _tenant_rooms(sio, sid) == [f"org:{org_a.id}"]
            direct_verify.assert_not_awaited()
        finally:
            await client.disconnect()
