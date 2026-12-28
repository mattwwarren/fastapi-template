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
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine, Generator, Mapping
from contextlib import (
    # COPIER:PROFILE-ORY-BEGIN
    AsyncExitStack,
    # COPIER:PROFILE-ORY-END
    asynccontextmanager,
    suppress,
)
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast
from unittest.mock import (
    ANY,
    AsyncMock,
    # COPIER:PROFILE-ORY-BEGIN
    MagicMock,
    # COPIER:PROFILE-ORY-END
    patch,
)
from uuid import UUID, uuid4

import pytest
import socketio
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from multidict import CIMultiDict
from socketio.exceptions import ConnectionError as SocketIOConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col
from starlette.types import ASGIApp

from fastapi_template.core.config import Settings

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.models.gateway_policy import GatewaySubject, GatewaySubjectState

# COPIER:PROFILE-ORY-END
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import ProviderIdentity, User
from fastapi_template.realtime import revocation as realtime_revocation
from fastapi_template.realtime import server as realtime_server
from fastapi_template.realtime.contracts import (
    TASK_COMPLETED,
    TASK_FAILED,
    TASK_STATUS_CHANGED,
    TaskCompletedEvent,
    TaskFailedEvent,
    TaskStatusEvent,
)

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.realtime.revocation import (
    SocketPolicySnapshot,
    SocketRevocationWatcher,
    SocketRevocationWatcherClosedError,
    check_clock,
)
from fastapi_template.services import gateway_policy, gateway_provisioning
from fastapi_template.services.kratos_admin import (
    KratosAuthorityUnavailableError,
    KratosIdentityEvidence,
    get_identity_evidence,
)

# COPIER:PROFILE-ORY-END
from fastapi_template.services.user_service import get_user_by_kratos_identity_id

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.tests.conftest import (
    GatewayOperatorSessions,
    GatewayPolicyFactory,
    GatewayPolicySeedOptions,
    KratosIdentityTransport,
)

if TYPE_CHECKING:
    from fastapi_template.core.auth import _VerifiedIdentity
    from fastapi_template.realtime.server import _ConnectionContext

# COPIER:PROFILE-ORY-END
if TYPE_CHECKING:
    from fastapi_template.tests.conftest import GatewayTokenSigner, MockHTTPClientFactory


class _RedisPubSubHandle(Protocol):
    subscribed: bool

    async def aclose(self) -> None: ...


class _RedisClientHandle(Protocol):
    async def aclose(self) -> None: ...


class _AsyncRedisManagerHandle(Protocol):
    pubsub: _RedisPubSubHandle | None
    redis: _RedisClientHandle | None
    thread: asyncio.Task[None] | None


# Fixed event ID; organization room IDs are per-test to isolate xdist workers.
TASK_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
TASK_ID_UUID = UUID(TASK_ID)
DIRECT_ISSUER = "https://direct.example/"
DIRECT_SUBJECT_A = "opaque-direct-user-a"
DIRECT_SUBJECT_B = "opaque-direct-user-b"

# Seconds to wait for events
EVENT_TIMEOUT = 5.0
# Short wait to confirm events do NOT arrive
NO_EVENT_WAIT = 0.5


def _find_free_port() -> int:
    """Find a free TCP port on localhost."""
    with stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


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


def _launch_server(app: ASGIApp, port: int) -> tuple[uvicorn.Server, asyncio.Task[None]]:
    """Start uvicorn and return its owned task before waiting for readiness."""
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    return server, task


async def _wait_for_server(server: uvicorn.Server, task: asyncio.Task[None]) -> None:
    """Wait for startup while surfacing a server task that stopped early."""
    # Wait for the server to start accepting connections
    for _ in range(200):
        if server.started:
            return
        if task.done():
            await task
            msg = "uvicorn stopped before startup completed"
            raise RuntimeError(msg)
        await asyncio.sleep(0.05)
    msg = "uvicorn did not start in time"
    raise RuntimeError(msg)


async def _close_redis_manager(manager: socketio.AsyncRedisManager) -> None:
    """Stop this manager's listener and close only its owned Redis handles."""
    listener = vars(manager).get("thread")
    try:
        if listener is not None:
            if not isinstance(listener, asyncio.Task):
                msg = "AsyncRedisManager thread is not an asyncio task"
                raise TypeError(msg)
            listener.cancel()
            with suppress(asyncio.CancelledError):
                await listener
            assert listener.done()
    finally:
        redis = manager.redis
        pubsub = manager.pubsub
        try:
            if pubsub is not None:
                await pubsub.aclose()
        finally:
            manager.pubsub = None
            try:
                if redis is not None:
                    await redis.aclose()
            finally:
                manager.redis = None
                if listener is not None:
                    manager.thread = None


async def _shutdown_socketio(sio: socketio.AsyncServer) -> None:
    """Shut down Socket.IO before releasing its Redis manager resources."""
    try:
        await sio.shutdown()
    finally:
        if isinstance(sio.manager, socketio.AsyncRedisManager):
            await _close_redis_manager(sio.manager)


async def _stop_server(
    sio: socketio.AsyncServer,
    server: uvicorn.Server,
    task: asyncio.Task[None],
) -> None:
    """Close Socket.IO resources, then ask Uvicorn to exit and join its task."""
    try:
        await _shutdown_socketio(sio)
    finally:
        server.should_exit = True
        await task


async def _close_clients(clients: list[socketio.AsyncClient]) -> None:
    """Disconnect every registered client even if one cleanup fails."""
    errors: list[Exception] = []
    for client in reversed(clients):
        client.reconnection = False
        reconnect_task = client._reconnect_task
        if reconnect_task is not None:
            if not reconnect_task.done():
                reconnect_task.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await reconnect_task
            except Exception as exc:
                errors.append(exc)

        try:
            await client.disconnect()
            assert not client.connected
        except Exception as exc:
            errors.append(exc)

    if errors:
        message = "client cleanup failed"
        raise ExceptionGroup(message, errors)


async def _connect_client(
    port: int,
    org_id: str,
    clients: list[socketio.AsyncClient],
) -> socketio.AsyncClient:
    """Connect a Socket.IO client to the test server, joining an org room."""
    client = socketio.AsyncClient(logger=False, engineio_logger=False, reconnection=False)
    clients.append(client)
    await client.connect(
        f"http://127.0.0.1:{port}",
        socketio_path="socket.io",
        transports=["websocket"],
        auth={"token": "test-token", "org_id": org_id},
        wait_timeout=EVENT_TIMEOUT,
    )
    return client


@asynccontextmanager
async def _gateway_stack(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings | None = None,
) -> AsyncIterator[tuple[int, socketio.AsyncServer]]:
    """Run the production Socket.IO app and restore the gateway globals on any exit."""
    previous_server = realtime_server._sio
    previous_app = realtime_server._sio_app
    sio: socketio.AsyncServer | None = None
    server: uvicorn.Server | None = None
    task: asyncio.Task[None] | None = None
    try:
        sio_instance, sio_app = realtime_server.init_sio(session_maker, configuration)
        sio = sio_instance
        mounted_app = FastAPI()
        mounted_app.mount("/ws", sio_app)
        port = _find_free_port()
        server, task = _launch_server(mounted_app, port)
        await _wait_for_server(server, task)
        yield port, sio_instance
    finally:
        try:
            if sio is not None:
                watcher = realtime_server.get_revocation_watcher(sio)
                if watcher is not None:
                    await watcher.close()
            if sio is not None and server is not None and task is not None:
                await _stop_server(sio, server, task)
            elif sio is not None:
                await _shutdown_socketio(sio)
        finally:
            realtime_server._sio = previous_server
            realtime_server._sio_app = previous_app


@asynccontextmanager
async def _server_stack(redis_url: str) -> AsyncIterator[tuple[int, socketio.AsyncServer, asyncio.Task[None]]]:
    """Run the minimal Redis-backed app and stop it on any exit."""
    port = _find_free_port()
    app, sio = _build_server_app(redis_url)
    server, task = _launch_server(app, port)
    try:
        await _wait_for_server(server, task)
        yield port, sio, task
    finally:
        await _stop_server(sio, server, task)


@asynccontextmanager
async def _emitter_stack(redis_url: str) -> AsyncIterator[socketio.AsyncServer]:
    """Provide a write-only emitter and release its Redis handles on any exit."""
    manager = socketio.AsyncRedisManager(redis_url, write_only=True)
    emitter = socketio.AsyncServer(async_mode="asgi", client_manager=manager)
    try:
        yield emitter
    finally:
        await _shutdown_socketio(emitter)


@asynccontextmanager
async def _client_list() -> AsyncIterator[list[socketio.AsyncClient]]:
    """Provide a client registry and disconnect every entry on any exit."""
    clients: list[socketio.AsyncClient] = []
    try:
        yield clients
    finally:
        await _close_clients(clients)


def _tenant_rooms(sio: socketio.AsyncServer, sid: str) -> list[str]:
    return [room for room in sio.rooms(sid) if room.startswith("org:")]


@dataclass(frozen=True)
class _RejectionSeed:
    signer: GatewayTokenSigner
    org_a: str
    org_b: str
    subject_a: UUID
    subject_b: UUID


@dataclass(frozen=True)
class _Attempt:
    headers: Mapping[str, str]
    auth: dict[str, Any] | None
    query: str = ""


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _selecting(auth: dict[str, Any] | None) -> Callable[[_RejectionSeed], _Attempt]:
    """A valid identity for user A sending the given auth payload."""
    return lambda seed: _Attempt(_bearer(seed.signer.sign(subject=seed.subject_a)), auth)


def _with_token(
    claims: dict[str, Any] | None = None,
    token_headers: dict[str, Any] | None = None,
) -> Callable[[_RejectionSeed], _Attempt]:
    """A valid selection sent with a defective token for user A."""
    return lambda seed: _Attempt(
        _bearer(seed.signer.sign(subject=seed.subject_a, claims=claims, headers=token_headers)),
        {"org_id": seed.org_a},
    )


def _with_authorization(value: str) -> Callable[[_RejectionSeed], _Attempt]:
    return lambda seed: _Attempt({"Authorization": value}, {"org_id": seed.org_a})


def _duplicate_authorization(seed: _RejectionSeed) -> _Attempt:
    value = f"Bearer {seed.signer.sign(subject=seed.subject_a)}"
    # A plain dict is folded into one header by the client; a multidict sends both.
    headers = CIMultiDict([("Authorization", value), ("Authorization", value)])
    return _Attempt(headers, {"org_id": seed.org_a})


def _forged_signature_with_payload_token(seed: _RejectionSeed) -> _Attempt:
    forger = replace(seed.signer, private_key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    return _Attempt(
        _bearer(forger.sign(subject=seed.subject_a)),
        {"token": "provider-token", "org_id": seed.org_a},
    )


# case id -> (attempt builder, socket rejection reason, token verifier reason)
_GATEWAY_REJECTIONS: dict[str, tuple[Callable[[_RejectionSeed], _Attempt], str, str | None]] = {
    "no-credentials": (lambda _seed: _Attempt({}, None), "no_auth", None),
    "no-auth-payload": (_selecting(None), "missing_org_id", None),
    "no-org-id": (_selecting({}), "missing_org_id", None),
    "empty-org-id": (_selecting({"org_id": ""}), "invalid_org_id", None),
    "non-string-org-id": (_selecting({"org_id": 123}), "invalid_org_id", None),
    "malformed-org-id": (_selecting({"org_id": "not-a-uuid"}), "invalid_org_id", None),
    "nonmember": (
        lambda seed: _Attempt(_bearer(seed.signer.sign(subject=seed.subject_b)), {"org_id": seed.org_a}),
        "not_member",
        None,
    ),
    "single-membership-without-selector": (
        lambda seed: _Attempt(_bearer(seed.signer.sign(subject=seed.subject_b)), None),
        "missing_org_id",
        None,
    ),
    "org-claim-cannot-select": (
        lambda seed: _Attempt(_bearer(seed.signer.sign(subject=seed.subject_b, claims={"org_id": seed.org_b})), None),
        "missing_org_id",
        None,
    ),
    "query-and-http-selector-cannot-select": (
        lambda seed: _Attempt(
            {**_bearer(seed.signer.sign(subject=seed.subject_b)), "X-Selected-Org": seed.org_b},
            None,
            query=f"?org_id={seed.org_b}",
        ),
        "missing_org_id",
        None,
    ),
    "unknown-identity": (
        lambda seed: _Attempt(_bearer(seed.signer.sign(subject=uuid4())), {"org_id": seed.org_a}),
        "unknown_identity",
        None,
    ),
    "non-bearer-scheme": (_with_authorization("Basic dXNlcjpwYXNz"), "invalid_authorization", None),
    "empty-bearer": (_with_authorization("Bearer "), "invalid_authorization", None),
    "bearer-with-two-values": (_with_authorization("Bearer one two"), "invalid_authorization", None),
    "duplicate-authorization": (_duplicate_authorization, "invalid_authorization", None),
    "forged-signature-with-payload-token": (
        _forged_signature_with_payload_token,
        "invalid_token",
        "invalid_signature",
    ),
    "expired": (
        _with_token(claims={"exp": int((datetime.now(UTC) - timedelta(hours=1)).timestamp())}),
        "invalid_token",
        "expired",
    ),
    "wrong-issuer": (_with_token(claims={"iss": "https://wrong.example/"}), "invalid_token", "invalid_issuer"),
    "wrong-audience": (_with_token(claims={"aud": "wrong-audience"}), "invalid_token", "invalid_audience"),
    "missing-kid": (_with_token(token_headers={"kid": ""}), "invalid_token", "missing_kid"),
    "unknown-kid": (_with_token(token_headers={"kid": "unknown-key"}), "invalid_token", "unknown_kid"),
}


def _logged_reasons(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
    return [record.__dict__["reason"] for record in caplog.records if record.message == event]


# COPIER:PROFILE-ORY-BEGIN
@dataclass(frozen=True)
class _GatewayRevocationCase:
    session_maker: async_sessionmaker[AsyncSession]
    tenants: tuple[Organization, User, Organization, User]
    signer: GatewayTokenSigner
    operators: GatewayOperatorSessions
    configuration: Settings


@pytest.fixture
def gateway_revocation_case(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_tenants: tuple[Organization, User, Organization, User],
    gateway_counting: _GatewayCounting,
    gateway_operator_sessions: GatewayOperatorSessions,
    test_settings_factory: Callable[..., Settings],
) -> _GatewayRevocationCase:
    gateway_signer = gateway_counting.signer
    configuration = test_settings_factory(
        auth_provider_type="ory",
        oathkeeper_jwks_url=gateway_signer.jwks_url,
        oathkeeper_issuer=gateway_signer.issuer,
        oathkeeper_audience=gateway_signer.audience,
        kratos_admin_url="http://kratos.test",
        gateway_policy_token="realtime-policy-test-token-157-long-enough",
    )
    return _GatewayRevocationCase(
        session_maker,
        gateway_tenants,
        gateway_signer,
        gateway_operator_sessions,
        configuration,
    )


async def _connect_gateway_revocation_clients(
    connect: Callable[[int, str | None, str | None], Awaitable[socketio.AsyncClient]],
    case: _GatewayRevocationCase,
    port_a: int,
    port_b: int,
) -> _RevocationClients:
    org_a, user_a, org_b, user_b = case.tenants
    assert org_a.id is not None
    assert org_b.id is not None
    assert user_a.kratos_identity_id is not None
    assert user_b.kratos_identity_id is not None

    def authenticate(port: int, identity_id: UUID, org_id: UUID) -> Callable[[], Awaitable[socketio.AsyncClient]]:
        async def _connect() -> socketio.AsyncClient:
            token = case.signer.sign(subject=identity_id, claims={"exp": int(datetime.now(UTC).timestamp()) + 300})
            return await connect(port, token, str(org_id))

        return _connect

    return await _connect_revocation_clients(
        (
            authenticate(port_a, user_a.kratos_identity_id, org_a.id),
            authenticate(port_b, user_a.kratos_identity_id, org_a.id),
            authenticate(port_b, user_b.kratos_identity_id, org_b.id),
        )
    )


async def _gateway_subject_record_id(case: _GatewayRevocationCase, identity_id: UUID) -> UUID:
    async with case.session_maker() as session:
        subject_id = await session.scalar(
            select(col(GatewaySubject.id)).where(col(GatewaySubject.kratos_identity_id) == identity_id)
        )
    if subject_id is None:
        message = "gateway policy subject was not seeded for the identity"
        raise RuntimeError(message)
    return subject_id


async def _prepare_role_loss(case: _GatewayRevocationCase) -> None:
    _org_a, user_a, _org_b, user_b = case.tenants
    assert user_a.kratos_identity_id is not None
    assert user_b.kratos_identity_id is not None
    subject_a = await _gateway_subject_record_id(case, user_a.kratos_identity_id)
    subject_b = await _gateway_subject_record_id(case, user_b.kratos_identity_id)
    async with case.operators.operator_a() as session, session.begin():
        await gateway_provisioning.restrict_service(session, "api", "operator")
        await gateway_provisioning.update_subject_role(session, subject_a, "operator", grant=True)
        await gateway_provisioning.update_subject_role(session, subject_b, "operator", grant=True)


async def _change_gateway_policy(
    case: _GatewayRevocationCase,
    revocation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> float:
    _org_a, user_a, _org_b, _user_b = case.tenants
    assert user_a.kratos_identity_id is not None
    subject_id = await _gateway_subject_record_id(case, user_a.kratos_identity_id)
    if revocation == "authority_outage":
        lost_identity = user_a.kratos_identity_id

        async def authority_unavailable(
            configuration: Settings, identity_id: UUID, expected_email: str | None
        ) -> KratosIdentityEvidence:
            # Only the revoked subject loses its authority, so the control stays timing-independent.
            if identity_id == lost_identity:
                raise KratosAuthorityUnavailableError
            return await get_identity_evidence(configuration, identity_id, expected_email)

        monkeypatch.setattr(gateway_policy, "get_identity_evidence", authority_unavailable)
        return asyncio.get_running_loop().time()
    if revocation == "deactivate":
        async with case.operators.operator_a() as session, session.begin():
            intents = await gateway_provisioning.transition_subject(
                session,
                subject_id,
                target=GatewaySubjectState.DISABLED,
            )
        changed_at = asyncio.get_running_loop().time()
        for intent in intents:
            assert intent.id is not None
            await gateway_provisioning.dispatch_intent(case.operators.operator_a, case.configuration, intent.id)
        return changed_at
    async with case.operators.operator_a() as session, session.begin():
        if revocation == "deny":
            await gateway_provisioning.set_subject_service_deny(
                session,
                subject_id,
                "api",
                denied=True,
            )
        else:
            await gateway_provisioning.update_subject_role(
                session,
                subject_id,
                "operator",
                grant=False,
            )
    return asyncio.get_running_loop().time()


async def _restore_gateway_policy(
    case: _GatewayRevocationCase,
    revocation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _org_a, user_a, _org_b, _user_b = case.tenants
    assert user_a.kratos_identity_id is not None
    subject_id = await _gateway_subject_record_id(case, user_a.kratos_identity_id)
    if revocation == "authority_outage":
        monkeypatch.setattr(gateway_policy, "get_identity_evidence", get_identity_evidence)
        return
    if revocation == "deactivate":
        evidence = KratosIdentityEvidence(user_a.kratos_identity_id, False, user_a.email, True, True)
        async with case.operators.operator_a() as session, session.begin():
            intents = await gateway_provisioning.transition_subject(
                session,
                subject_id,
                target=GatewaySubjectState.ACTIVE,
                verified_evidence=evidence,
            )
        for intent in intents:
            assert intent.id is not None
            await gateway_provisioning.dispatch_intent(case.operators.operator_a, case.configuration, intent.id)
        return
    async with case.operators.operator_a() as session, session.begin():
        if revocation == "deny":
            await gateway_provisioning.set_subject_service_deny(
                session,
                subject_id,
                "api",
                denied=False,
            )
        else:
            await gateway_provisioning.update_subject_role(
                session,
                subject_id,
                "operator",
                grant=True,
            )


# COPIER:PROFILE-ORY-END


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


@dataclass(frozen=True)
class _RevocationClients:
    """Two sockets of one user on two replicas, then an unrelated control socket."""

    clients: list[socketio.AsyncClient]
    collectors: list[_EventCollector]
    disconnect_events: list[asyncio.Event]
    sids: tuple[str, str, str]


async def _connect_revocation_clients(
    connections: tuple[Callable[[], Awaitable[socketio.AsyncClient]], ...],
) -> _RevocationClients:
    """Connect each client its own way and record what it receives and when it drops."""
    clients = [await connect() for connect in connections]
    collectors = [_EventCollector() for _ in clients]
    disconnect_events = [asyncio.Event() for _ in clients]
    for index, (client, collector) in enumerate(zip(clients, collectors, strict=True)):
        client.on("policy-probe", collector.handler("policy-probe"))

        async def disconnected(*_args: object, position: int = index) -> None:
            disconnect_events[position].set()

        client.on("disconnect", disconnected)
    sid_a, sid_b, sid_control = (client.get_sid() for client in clients)
    if sid_a is None or sid_b is None or sid_control is None:
        message = "a revocation test client did not receive a server SID"
        raise RuntimeError(message)
    return _RevocationClients(clients, collectors, disconnect_events, (sid_a, sid_b, sid_control))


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
    async def managed_clients(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
    ) -> AsyncGenerator[list[socketio.AsyncClient]]:
        """Register clients before connection so every exit path closes them."""
        _ = server_stack
        async with _client_list() as clients:
            yield clients

    @pytest.fixture
    async def server_stack(self, redis_url: str) -> AsyncGenerator[tuple[int, socketio.AsyncServer], None]:  # noqa: UP043
        """Start a test Socket.IO server backed by Redis."""
        async with _server_stack(redis_url) as (port, sio, _task):
            yield port, sio

    @pytest.fixture
    async def emitter(self, redis_url: str) -> AsyncGenerator[socketio.AsyncServer]:
        """Create a write-only emitter backed by the same Redis."""
        async with _emitter_stack(redis_url) as emitter:
            yield emitter

    async def test_emitter_to_client_round_trip(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        emitter: socketio.AsyncServer,
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """Event emitted by write-only server reaches a connected client via Redis."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id), managed_clients)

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

    async def test_tenant_isolation(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        emitter: socketio.AsyncServer,
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """Events for org A do NOT reach clients connected to org B."""
        port, _sio = server_stack
        org_a_id = uuid4()
        org_b_id = uuid4()

        # Client A in org A, Client B in org B
        client_a = await _connect_client(port, str(org_a_id), managed_clients)
        client_b = await _connect_client(port, str(org_b_id), managed_clients)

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

    async def test_multiple_events(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        emitter: socketio.AsyncServer,
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """Multiple event types are delivered correctly."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id), managed_clients)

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

    async def test_pydantic_serialization_round_trip(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        emitter: socketio.AsyncServer,
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """Pydantic model_dump(mode='json') payloads deserialize correctly on client."""
        port, _sio = server_stack
        org_id = uuid4()
        client = await _connect_client(port, str(org_id), managed_clients)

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

    async def test_no_auth_rejected(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """Client without auth token is rejected."""
        port, _sio = server_stack
        client = socketio.AsyncClient(logger=False, engineio_logger=False, reconnection=False)
        managed_clients.append(client)
        with pytest.raises(SocketIOConnectionError):
            await client.connect(
                f"http://127.0.0.1:{port}",
                socketio_path="socket.io",
                transports=["websocket"],
                wait_timeout=EVENT_TIMEOUT,
            )

    @pytest.mark.asyncio
    async def test_failed_second_connection_keeps_both_clients_registered(
        self,
        server_stack: tuple[int, socketio.AsyncServer],
        managed_clients: list[socketio.AsyncClient],
    ) -> None:
        """A failed later connection still leaves every client under fixture cleanup."""
        port, _sio = server_stack
        first = await _connect_client(port, "first-tenant", managed_clients)

        with pytest.raises(SocketIOConnectionError):
            await _connect_client(_find_free_port(), "unreachable-tenant", managed_clients)

        assert first.connected
        assert len(managed_clients) == 2


@pytest.mark.integration
class TestRealtimeTeardown:
    """The test-owned stacks release every task, connection and global they acquire."""

    @pytest.fixture(autouse=True)
    def reset_db(self) -> None:
        """Teardown tests do not use the database."""

    @pytest.fixture(autouse=True)
    async def default_auth_user_in_org(self) -> None:
        """Teardown tests do not use the database."""

    async def test_early_exit_stops_server_stack_and_releases_listener(
        self,
        redis_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An error inside the server stack still joins both tasks and closes the Redis handles."""
        message = "early exit"
        entered: list[tuple[socketio.AsyncServer, asyncio.Task[None], asyncio.Task[None]]] = []
        spies: list[AsyncMock] = []

        async def _fail_inside_stack() -> None:
            async with _server_stack(redis_url) as (port, sio, task), _client_list() as clients:
                await _connect_client(port, str(uuid4()), clients)
                manager = cast(_AsyncRedisManagerHandle, sio.manager)
                for _ in range(200):
                    pubsub = manager.pubsub
                    if pubsub is not None and pubsub.subscribed:
                        break
                    await asyncio.sleep(0.05)
                pubsub = manager.pubsub
                assert pubsub is not None
                assert pubsub.subscribed
                listener = manager.thread
                assert listener is not None
                assert not listener.done()
                redis = manager.redis
                assert redis is not None
                for target, name in ((sio, "shutdown"), (pubsub, "aclose"), (redis, "aclose")):
                    spy = AsyncMock(wraps=getattr(target, name))
                    monkeypatch.setattr(target, name, spy)
                    spies.append(spy)
                entered.append((sio, task, listener))
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match=message):
            await _fail_inside_stack()

        [(sio, task, listener)] = entered
        assert task.done()
        assert listener.done()
        shutdown, pubsub_close, redis_close = spies
        shutdown.assert_awaited_once_with()
        pubsub_close.assert_awaited_once_with()
        redis_close.assert_awaited_once_with()
        manager = cast(_AsyncRedisManagerHandle, sio.manager)
        assert manager.pubsub is None
        assert manager.redis is None

    async def test_early_exit_releases_write_only_emitter(
        self,
        redis_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A publisher has Redis handles but no listener, and both handles are closed."""
        message = "early exit"
        entered: list[socketio.AsyncServer] = []
        spies: list[AsyncMock] = []

        async def _fail_inside_stack() -> None:
            async with _emitter_stack(redis_url) as emitter:
                await emitter.emit(TASK_COMPLETED, {}, room=f"org:{uuid4()}")
                manager = cast(_AsyncRedisManagerHandle, emitter.manager)
                assert manager.redis is not None
                assert manager.pubsub is not None
                assert "thread" not in vars(manager)
                pubsub = manager.pubsub
                redis = manager.redis
                assert pubsub is not None
                assert redis is not None
                for target, name in ((emitter, "shutdown"), (pubsub, "aclose"), (redis, "aclose")):
                    spy = AsyncMock(wraps=getattr(target, name))
                    monkeypatch.setattr(target, name, spy)
                    spies.append(spy)
                entered.append(emitter)
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match=message):
            await _fail_inside_stack()

        [emitter] = entered
        shutdown, pubsub_close, redis_close = spies
        shutdown.assert_awaited_once_with()
        pubsub_close.assert_awaited_once_with()
        redis_close.assert_awaited_once_with()
        manager = cast(_AsyncRedisManagerHandle, emitter.manager)
        assert manager.pubsub is None
        assert manager.redis is None

    async def test_shutdown_accepts_uninitialized_redis_manager(self, redis_url: str) -> None:
        """A manager that never connected has nothing to close."""
        manager = cast(_AsyncRedisManagerHandle, socketio.AsyncRedisManager(redis_url))
        sio = socketio.AsyncServer(async_mode="asgi", client_manager=manager)

        with patch.object(sio, "shutdown", wraps=sio.shutdown) as shutdown:
            await _shutdown_socketio(sio)

        shutdown.assert_awaited_once_with()
        assert manager.redis is None
        assert manager.pubsub is None
        assert "thread" not in vars(manager)

    async def test_shutdown_accepts_in_memory_manager(self) -> None:
        """A server without Redis only needs the Socket.IO shutdown."""
        sio = socketio.AsyncServer(async_mode="asgi")

        with patch.object(sio, "shutdown", wraps=sio.shutdown) as shutdown:
            await _shutdown_socketio(sio)

        shutdown.assert_awaited_once_with()

    async def test_early_exit_stops_gateway_stack_and_restores_globals(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An error inside the stack still drains the watcher, stops the server and restores the globals."""
        previous_server, previous_app = object(), object()
        monkeypatch.setattr(realtime_server, "_sio", previous_server)
        monkeypatch.setattr(realtime_server, "_sio_app", previous_app)
        message = "early exit"
        entered: list[socketio.AsyncServer] = []
        registrations: list[tuple[realtime_revocation.SocketRevocationWatcher, asyncio.Task[None]]] = []
        snapshot = realtime_revocation.SocketAccessSnapshot(
            user_id=uuid4(), org_id=None, successful_check_started=realtime_revocation.check_clock()
        )

        async def _fail_inside_stack() -> None:
            async with _gateway_stack(session_maker) as (_port, sio):
                entered.append(sio)
                assert realtime_server._sio is sio
                assert realtime_server._sio_app is not previous_app
                watcher = realtime_server.get_revocation_watcher(sio)
                assert watcher is not None
                await watcher.watch("registered-sid", snapshot)
                registrations.append((watcher, watcher._tasks["registered-sid"]))
                assert set(watcher._deadlines) == {"registered-sid"}
                raise RuntimeError(message)

        with (
            patch(f"{__name__}._stop_server", wraps=_stop_server) as stop_server,
            pytest.raises(RuntimeError, match=message),
        ):
            await _fail_inside_stack()

        stop_server.assert_awaited_once()
        assert stop_server.await_args is not None
        stopped_sio, _server, task = stop_server.await_args.args
        assert entered == [stopped_sio]
        assert task.done()
        [(watcher, renewal)] = registrations
        assert renewal.cancelled()
        assert not watcher._tasks
        assert not watcher._deadlines
        assert not watcher._expiries
        with pytest.raises(realtime_revocation.SocketRevocationWatcherClosedError):
            await watcher.watch("late-sid", snapshot)
        assert realtime_server._sio is previous_server
        assert realtime_server._sio_app is previous_app

    async def test_early_exit_disconnects_every_registered_client(self, redis_url: str) -> None:
        """An error inside the registry still disconnects every client, reconnection disabled."""
        message = "early exit"
        entered: list[socketio.AsyncClient] = []

        async def _fail_inside_registry(port: int) -> None:
            async with _client_list() as clients:
                await _connect_client(port, str(uuid4()), clients)
                await _connect_client(port, str(uuid4()), clients)
                assert [client.connected for client in clients] == [True, True]
                entered.extend(clients)
                raise RuntimeError(message)

        # The server stays up, so only the registry can have disconnected the clients.
        async with _server_stack(redis_url) as (port, _sio, _task):
            with pytest.raises(RuntimeError, match=message):
                await _fail_inside_registry(port)

            assert [client.connected for client in entered] == [False, False]
            assert [client.reconnection for client in entered] == [False, False]


async def _deliver_before_probes(
    active: _RevocationClients,
    servers: tuple[socketio.AsyncServer, socketio.AsyncServer],
    organization_ids: tuple[UUID, UUID],
) -> None:
    """Prove every client's room delivers before access changes."""
    sio_a, sio_b = servers
    org_a_id, org_b_id = organization_ids
    await sio_a.emit("policy-probe", {"phase": "before"}, room=f"org:{org_a_id}")
    await sio_b.emit("policy-probe", {"phase": "before"}, room=f"org:{org_a_id}")
    await sio_b.emit("policy-probe", {"phase": "before"}, room=f"org:{org_b_id}")
    await asyncio.wait_for(
        asyncio.gather(*(collector._got_event.wait() for collector in active.collectors)),
        timeout=EVENT_TIMEOUT,
    )


async def _set_enabled(
    session_maker: async_sessionmaker[AsyncSession],
    model: type[User | Organization],
    record_id: UUID,
    *,
    enabled: bool,
) -> None:
    async with session_maker.begin() as session:
        record = await session.get(model, record_id)
        assert record is not None
        record.enabled = enabled


@dataclass(frozen=True)
class _GatewayCounting:
    signer: GatewayTokenSigner
    count_identity_queries: Callable[[], Any]


# COPIER:PROFILE-ORY-BEGIN
@dataclass(frozen=True)
class _GatewayDisconnectContext:
    server_stack: tuple[int, socketio.AsyncServer]
    tenants: tuple[Organization, User, Organization, User]
    signer: GatewayTokenSigner


# COPIER:PROFILE-ORY-END
@pytest.fixture
def gateway_counting(
    gateway_signer: GatewayTokenSigner,
    mock_http_client_factory: MockHTTPClientFactory,
    count_identity_queries: Callable[[], Any],
) -> Generator[_GatewayCounting]:
    mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
    with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
        yield _GatewayCounting(gateway_signer, count_identity_queries)


async def _assert_user_a_evicted(
    active: _RevocationClients,
    servers: tuple[socketio.AsyncServer, socketio.AsyncServer],
    organization_ids: tuple[UUID, UUID],
) -> None:
    """Both user A sockets drop and get nothing more, while the control keeps working."""
    sio_a, sio_b = servers
    org_a_id, org_b_id = organization_ids
    await asyncio.wait_for(
        asyncio.gather(active.disconnect_events[0].wait(), active.disconnect_events[1].wait()),
        timeout=5,
    )
    assert not active.clients[0].connected
    assert not active.clients[1].connected
    assert active.clients[2].connected
    watcher_a = realtime_server.get_revocation_watcher(sio_a)
    watcher_b = realtime_server.get_revocation_watcher(sio_b)
    assert watcher_a is not None
    assert watcher_b is not None
    assert not watcher_a._tasks
    assert not watcher_a._deadlines
    assert not [sid for sid in watcher_b._tasks if sid != active.clients[2].get_sid()]

    await sio_a.emit("policy-probe", {"phase": "after"}, room=f"org:{org_a_id}")
    await sio_b.emit("policy-probe", {"phase": "after"}, room=f"org:{org_a_id}")
    await sio_b.emit("policy-probe", {"phase": "after"}, room=f"org:{org_b_id}")
    async with asyncio.timeout(EVENT_TIMEOUT):
        while ("policy-probe", {"phase": "after"}) not in active.collectors[2].events:
            await asyncio.sleep(0.01)
    await asyncio.sleep(NO_EVENT_WAIT)
    assert ("policy-probe", {"phase": "after"}) not in active.collectors[0].events
    assert ("policy-probe", {"phase": "after"}) not in active.collectors[1].events


@pytest.mark.integration
class TestGatewayRealtime:
    """Exercise the production connect handler through the mounted FastAPI path."""

    @pytest.fixture(autouse=True)
    async def manage_clients(
        self,
    ) -> AsyncGenerator[None]:
        """Register connection attempts before connect and close all clients after."""
        async with _client_list() as clients:
            self._managed_clients = clients
            yield

    @pytest.fixture
    def gateway_configuration(
        self,
        test_settings_factory: Callable[..., Settings],
        gateway_signer: GatewayTokenSigner,
    ) -> Settings:
        return test_settings_factory(
            auth_provider_type="ory",
            oathkeeper_jwks_url=gateway_signer.jwks_url,
            oathkeeper_issuer=gateway_signer.issuer,
            oathkeeper_audience=gateway_signer.audience,
            # COPIER:PROFILE-ORY-BEGIN
            kratos_admin_url="http://kratos.test",
            gateway_policy_token="realtime-policy-test-token-157-long-enough",
            # COPIER:PROFILE-ORY-END
        )

    @pytest.fixture
    async def gateway_server_stack(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        gateway_configuration: Settings,
    ) -> AsyncGenerator[tuple[int, socketio.AsyncServer]]:
        async with _gateway_stack(session_maker, gateway_configuration) as stack:
            yield stack

    # COPIER:PROFILE-ORY-BEGIN
    @pytest.fixture
    async def gateway_disconnect_context(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
    ) -> _GatewayDisconnectContext:
        return _GatewayDisconnectContext(gateway_server_stack, gateway_tenants, gateway_signer)

    # COPIER:PROFILE-ORY-END
    @pytest.fixture
    def fast_renewal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Let idle sockets be rechecked within a test's timeout."""
        monkeypatch.setattr(realtime_revocation, "RENEWAL_INTERVAL_SECONDS", 0.02)

    @pytest.fixture
    async def direct_server_stack(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        test_settings_factory: Callable[..., Settings],
    ) -> AsyncGenerator[tuple[int, socketio.AsyncServer]]:
        configuration = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer=DIRECT_ISSUER,
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        async with _gateway_stack(session_maker, configuration) as stack:
            yield stack

    @pytest.fixture
    async def gateway_tenants(
        self,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
        provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
        # COPIER:PROFILE-ORY-BEGIN
        gateway_policy_factory: GatewayPolicyFactory,
        kratos_identity_transport: KratosIdentityTransport,
        # COPIER:PROFILE-ORY-END
    ) -> tuple[Organization, User, Organization, User]:
        org_b, user_b = await tenant_factory(
            "Gateway Organization B",
            "Gateway User B",
            "gateway_user_b@example.com",
            kratos_identity_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        )
        assert org_b.id is not None
        org_a, user_a = await tenant_factory(
            "Gateway Organization A",
            "Gateway User A",
            "gateway_user_a@example.com",
            kratos_identity_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            additional_organization_ids=[org_b.id],
        )
        assert user_a.kratos_identity_id is not None
        assert user_b.kratos_identity_id is not None
        assert user_a.id is not None
        assert user_b.id is not None
        await provider_identity_factory(user_a.id, DIRECT_ISSUER, DIRECT_SUBJECT_A)
        await provider_identity_factory(user_b.id, DIRECT_ISSUER, DIRECT_SUBJECT_B)
        # COPIER:PROFILE-ORY-BEGIN
        await gateway_policy_factory(
            GatewayPolicySeedOptions(
                identity_id=user_a.kratos_identity_id,
                email=user_a.email,
                service_id="api",
            )
        )
        await gateway_policy_factory(
            GatewayPolicySeedOptions(
                identity_id=user_b.kratos_identity_id,
                email=user_b.email,
                service_id="api",
            )
        )
        kratos_identity_transport.add_identity(
            user_a.kratos_identity_id,
            user_a.email,
            email_verified=True,
        )
        kratos_identity_transport.add_identity(
            user_b.kratos_identity_id,
            user_b.email,
            email_verified=True,
        )
        # COPIER:PROFILE-ORY-END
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
        headers: Mapping[str, str] | None = None,
        query: str = "",
        client: socketio.AsyncClient | None = None,
    ) -> socketio.AsyncClient:
        if client is None:
            client = socketio.AsyncClient(logger=False, engineio_logger=False, reconnection=False)
        client.reconnection = False
        self._managed_clients.append(client)
        await client.connect(
            f"http://127.0.0.1:{port}{query}",
            socketio_path="ws/socket.io",
            transports=["websocket"],
            auth=auth,
            headers=headers or {},
            wait_timeout=EVENT_TIMEOUT,
        )
        return client

    async def _connect_direct_revocation_clients(
        self,
        port_a: int,
        port_b: int,
    ) -> _RevocationClients:
        """Authenticate by token in the handshake payload: user A twice, user B as control."""
        return await _connect_revocation_clients(
            (
                lambda: self._connect(port_a, auth={"token": "user-a"}),
                lambda: self._connect(port_b, auth={"token": "user-a"}),
                lambda: self._connect(port_b, auth={"token": "user-b"}),
            )
        )

    async def _assert_namespace_rejected(
        self,
        port: int,
        sio: socketio.AsyncServer,
        *,
        auth: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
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
        assert user_a.id is not None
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
            assert saved == {
                "user_id": str(user_a.id),
                "subject": str(user_a.kratos_identity_id),
                "issuer": gateway_signer.issuer,
                "org_id": str(org_a.id),
            }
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

    @pytest.fixture
    def gateway_jwks_http(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> Generator[None]:
        """Serve the signer's public JWKS over the mocked HTTP transport."""
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            yield

    @pytest.mark.parametrize("case", list(_GATEWAY_REJECTIONS))
    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.asyncio
    async def test_gateway_rejects_on_mounted_path_for_the_credential_reason(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        caplog: pytest.LogCaptureFixture,
        case: str,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, org_b, user_b = gateway_tenants
        assert org_a.id is not None
        assert org_b.id is not None
        assert user_a.kratos_identity_id is not None
        assert user_b.kratos_identity_id is not None
        build, reason, token_reason = _GATEWAY_REJECTIONS[case]
        attempt = build(
            _RejectionSeed(
                signer=gateway_signer,
                org_a=str(org_a.id),
                org_b=str(org_b.id),
                subject_a=user_a.kratos_identity_id,
                subject_b=user_b.kratos_identity_id,
            )
        )
        direct_claims = {"sub": DIRECT_SUBJECT_A, "iss": DIRECT_ISSUER, "org_id": str(org_a.id)}
        with (
            patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=direct_claims),
        ):
            await self._assert_namespace_rejected(
                port, sio, auth=attempt.auth, headers=attempt.headers, query=attempt.query
            )
            assert _logged_reasons(caplog, "socketio_connect_rejected") == [reason]
            assert _logged_reasons(caplog, "gateway_token_rejected") == ([token_reason] if token_reason else [])

            # Known-good connection on the same stack: the endpoint and keys work.
            known_good = await self._connect_gateway(
                port, gateway_signer.sign(subject=user_a.kratos_identity_id), str(org_a.id)
            )
            await known_good.disconnect()

    @pytest.mark.asyncio
    async def test_direct_token_maps_opaque_subject_and_ignores_payload_org_override(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
    ) -> None:
        port, sio = direct_server_stack
        # User A belongs to organization B too, so only the token decides the room.
        org_a, user_a, org_b, _user_b = gateway_tenants
        claims = {
            "sub": DIRECT_SUBJECT_A,
            "iss": DIRECT_ISSUER,
            "email": user_a.email,
            "org_id": str(org_a.id),
        }
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims) as verify:
            client = await self._connect(port, auth={"token": "provider-token", "org_id": str(org_b.id)})
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {
                "user_id": str(user_a.id),
                "subject": DIRECT_SUBJECT_A,
                "issuer": DIRECT_ISSUER,
                "org_id": str(org_a.id),
            }
            assert _tenant_rooms(sio, sid) == [f"org:{org_a.id}"]
            verify.assert_awaited_once_with("provider-token", ANY)
        finally:
            await client.disconnect()

    @pytest.mark.asyncio
    async def test_direct_token_without_org_claim_joins_no_tenant_room(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
    ) -> None:
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        claims = {"sub": DIRECT_SUBJECT_A, "iss": DIRECT_ISSUER}
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            client = await self._connect(port, auth={"token": "provider-token", "org_id": str(org_a.id)})
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {
                "user_id": str(user_a.id),
                "subject": DIRECT_SUBJECT_A,
                "issuer": DIRECT_ISSUER,
                "org_id": None,
            }
            assert _tenant_rooms(sio, sid) == []
        finally:
            await client.disconnect()

    @pytest.mark.parametrize(
        "rejection_case",
        [
            pytest.param(({"iss": "https://wrong.example/"}, "invalid_identity"), id="wrong-issuer"),
            pytest.param(({"org_id": "not-a-uuid"}, "invalid_org_id"), id="malformed-org"),
            pytest.param(({"sub": "unmapped-subject"}, "unknown_identity"), id="unmapped-subject"),
        ],
    )
    @pytest.mark.asyncio
    async def test_direct_identity_or_selector_rejections_have_no_socket_effects(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        caplog: pytest.LogCaptureFixture,
        rejection_case: tuple[dict[str, str], str],
    ) -> None:
        claims_override, reason = rejection_case
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        claims = {
            "sub": DIRECT_SUBJECT_A,
            "iss": DIRECT_ISSUER,
            "email": user_a.email,
            "org_id": str(org_a.id),
            **claims_override,
        }
        auth = {"token": "provider-token", "org_id": str(org_a.id)}
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            await self._assert_namespace_rejected(port, sio, auth=auth)
        assert _logged_reasons(caplog, "socketio_connect_rejected") == [reason]
        assert [
            record.__dict__.get("auth_source")
            for record in caplog.records
            if record.message == "socketio_connect_rejected"
        ] == ["ory"]

    @pytest.mark.asyncio
    async def test_direct_refuses_primary_key_lookalike_subject_and_nonmember_org(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        # An unlinked subject equal to a primary key, with that user's email.
        lookalike = {"sub": str(user_a.id), "iss": DIRECT_ISSUER, "email": user_a.email}
        # User B belongs to organization B only.
        nonmember = {"sub": DIRECT_SUBJECT_B, "iss": DIRECT_ISSUER, "org_id": str(org_a.id)}
        for claims, reason in ((lookalike, "unknown_identity"), (nonmember, "not_member")):
            caplog.clear()
            with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
                await self._assert_namespace_rejected(port, sio, auth={"token": "provider-token"})
            assert _logged_reasons(caplog, "socketio_connect_rejected") == [reason]

    @pytest.mark.asyncio
    async def test_direct_identity_query_counts_are_fresh_after_membership_revocation(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        session_maker: async_sessionmaker[AsyncSession],
        count_identity_queries: Callable[[], Any],
    ) -> None:
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.id is not None
        assert org_a.id is not None
        claims = {
            "sub": DIRECT_SUBJECT_A,
            "iss": DIRECT_ISSUER,
            "email": user_a.email,
            "org_id": str(org_a.id),
        }
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            with count_identity_queries() as counts:
                client = await self._connect(port, auth={"token": "provider-token", "org_id": str(org_a.id)})
            assert counts == {"kratos": 0, "provider": 1, "membership": 1}
            await client.disconnect()

            async with session_maker.begin() as session:
                membership = await session.scalar(
                    select(Membership).where(
                        col(Membership.user_id) == user_a.id,
                        col(Membership.organization_id) == org_a.id,
                    )
                )
                assert membership is not None
                await session.delete(membership)

            with count_identity_queries() as revoked_counts:
                await self._assert_namespace_rejected(
                    port,
                    sio,
                    auth={"token": "provider-token", "org_id": str(org_a.id)},
                )
            assert revoked_counts == {"kratos": 0, "provider": 1, "membership": 1}

    @pytest.mark.asyncio
    async def test_gateway_identity_query_counts_are_fresh_after_membership_revocation(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        session_maker: async_sessionmaker[AsyncSession],
        gateway_counting: _GatewayCounting,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.kratos_identity_id is not None
        # COPIER:PROFILE-ORY-BEGIN
        configuration = Settings.model_construct(
            auth_provider_type="ory",
            oathkeeper_jwks_url=gateway_counting.signer.jwks_url,
            oathkeeper_issuer=gateway_counting.signer.issuer,
            oathkeeper_audience=gateway_counting.signer.audience,
            kratos_admin_url="http://kratos.test",
            gateway_policy_token="realtime-policy-test-token-157-long-enough",
        )
        async with session_maker() as policy_session:
            policy_decision = await gateway_policy.check_service_access(
                policy_session,
                configuration,
                user_a.kratos_identity_id,
                "api",
            )
        assert policy_decision.allowed, policy_decision.reason
        # COPIER:PROFILE-ORY-END
        auth = {"org_id": str(org_a.id)}
        headers = _bearer(gateway_counting.signer.sign(subject=user_a.kratos_identity_id))
        with gateway_counting.count_identity_queries() as counts:
            client = await self._connect(port, auth=auth, headers=headers)
        assert counts == {"kratos": 1, "provider": 0, "membership": 1}
        await client.disconnect()

        async with session_maker.begin() as session:
            membership = await session.scalar(
                select(Membership).where(
                    col(Membership.user_id) == user_a.id,
                    col(Membership.organization_id) == org_a.id,
                )
            )
            assert membership is not None
            await session.delete(membership)

        with gateway_counting.count_identity_queries() as revoked_counts:
            await self._assert_namespace_rejected(port, sio, auth=auth, headers=headers)
        assert revoked_counts == {"kratos": 1, "provider": 0, "membership": 1}

        unmapped = _bearer(gateway_counting.signer.sign(subject=uuid4()))
        with gateway_counting.count_identity_queries() as unmapped_counts:
            await self._assert_namespace_rejected(port, sio, auth=auth, headers=unmapped)
        assert unmapped_counts == {"kratos": 1, "provider": 0, "membership": 0}

    @pytest.mark.asyncio
    async def test_direct_handshake_rejects_disabled_identity_and_disabled_owner_tenant(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.id is not None
        assert org_a.id is not None
        claims = {"sub": DIRECT_SUBJECT_A, "iss": DIRECT_ISSUER, "email": user_a.email}
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            async with session_maker.begin() as session:
                stored_user = await session.get(User, user_a.id)
                assert stored_user is not None
                stored_user.enabled = False
            await self._assert_namespace_rejected(port, sio, auth={"token": "provider-token"})

        claims["org_id"] = str(org_a.id)
        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=claims):
            async with session_maker.begin() as session:
                stored_user = await session.get(User, user_a.id)
                stored_org = await session.get(Organization, org_a.id)
                assert stored_user is not None
                assert stored_org is not None
                stored_user.enabled = True
                stored_org.enabled = False
                membership = await session.scalar(
                    select(Membership).where(
                        col(Membership.user_id) == user_a.id,
                        col(Membership.organization_id) == org_a.id,
                    )
                )
                assert membership is not None
                membership.role = MembershipRole.OWNER
            await self._assert_namespace_rejected(
                port,
                sio,
                auth={"token": "provider-token", "org_id": str(org_a.id)},
            )

    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.asyncio
    async def test_gateway_handshake_rejects_disabled_identity_and_disabled_owner_tenant(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert org_a.id is not None
        assert user_a.id is not None
        assert user_a.kratos_identity_id is not None
        auth = {"org_id": str(org_a.id)}
        headers = _bearer(gateway_signer.sign(subject=user_a.kratos_identity_id))
        # Positive control: this handshake is admitted while both flags are set.
        admitted = await self._connect(port, auth=auth, headers=headers)
        await admitted.disconnect()

        async with session_maker.begin() as session:
            stored_user = await session.get(User, user_a.id)
            assert stored_user is not None
            stored_user.enabled = False
        caplog.clear()
        await self._assert_namespace_rejected(port, sio, auth=auth, headers=headers)
        assert _logged_reasons(caplog, "socketio_connect_rejected") == ["unknown_identity"]

        async with session_maker.begin() as session:
            stored_user = await session.get(User, user_a.id)
            stored_org = await session.get(Organization, org_a.id)
            membership = await session.scalar(
                select(Membership).where(
                    col(Membership.user_id) == user_a.id,
                    col(Membership.organization_id) == org_a.id,
                )
            )
            assert stored_user is not None
            assert stored_org is not None
            assert membership is not None
            stored_user.enabled = True
            stored_org.enabled = False
            membership.role = MembershipRole.OWNER
        caplog.clear()
        await self._assert_namespace_rejected(port, sio, auth=auth, headers=headers)
        assert _logged_reasons(caplog, "socketio_connect_rejected") == ["not_member"]

    @pytest.mark.parametrize("disabled", [User, Organization], ids=["account", "organization"])
    @pytest.mark.asyncio
    async def test_direct_idle_sockets_revoke_across_replicas_after_disable(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        gateway_tenants: tuple[Organization, User, Organization, User],
        test_settings_factory: Callable[..., Settings],
        monkeypatch: pytest.MonkeyPatch,
        disabled: type[User | Organization],
    ) -> None:
        """The shared local watcher evicts revoked direct sockets on every replica."""
        org_a, user_a, org_b, user_b = gateway_tenants
        assert org_a.id is not None
        assert org_b.id is not None
        assert user_a.id is not None
        assert user_b.id is not None
        disabled_id = user_a.id if disabled is User else org_a.id
        configuration = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_issuer=DIRECT_ISSUER,
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        monkeypatch.setattr(realtime_revocation, "RENEWAL_INTERVAL_SECONDS", 0.02)
        claims_by_token = {
            "user-a": {
                "sub": DIRECT_SUBJECT_A,
                "iss": DIRECT_ISSUER,
                "email": user_a.email,
                "org_id": str(org_a.id),
            },
            "user-b": {
                "sub": DIRECT_SUBJECT_B,
                "iss": DIRECT_ISSUER,
                "email": user_b.email,
                "org_id": str(org_b.id),
            },
        }

        async def verify(token: str, *_args: object) -> dict[str, Any]:
            return claims_by_token[token]

        with patch("fastapi_template.core.auth.verify_token", new_callable=AsyncMock, side_effect=verify):
            async with (
                _gateway_stack(session_maker, configuration) as (port_a, sio_a),
                _gateway_stack(session_maker, configuration) as (port_b, sio_b),
            ):
                active = await self._connect_direct_revocation_clients(port_a, port_b)
                await _deliver_before_probes(active, (sio_a, sio_b), (org_a.id, org_b.id))

                await _set_enabled(session_maker, disabled, disabled_id, enabled=False)

                await _assert_user_a_evicted(active, (sio_a, sio_b), (org_a.id, org_b.id))
                watcher_a = realtime_server.get_revocation_watcher(sio_a)
                watcher_b = realtime_server.get_revocation_watcher(sio_b)
                assert watcher_a is not None
                assert watcher_b is not None

                await _set_enabled(session_maker, disabled, disabled_id, enabled=True)
                fresh = await self._connect(port_a, auth={"token": "user-a"})
                assert fresh.connected
                assert _tenant_rooms(sio_a, str(fresh.get_sid())) == [f"org:{org_a.id}"]
                await fresh.disconnect()
                await active.clients[2].disconnect()
                assert not watcher_a._tasks
                assert not watcher_a._deadlines
                assert not watcher_b._tasks
                assert not watcher_b._deadlines

    @pytest.mark.parametrize("disabled", [User, Organization], ids=["account", "organization"])
    @pytest.mark.usefixtures("gateway_jwks_http", "fast_renewal")
    @pytest.mark.asyncio
    async def test_gateway_idle_sockets_revoke_across_replicas_after_disable(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_configuration: Settings,
        gateway_signer: GatewayTokenSigner,
        disabled: type[User | Organization],
    ) -> None:
        """Signed-bearer sockets are evicted on every replica after a disable."""
        org_a, user_a, org_b, user_b = gateway_tenants
        assert org_a.id is not None
        assert org_b.id is not None
        assert user_a.id is not None
        assert user_a.kratos_identity_id is not None
        assert user_b.kratos_identity_id is not None
        disabled_id = user_a.id if disabled is User else org_a.id
        token_a = gateway_signer.sign(subject=user_a.kratos_identity_id)
        token_b = gateway_signer.sign(subject=user_b.kratos_identity_id)

        async with (
            _gateway_stack(session_maker, gateway_configuration) as (port_a, sio_a),
            _gateway_stack(session_maker, gateway_configuration) as (port_b, sio_b),
        ):
            active = await _connect_revocation_clients(
                (
                    lambda: self._connect_gateway(port_a, token_a, str(org_a.id)),
                    lambda: self._connect_gateway(port_b, token_a, str(org_a.id)),
                    lambda: self._connect_gateway(port_b, token_b, str(org_b.id)),
                )
            )
            await _deliver_before_probes(active, (sio_a, sio_b), (org_a.id, org_b.id))

            await _set_enabled(session_maker, disabled, disabled_id, enabled=False)

            await _assert_user_a_evicted(active, (sio_a, sio_b), (org_a.id, org_b.id))

    # COPIER:PROFILE-ORY-BEGIN
    @pytest.mark.parametrize(
        ("revocation", "fanout"),
        [
            ("deny", "local"),
            ("deny", "redis"),
            ("deactivate", "local"),
            ("role_loss", "local"),
            ("authority_outage", "local"),
        ],
    )
    @pytest.mark.asyncio
    async def test_idle_gateway_sockets_revoke_across_replicas_within_bound(
        self,
        gateway_revocation_case: _GatewayRevocationCase,
        monkeypatch: pytest.MonkeyPatch,
        redis_url: str,
        revocation: str,
        fanout: str,
    ) -> None:
        """Idle clients lose rooms on both replicas and require a fresh handshake."""
        case = gateway_revocation_case
        if fanout == "redis":
            case = replace(case, configuration=case.configuration.model_copy(update={"redis_url": redis_url}))
        org_a, user_a, org_b, _user_b = case.tenants
        assert org_a.id is not None
        assert org_b.id is not None
        assert user_a.kratos_identity_id is not None
        if revocation == "role_loss":
            await _prepare_role_loss(case)

        async with AsyncExitStack() as stacks:
            port_a, sio_a = await stacks.enter_async_context(_gateway_stack(case.session_maker, case.configuration))
            port_b, sio_b = await stacks.enter_async_context(_gateway_stack(case.session_maker, case.configuration))
            active = await _connect_gateway_revocation_clients(self._connect_gateway, case, port_a, port_b)
            await sio_a.emit("policy-probe", {"phase": "before"}, room=f"org:{org_a.id}")
            # Over Redis one publish already reaches the sockets of both replicas.
            if fanout == "local":
                await sio_b.emit("policy-probe", {"phase": "before"}, room=f"org:{org_a.id}")
            await sio_b.emit("policy-probe", {"phase": "before"}, room=f"org:{org_b.id}")
            await asyncio.wait_for(
                asyncio.gather(*(collector._got_event.wait() for collector in active.collectors)),
                timeout=5,
            )
            assert all(collector.events == [("policy-probe", {"phase": "before"})] for collector in active.collectors)
            await asyncio.sleep(20.25)
            policy_changed_at = await _change_gateway_policy(case, revocation, monkeypatch)
            await asyncio.wait_for(
                asyncio.gather(active.disconnect_events[0].wait(), active.disconnect_events[1].wait()),
                timeout=60,
            )
            revocation_elapsed = asyncio.get_running_loop().time() - policy_changed_at
            assert revocation_elapsed < 60
            assert not active.clients[0].connected
            assert not active.clients[1].connected
            assert active.clients[2].connected
            assert f"org:{org_a.id}" not in _tenant_rooms(sio_a, active.sids[0])
            assert f"org:{org_a.id}" not in _tenant_rooms(sio_b, active.sids[1])
            assert f"org:{org_b.id}" in _tenant_rooms(sio_b, active.sids[2])
            await sio_a.emit("policy-probe", {"phase": "after"}, room=f"org:{org_a.id}")
            await sio_a.emit("policy-probe", {"phase": "after"}, room=f"org:{org_b.id}")
            await sio_b.emit("policy-probe", {"phase": "after"}, room=f"org:{org_b.id}")
            async with asyncio.timeout(EVENT_TIMEOUT):
                while ("policy-probe", {"phase": "after"}) not in active.collectors[2].events:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(NO_EVENT_WAIT)
            for evicted in active.collectors[:2]:
                assert ("policy-probe", {"phase": "after"}) not in evicted.events
            await self._assert_namespace_rejected(
                port_a,
                sio_a,
                auth={"org_id": str(org_a.id)},
                headers=_bearer(case.signer.sign(subject=user_a.kratos_identity_id)),
            )
            await _restore_gateway_policy(case, revocation, monkeypatch)
            fresh = await self._connect_gateway(
                port_a,
                case.signer.sign(subject=user_a.kratos_identity_id),
                str(org_a.id),
            )
            assert fresh.connected
            await fresh.disconnect()

    # COPIER:PROFILE-ORY-END

    @pytest.mark.asyncio
    async def test_authorization_header_is_ignored_without_gateway_trust(
        self,
        direct_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
    ) -> None:
        port, sio = direct_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.id is not None
        direct_claims = {
            "sub": DIRECT_SUBJECT_A,
            "iss": DIRECT_ISSUER,
            "email": user_a.email,
            "org_id": str(org_a.id),
        }

        with (
            patch(
                "fastapi_template.core.auth.verify_token",
                new_callable=AsyncMock,
                return_value=direct_claims,
            ) as direct_verify,
            patch("fastapi_template.core.auth.verify_gateway_token", new_callable=AsyncMock) as gateway_verify,
        ):
            client = await self._connect(
                port,
                auth={"token": "provider-token"},
                headers={"Authorization": "Basic ignored-when-gateway-trust-is-absent"},
            )
        try:
            sid = client.get_sid()
            assert await sio.get_session(sid) == {
                "user_id": str(user_a.id),
                "subject": DIRECT_SUBJECT_A,
                "issuer": DIRECT_ISSUER,
                "org_id": str(org_a.id),
            }
            assert _tenant_rooms(sio, sid) == [f"org:{org_a.id}"]
            direct_verify.assert_awaited_once_with("provider-token", ANY)
            gateway_verify.assert_not_awaited()
        finally:
            await client.disconnect()

    @pytest.mark.asyncio
    async def test_configured_gateway_rejection_does_not_fall_back_to_direct_token(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.id is not None
        assert user_a.kratos_identity_id is not None
        direct_claims = {"sub": DIRECT_SUBJECT_A, "iss": DIRECT_ISSUER, "email": user_a.email, "org_id": str(org_a.id)}
        bad_gateway_token = gateway_signer.sign(
            subject=user_a.kratos_identity_id,
            claims={"aud": "wrong-audience"},
        )
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        with (
            patch("fastapi_template.core.auth.http_client", return_value=mock_client),
            patch(
                "fastapi_template.core.auth.verify_token", new_callable=AsyncMock, return_value=direct_claims
            ) as direct_verify,
        ):
            await self._assert_namespace_rejected(
                port,
                sio,
                auth={"token": "valid-provider-token"},
                headers={"Authorization": f"Bearer {bad_gateway_token}"},
            )
        direct_verify.assert_not_awaited()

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
        direct_claims = {
            "sub": DIRECT_SUBJECT_B,
            "iss": DIRECT_ISSUER,
            "email": user_b.email,
            "org_id": str(org_b.id),
        }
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
                "user_id": str(user_a.id),
                "subject": str(user_a.kratos_identity_id),
                "issuer": gateway_signer.issuer,
                "org_id": str(org_a.id),
            }
            assert _tenant_rooms(sio, sid) == [f"org:{org_a.id}"]
            direct_verify.assert_not_awaited()
        finally:
            await client.disconnect()

    # COPIER:PROFILE-ORY-BEGIN
    async def _renewal_case(
        self, case: _GatewayRevocationCase
    ) -> tuple[SocketRevocationWatcher, SocketPolicySnapshot]:
        """A watcher and the snapshot a fresh admission of user A would hold."""
        org_a, user_a, _org_b, _user_b = case.tenants
        assert org_a.id is not None
        assert user_a.id is not None
        assert user_a.kratos_identity_id is not None
        async with case.session_maker() as session:
            decision = await gateway_policy.check_service_access(
                session, case.configuration, user_a.kratos_identity_id, "api"
            )
        assert decision.allowed, decision.reason
        snapshot = SocketPolicySnapshot(
            subject_id=user_a.kratos_identity_id,
            user_id=user_a.id,
            org_id=org_a.id,
            revisions=(decision.subject_revision, decision.service_revision, decision.pair_revision),
            successful_check_started=check_clock(),
        )
        watcher = SocketRevocationWatcher(MagicMock(), case.session_maker, case.configuration)
        return watcher, snapshot

    @pytest.mark.parametrize("change", ["none", "deny_restore", "other_service_deny", "membership", "mapping"])
    @pytest.mark.asyncio
    async def test_renewal_revalidates_revisions_mapping_and_membership(
        self, gateway_revocation_case: _GatewayRevocationCase, change: str
    ) -> None:
        case = gateway_revocation_case
        org_a, user_a, _org_b, _user_b = case.tenants
        assert user_a.kratos_identity_id is not None
        watcher, snapshot = await self._renewal_case(case)
        subject_id = await _gateway_subject_record_id(case, user_a.kratos_identity_id)
        if change in {"deny_restore", "other_service_deny"}:
            service = "api" if change == "deny_restore" else "reports"
            async with case.operators.operator_a() as session, session.begin():
                await gateway_provisioning.enroll_service(session, service)
                await gateway_provisioning.set_subject_service_deny(session, subject_id, service, denied=True)
                await gateway_provisioning.set_subject_service_deny(session, subject_id, service, denied=False)
        elif change == "membership":
            async with case.session_maker.begin() as session:
                membership = await session.scalar(
                    select(Membership).where(
                        col(Membership.user_id) == user_a.id, col(Membership.organization_id) == org_a.id
                    )
                )
                assert membership is not None
                await session.delete(membership)
        elif change == "mapping":
            async with case.session_maker.begin() as session:
                previous = await session.get(User, user_a.id)
                assert previous is not None
                previous.kratos_identity_id = None
                await session.flush()
                session.add(
                    User(email="relinked@example.com", name="Relinked", kratos_identity_id=user_a.kratos_identity_id)
                )

        expected = None if change in {"none", "other_service_deny"} else "policy_changed"
        assert await watcher._revocation_reason(snapshot) == expected

    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.asyncio
    async def test_client_disconnect_cancels_its_policy_checker(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.kratos_identity_id is not None
        watcher = realtime_server.get_revocation_watcher(sio)
        assert watcher is not None
        client = await self._connect_gateway(
            port, gateway_signer.sign(subject=user_a.kratos_identity_id), str(org_a.id)
        )
        [task] = watcher._tasks.values()

        await client.disconnect()

        async with asyncio.timeout(EVENT_TIMEOUT):
            while not task.done():
                await asyncio.sleep(0.05)
        assert task.cancelled()
        assert not watcher._tasks

    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.asyncio
    async def test_failed_watcher_registration_leaves_no_room_or_checker(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.kratos_identity_id is not None
        watcher = realtime_server.get_revocation_watcher(sio)
        assert watcher is not None

        async def refuse(*_args: object) -> None:
            raise SocketRevocationWatcherClosedError

        monkeypatch.setattr(watcher, "watch", refuse)

        with pytest.raises(SocketIOConnectionError):
            await self._connect_gateway(port, gateway_signer.sign(subject=user_a.kratos_identity_id), str(org_a.id))

        assert not watcher._tasks
        assert not [room for room in sio.manager.rooms.get("/", {}) if str(room).startswith("org:")]

    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.asyncio
    async def test_disconnect_during_admission_leaves_no_room_or_checker(
        self,
        gateway_server_stack: tuple[int, socketio.AsyncServer],
        gateway_tenants: tuple[Organization, User, Organization, User],
        gateway_signer: GatewayTokenSigner,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        port, sio = gateway_server_stack
        org_a, user_a, _org_b, _user_b = gateway_tenants
        assert user_a.kratos_identity_id is not None
        watcher = realtime_server.get_revocation_watcher(sio)
        assert watcher is not None
        check = gateway_policy.check_service_access

        async def disconnect_meanwhile(
            session: AsyncSession, configuration: Settings, subject_id: UUID, service_id: str
        ) -> gateway_policy.GatewayPolicyDecision:
            decision = await check(session, configuration, subject_id, service_id)
            [pending] = [sid for sid, _eio_sid in sio.manager.get_participants("/", None)]
            await sio.disconnect(pending)
            return decision

        monkeypatch.setattr(realtime_server, "check_service_access", disconnect_meanwhile)

        with suppress(SocketIOConnectionError):
            await self._connect_gateway(port, gateway_signer.sign(subject=user_a.kratos_identity_id), str(org_a.id))
        await asyncio.sleep(NO_EVENT_WAIT)

        assert not watcher._tasks
        assert not watcher._deadlines
        assert not [room for room in sio.manager.rooms.get("/", {}) if str(room).startswith("org:")]

    @pytest.mark.usefixtures("gateway_jwks_http")
    @pytest.mark.parametrize("disconnect_point", ["room_entry", "session_save", "watch_registration"])
    @pytest.mark.asyncio
    async def test_disconnect_during_admission_cannot_finish_it(
        self,
        gateway_disconnect_context: _GatewayDisconnectContext,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        disconnect_point: str,
    ) -> None:
        port, sio = gateway_disconnect_context.server_stack
        org_a, user_a, _org_b, _user_b = gateway_disconnect_context.tenants
        assert org_a.id is not None
        assert user_a.kratos_identity_id is not None
        watcher = realtime_server.get_revocation_watcher(sio)
        assert watcher is not None
        caplog.set_level("INFO", logger=realtime_server.__name__)
        healthy = await self._connect_gateway(
            port, gateway_disconnect_context.signer.sign(subject=user_a.kratos_identity_id), str(org_a.id)
        )
        healthy_sid = healthy.get_sid()
        healthy_task = watcher._tasks[healthy_sid]
        # Positive control: the capture sees the event the refused socket must not emit.
        assert any(
            record.message == "socketio_connected" and record.__dict__.get("sid") == healthy_sid
            for record in caplog.records
        )
        disconnected_sids: list[str] = []

        if disconnect_point == "room_entry":
            resolve_user = realtime_server._resolve_gateway_user

            async def disconnect_before_room(
                sid: str, identity: _VerifiedIdentity, org_id: UUID, context: _ConnectionContext
            ) -> UUID | None:
                user_id = await resolve_user(sid, identity, org_id, context)
                disconnected_sids.append(sid)
                await sio.disconnect(sid)
                return user_id

            monkeypatch.setattr(realtime_server, "_resolve_gateway_user", disconnect_before_room)
        elif disconnect_point == "session_save":
            save_session = sio.save_session

            async def disconnect_after_save(sid: str, saved: dict[str, Any], namespace: str = "/") -> None:
                await save_session(sid, saved, namespace=namespace)
                disconnected_sids.append(sid)
                await sio.disconnect(sid, namespace=namespace)

            monkeypatch.setattr(sio, "save_session", disconnect_after_save)
        else:
            watch = watcher.watch

            async def disconnect_during_watch(sid: str, snapshot: SocketPolicySnapshot) -> None:
                disconnected_sids.append(sid)
                await sio.disconnect(sid)
                await watch(sid, snapshot)

            monkeypatch.setattr(watcher, "watch", disconnect_during_watch)

        caplog.clear()
        with pytest.raises(SocketIOConnectionError):
            await self._connect_gateway(
                port, gateway_disconnect_context.signer.sign(subject=user_a.kratos_identity_id), str(org_a.id)
            )
        assert len(disconnected_sids) == 1
        target_sid = disconnected_sids[0]
        assert target_sid != healthy_sid
        assert set(watcher._tasks) == {healthy_sid}
        assert set(watcher._deadlines) == {healthy_sid}
        assert target_sid not in [sid for sid, _eio_sid in sio.manager.get_participants("/", f"org:{org_a.id}")]
        assert not any(record.message == "socketio_connected" for record in caplog.records)

        await healthy.disconnect()
        async with asyncio.timeout(EVENT_TIMEOUT):
            while not healthy_task.done():
                await asyncio.sleep(0.05)
        assert healthy_task.cancelled()
        assert not watcher._tasks
        assert not watcher._deadlines

    # COPIER:PROFILE-ORY-END
