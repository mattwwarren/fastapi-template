"""Observation and private fixture control, mounted only into gate application containers.

As ``observed_app`` it serves the generated application unchanged and records
what the real components did: requests, policy decisions, socket admissions,
room changes, deliveries and disconnects. Records stay in a container-local file
and hold raw identifiers, so only the collector reads them. As a script it runs
one fixture command read from standard input, using the reference flow helpers.

Every record carries ``CLOCK_MONOTONIC``, which all containers of one host share.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import secrets
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import parse_qsl, urlsplit

if TYPE_CHECKING:
    import httpx
    import jwt
    import socketio

# A tmpfs the gate's Compose override mounts for these records alone.
OBSERVATIONS = Path("/gate-state/observations.jsonl")
POLICY_PATH = "/_admin/internal/check-service"
SOCKET_EVENT_PREFIX = "2"
SOCKET_NAMESPACE = "/"
# The gateway's published identity, held apart from the application's verifier settings
# so a misconfigured replica cannot change what counts as evidence.
GATEWAY_JWKS_URL = "http://oathkeeper:4456/.well-known/jwks.json"
GATEWAY_ISSUER = "http://oathkeeper:4456/"
GATEWAY_AUDIENCE = "api"
SIGNING_ALGORITHM = "RS256"
SOCKET_REPLY_SECONDS = 10
VERIFIED = "verified"

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
Application = Callable[[Scope, Receive, Send], Awaitable[None]]


class _EnginePacket(Protocol):
    data: object


def record(kind: str, **fields: object) -> None:
    entry = {"kind": kind, "at": time.monotonic(), "replica": os.environ.get("GATE_REPLICA", "replica-a"), **fields}
    with OBSERVATIONS.open("a", encoding="utf-8") as output:
        output.write(json.dumps(entry, default=str) + "\n")


@functools.cache
def _jwks_client() -> jwt.PyJWKClient:
    client: jwt.PyJWKClient = import_module("jwt").PyJWKClient(GATEWAY_JWKS_URL)
    return client


def _verify_bearer(authorization: str) -> tuple[dict[str, object], str | None]:
    """Check the proxy's bearer against the public JWKS; an unverified claim is never returned."""
    jwt = import_module("jwt")
    evidence: dict[str, object] = {"alg": None, "kid": None, "iss": None, "aud": None}
    if not authorization.startswith("Bearer "):
        return evidence | {"outcome": "no_bearer"}, None
    token = authorization.removeprefix("Bearer ")
    try:
        header = jwt.get_unverified_header(token)
        claims = jwt.decode(
            token,
            _jwks_client().get_signing_key_from_jwt(token).key,
            algorithms=[SIGNING_ALGORITHM],
            issuer=GATEWAY_ISSUER,
            audience=GATEWAY_AUDIENCE,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as error:
        return evidence | {"outcome": type(error).__name__}, None
    verified: dict[str, object] = {
        "alg": header["alg"],
        "kid": header["kid"],
        "iss": claims["iss"],
        "aud": claims["aud"],
        "outcome": VERIFIED,
    }
    return verified, str(claims["sub"])


def _record_signing(scope: Scope) -> str | None:
    """Record what credential reached the application on one protected request."""
    headers = scope.get("headers", [])
    values = {
        name: [value.decode("latin-1") for key, value in headers if key.lower() == name.encode() and value]
        for name in ("authorization", "x-user-id", "x-session-token", "cookie")
    }
    # Public routes blank both, and only the gateway sets either.
    if not values["authorization"] and not values["x-user-id"]:
        return None
    evidence, subject = _verify_bearer(_header(scope, b"authorization") or "")
    record(
        "signing",
        **evidence,
        subject=subject,
        subject_matches=subject is not None and values["x-user-id"] == [subject],
        session_credential=bool(values["x-session-token"] or values["cookie"]),
    )
    return subject


def _header(scope: Scope, name: bytes) -> str | None:
    values = [value.decode("latin-1") for key, value in scope.get("headers", []) if key.lower() == name]
    return values[0] if len(values) == 1 and values[0] else None


class HttpObserver:
    """Record each response beside the gateway identity and selector that reached the app."""

    def __init__(self, application: Application) -> None:
        self.application = application

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await self._upgrade(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        request_started_at = time.monotonic()
        body = bytearray()
        status: list[int] = []
        policy = scope["path"] == POLICY_PATH

        async def observed_receive() -> MutableMapping[str, Any]:
            message = await receive()
            if policy and message["type"] == "http.request":
                body.extend(message.get("body", b""))
            return message

        async def observed_send(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status.append(message["status"])
            await send(message)

        if not policy and not scope["path"].startswith("/_admin"):
            _record_signing(scope)
        await self.application(scope, observed_receive, observed_send)
        code = status[0] if status else 0
        if policy:
            decision = json.loads(body or b"{}")
            record(
                "policy",
                at=request_started_at,
                subject=decision.get("subject"),
                service=decision.get("service_id"),
                status=code,
            )
        elif not scope["path"].startswith("/ws/"):
            record(
                "http",
                path=scope["path"],
                query=scope.get("query_string", b"").decode("latin-1"),
                status=code,
                subject=_header(scope, b"x-user-id"),
                organization=_header(scope, b"x-selected-org"),
            )

    async def _upgrade(self, scope: Scope, receive: Receive, send: Send) -> None:
        subject = _record_signing(scope)

        async def observed_send(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "websocket.accept":
                record("upgrade", subject=subject)
            await send(message)

        await self.application(scope, receive, observed_send)


def _observe_sockets(server: socketio.AsyncServer) -> None:
    """Wrap the real server calls; every wrapper delegates and changes no decision."""
    # Typed loosely on purpose: the observers replace attributes of the live server.
    sio: Any = server
    trigger = sio._trigger_event
    leave = sio.manager.basic_leave_room
    enter = sio.enter_room
    deliver = sio._send_eio_packet

    async def observed_trigger(event: str, namespace: str, *args: object) -> object:
        if event == "connect":
            sid, environ = args[0], args[1]
            auth = next((item for item in args[2:] if isinstance(item, dict)), {})
            evidence, subject = _verify_bearer(str(cast(dict[str, Any], environ).get("HTTP_AUTHORIZATION", "")))
            outcome = False
            saved: object = None
            try:
                result = await trigger(event, namespace, *args)
                outcome = result is not False
                if outcome:
                    # Read before anything else can run; a session already gone stays unread.
                    with contextlib.suppress(KeyError):
                        saved = await sio.get_session(sid, namespace=namespace)
                return result
            finally:
                record(
                    "connect",
                    sid=sid,
                    subject=subject,
                    issuer=evidence["iss"],
                    organization=auth.get("org_id"),
                    accepted=outcome,
                    session=saved,
                )
        if event == "disconnect":
            sid = args[0]
            record("disconnect", sid=sid, reason=str(args[1]) if len(args) > 1 else None)
        return await trigger(event, namespace, *args)

    async def observed_enter(sid: str, room: str, namespace: str | None = None) -> None:
        await enter(sid, room, namespace=namespace)
        record("enter", sid=sid, room=room)

    def observed_leave(sid: str, namespace: str, room: str | None) -> object:
        if room and room.startswith("org:"):
            record("leave", sid=sid, room=room)
        return leave(sid, namespace, room)

    async def observed_deliver(eio_sid: str, eio_pkt: _EnginePacket) -> object:
        sid = sio.manager.sid_from_eio_sid(eio_sid, SOCKET_NAMESPACE)
        data = eio_pkt.data
        if sid and isinstance(data, str) and data.startswith(SOCKET_EVENT_PREFIX):
            payload = json.loads(data[data.index("[") :])
            record("delivery", sid=sid, event=payload[0], payload=payload[1] if len(payload) > 1 else None)
        return await deliver(eio_sid, eio_pkt)

    sio._trigger_event = observed_trigger
    sio.enter_room = observed_enter
    sio.manager.basic_leave_room = observed_leave
    sio._send_eio_packet = observed_deliver


def _observe_evictions(revocation_watcher: object) -> None:
    """Record why the watcher evicted each socket; every cause disconnects alike."""
    # Typed loosely on purpose: the observer replaces an attribute of the live watcher.
    watcher: Any = revocation_watcher
    evict = watcher._evict

    async def observed_evict(sid: str, reason: str, elapsed: float) -> None:
        record("eviction", sid=sid, reason=reason)
        await evict(sid, reason, elapsed)

    watcher._evict = observed_evict


def _observe_direct_path(module: ModuleType) -> None:
    """Record any admission that falls through to the direct-provider verifier."""
    # Typed loosely on purpose: the observer replaces an attribute of the live module.
    server: Any = module
    direct = server._connect_direct

    async def observed_direct(sid: str, *args: object) -> object:
        record("direct_verify", sid=sid)
        return await direct(sid, *args)

    server._connect_direct = observed_direct


def observed_app() -> Application:
    """Build the generated application with observers around its real components."""
    package = os.environ["PROJECT_SLUG"]
    sys.path.insert(0, os.getcwd())
    application = import_module(f"{package}.main").create_app()
    server: Any = import_module(f"{package}.realtime.server")
    _observe_direct_path(server)
    initialize = server.init_sio

    def observed_init(*args: object, **kwargs: object) -> object:
        sockets = initialize(*args, **kwargs)
        _observe_sockets(server.get_sio())
        _observe_evictions(server.get_revocation_watcher(server.get_sio()))
        return sockets

    # The application creates its Socket.IO server during startup.
    server.init_sio = observed_init
    return HttpObserver(application)


def observed_machine_app() -> Application:
    """Observe the real private machine factory separately from public replicas."""
    package = os.environ["PROJECT_SLUG"]
    sys.path.insert(0, os.getcwd())
    application = import_module(f"{package}.machine_api").create_machine_app()
    return HttpObserver(application)


# ---------------------------------------------------------------------------
# Private fixture commands
# ---------------------------------------------------------------------------


@functools.cache
def _flows() -> tuple[ModuleType, ModuleType]:
    sys.path[:0] = ["/app/scripts", "/app"]
    return import_module("ory_flows"), import_module("ory_gateway_flows")


def _models() -> SimpleNamespace:
    package = os.environ["PROJECT_SLUG"]

    return SimpleNamespace(
        organization=import_module(f"{package}.models.organization").Organization,
        membership=import_module(f"{package}.models.membership").Membership,
        user=import_module(f"{package}.models.user").User,
    )


async def _join_organizations(identity_id: str, organizations: dict[str, str]) -> dict[str, object]:
    """Commit the run's organizations and the invitee's memberships."""
    sqlalchemy = import_module("sqlalchemy")
    asyncio_orm = import_module("sqlalchemy.ext.asyncio")
    models = _models()
    engine = asyncio_orm.create_async_engine(os.environ["DATABASE_URL"])
    joined: dict[str, object] = {}
    try:
        async with asyncio_orm.AsyncSession(engine) as session, session.begin():
            user = (
                await session.execute(
                    sqlalchemy.select(models.user).where(models.user.kratos_identity_id == identity_id)
                )
            ).scalar_one()
            for name, role in organizations.items():
                organization = (
                    await session.execute(
                        sqlalchemy.select(models.organization).where(models.organization.name == name)
                    )
                ).scalar_one_or_none()
                if organization is None:
                    organization = models.organization(name=name)
                    session.add(organization)
                    await session.flush()
                if role:
                    session.add(models.membership(user_id=user.id, organization_id=organization.id, role=role))
                joined[name] = str(organization.id)
            joined_user = str(user.id)
    finally:
        await engine.dispose()
    return {"user_id": joined_user, "organizations": joined}


def _invitation(request: dict[str, Any]) -> SimpleNamespace:
    _, gateway = _flows()
    invitation: SimpleNamespace = gateway.Invitation(
        request["email"], request["subject_id"], request["identity_id"], "", ""
    )
    return invitation


def _command_enroll(_request: dict[str, Any]) -> dict[str, object]:
    flows, gateway = _flows()
    for service in (flows.API_SERVICE, gateway.REPORTS_SERVICE):
        flows._operator(flows.OperatorCommand.ENROLL, service)
    return {"enrolled": True}


def _command_user(request: dict[str, Any]) -> dict[str, object]:
    """Invite, activate, verify and map one user, then join their organizations."""
    flows, gateway = _flows()
    invitation = gateway._invite(request["email"])
    gateway._accept_invitation(invitation, request["password"])
    gateway._verify_email(invitation.email)
    flows._operator(flows.OperatorCommand.ACTIVATE, invitation.subject_id)
    flows._operator(flows.OperatorCommand.MAP_USER, invitation.subject_id)
    membership = asyncio.run(_join_organizations(invitation.identity_id, request.get("organizations", {})))
    return {"subject_id": invitation.subject_id, "identity_id": invitation.identity_id, **membership}


def _command_invite(request: dict[str, Any]) -> dict[str, object]:
    """Issue an invitation and leave it for a client to redeem."""
    _, gateway = _flows()
    invitation = gateway._invite(request["email"])
    return {
        "subject_id": invitation.subject_id,
        "identity_id": invitation.identity_id,
        "recovery_link": invitation.recovery_link,
        "recovery_code": invitation.recovery_code,
    }


def _command_finish(request: dict[str, Any]) -> dict[str, object]:
    """Verify, activate and map an invitee; a client redeems the invitation later.

    Activation requires a password, so the identity first gets a random one that
    nobody keeps. The client's redemption replaces it.
    """
    flows, _ = _flows()
    with flows.api_client(flows.KRATOS_ADMIN) as admin:
        path = f"/admin/identities/{request['identity_id']}"
        identity = admin.get(path).raise_for_status().json()
        update = {key: identity[key] for key in ("schema_id", "state", "traits")}
        update["credentials"] = {"password": {"config": {"password": secrets.token_urlsafe(32)}}}
        admin.put(path, json=update).raise_for_status()
        flows._verify_address(admin, request["identity_id"])
    flows._operator(flows.OperatorCommand.ACTIVATE, request["subject_id"])
    flows._operator(flows.OperatorCommand.MAP_USER, request["subject_id"])
    return asyncio.run(_join_organizations(request["identity_id"], request.get("organizations", {})))


def _command_redeem(request: dict[str, Any]) -> dict[str, object]:
    """Spend one invitation so a client can prove it cannot be replayed."""
    _, gateway = _flows()
    invitation = gateway.Invitation(
        request["email"],
        request["subject_id"],
        request["identity_id"],
        request["recovery_link"],
        request["recovery_code"],
    )
    gateway._accept_invitation(invitation, request["password"])
    return {"redeemed": True}


def _command_recovery_link(request: dict[str, Any]) -> dict[str, object]:
    flows, _ = _flows()
    with flows.api_client(flows.KRATOS_ADMIN) as admin:
        created = admin.post("/admin/recovery/link", json={"identity_id": request["identity_id"]})
    if not created.is_success:
        flows.fail(f"Kratos refused to create a recovery link with HTTP {created.status_code}")
    return {"recovery_link": created.json()["recovery_link"]}


def _command_disabled(request: dict[str, Any]) -> dict[str, object]:
    flows, _ = _flows()
    with flows.api_client(flows.KRATOS_ADMIN) as admin:
        identity_id = flows.create_identity(admin, request["email"], request["password"], None, "inactive")
    return {"identity_id": identity_id}


def _command_transition(request: dict[str, Any]) -> dict[str, object]:
    """Revoke or restore one subject-service pair and prove exactly that commit."""
    flows, gateway = _flows()
    invitation = _invitation(request)
    service, denied = request["service"], bool(request["denied"])
    before = gateway._policy_pair_snapshot(invitation, service)
    command = flows.OperatorCommand.REVOKE if denied else flows.OperatorCommand.RESTORE
    started = time.monotonic()
    flows._operator(command, service, invitation.subject_id)
    finished = time.monotonic()
    after = gateway._policy_pair_snapshot(invitation, service)
    gateway._require_pair_transition(before, after, denied=denied, label=f"{service} transition")
    return {
        "started": started,
        "finished": finished,
        "revision": after.pair_revision,
        "subject_revision": after.subject_revision,
        "service_revision": after.service_revision,
    }


def _command_snapshot(request: dict[str, Any]) -> dict[str, object]:
    _, gateway = _flows()
    pair = gateway._policy_pair_snapshot(_invitation(request), request["service"])
    return {
        "denied": pair.denied,
        "revision": pair.pair_revision,
        "subject_revision": pair.subject_revision,
        "service_revision": pair.service_revision,
    }


def _command_sessions(request: dict[str, Any]) -> dict[str, object]:
    """Count the identity's active sessions, revoking them all when asked."""
    flows, _ = _flows()
    path = f"/admin/identities/{request['identity_id']}/sessions"
    with flows.api_client(flows.KRATOS_ADMIN) as admin:
        if request.get("revoke"):
            revoked = admin.delete(path)
            if revoked.status_code != flows.HTTP_NO_CONTENT:
                flows.fail(f"Kratos session revocation returned HTTP {revoked.status_code}")
        listed = admin.get(path, params={"active": "true"})
        if listed.status_code != flows.HTTP_OK:
            flows.fail(f"Kratos session listing returned HTTP {listed.status_code}")
        sessions = listed.json() or []
    return {"active": sum(1 for session in sessions if session.get("active"))}


def _command_receipts(_request: dict[str, Any]) -> dict[str, object]:
    _, gateway = _flows()
    return {"receipts": gateway._receipts()}


def _command_reports_control(request: dict[str, Any]) -> dict[str, object]:
    """An allowed subject reaches reports once with no credential forwarded."""
    flows, gateway = _flows()
    with flows.api_client(flows.KRATOS_PUBLIC) as browser:
        flows.login(browser, request["email"], request["password"])
        cookie = flows._session_cookie(browser)
    before = gateway._receipts()
    gateway._expect_reports(cookie, flows.HTTP_OK, "reports control")
    return {"receipts_added": gateway._receipts() - before}


def _command_rejected_sessions(request: dict[str, Any]) -> dict[str, object]:
    """Probe the edge with one user's live sessions, then expired and unknown credentials."""
    flows, _ = _flows()
    origin = f"https://ory-gateway.test:{os.environ['ORY_EDGE_PORT']}"

    def probe(gateway: httpx.Client, name: str, value: str) -> int:
        response = gateway.get("/api/users", headers={"Origin": origin, name: value})
        return int(response.status_code)

    with flows.api_client(flows.KRATOS_PUBLIC) as browser, flows.api_client(flows.KRATOS_PUBLIC) as native:
        flows.login(browser, request["email"], request["password"])
        cookie = f"ory_kratos_session={flows._session_cookie(browser)}"
        bearer = f"Bearer {flows.native_login(native, request['email'], request['password'])[0]}"
    with flows.edge_client() as gateway:
        statuses: dict[str, object] = {
            "live_cookie": probe(gateway, "Cookie", cookie),
            "live_bearer": probe(gateway, "Authorization", bearer),
        }
        time.sleep(request["expiry_seconds"])
        statuses |= {
            "expired_cookie": probe(gateway, "Cookie", cookie),
            "expired_bearer": probe(gateway, "Authorization", bearer),
            "unknown_cookie": probe(gateway, "Cookie", f"ory_kratos_session={secrets.token_urlsafe(32)}"),
            "unknown_bearer": probe(gateway, "Authorization", f"Bearer {secrets.token_urlsafe(32)}"),
        }
    return statuses


def _command_credential_queries(request: dict[str, Any]) -> dict[str, object]:
    """Put real and sentinel credentials in queries and Referers through the edge.

    Returns every value no service log may carry.
    """
    flows, _ = _flows()
    origin = f"https://ory-gateway.test:{os.environ['ORY_EDGE_PORT']}"
    sentinel = f"sentinel{secrets.token_hex(8)}"
    referer = {"Origin": origin, "Referer": f"{origin}/recovery?code={sentinel}"}
    accept = referer | {"Accept": "application/json"}
    with flows.api_client(flows.KRATOS_PUBLIC) as browser, flows.api_client(flows.KRATOS_PUBLIC) as native:
        flows.login(browser, request["email"], request["password"])
        cookie = flows._session_cookie(browser)
        bearer = flows.native_login(native, request["email"], request["password"])[0]
        with flows.edge_client() as gateway:
            signed_in = referer | {"Cookie": f"ory_kratos_session={cookie}"}
            for path, headers in (
                ("/api/users", signed_in),
                ("/api/users", referer | {"Authorization": f"Bearer {bearer}"}),
                ("/api/users", referer),
                ("/api/health", referer),
                ("/api/reports", signed_in),
                ("/api/unmatched", signed_in),
                ("/ws/socket.io/", signed_in),
                ("/recovery", referer),
            ):
                gateway.get(
                    path, params={"logout_token": sentinel, "EIO": "4", "transport": "polling"}, headers=headers
                )
        native.get(request["recovery_link"], headers=accept)
        native.get("/self-service/recovery", params={"flow": sentinel, "code": sentinel}, headers=accept)
        logout = browser.get("/self-service/logout/browser", headers=accept).raise_for_status().json()
        browser.get("/self-service/logout", params={"token": logout["logout_token"]}, headers=accept)
    link = dict(parse_qsl(urlsplit(request["recovery_link"]).query))
    return {"values": [sentinel, cookie, bearer, logout["logout_token"], link["token"]]}


def _connect_outcome(packets: list[str]) -> str | None:
    """Read the namespace verdict from Socket.IO packets, ignoring heartbeats."""
    for packet in packets:
        if packet.startswith("40"):
            return "admitted"
        if packet.startswith("44"):
            return "denied"
    return None


@contextlib.asynccontextmanager
async def _namespace_socket(headers: dict[str, str], connect_packet: str) -> AsyncIterator[tuple[Any, str]]:
    """One websocket through the edge, open with its namespace verdict until the block ends.

    The asyncio client on purpose: websockets' threaded client reads and writes one
    TLS socket from two threads, which now and then loses the upgrade request under
    TLS 1.3, so the edge never sees it and the handshake times out.
    """
    client = import_module("websockets.asyncio.client")
    context = import_module("ssl").create_default_context(cafile="/etc/ory-config/ory-edge-ca.pem")
    url = f"wss://ory-gateway.test:{os.environ['ORY_EDGE_PORT']}/ws/socket.io/?EIO=4&transport=websocket"
    async with client.connect(url, ssl=context, additional_headers=headers) as connection:
        async with asyncio.timeout(SOCKET_REPLY_SECONDS):
            await connection.recv()
        await connection.send(connect_packet)
        outcome = None
        while outcome is None:
            async with asyncio.timeout(SOCKET_REPLY_SECONDS):
                outcome = _connect_outcome([str(await connection.recv())])
        yield connection, outcome


async def _websocket_connect(headers: dict[str, str], connect_packet: str) -> str:
    async with _namespace_socket(headers, connect_packet) as (_, outcome):
        return outcome


async def _hold_until_disconnected(headers: dict[str, str], connect_packet: str, seconds: float) -> str:
    """Keep one admitted socket answering heartbeats until the server disconnects it.

    The server ends the namespace with a ``41`` packet and leaves closing the
    transport to the client, as every Socket.IO client does.
    """
    exceptions = import_module("websockets.exceptions")
    deadline = asyncio.get_running_loop().time() + seconds
    async with _namespace_socket(headers, connect_packet) as (connection, outcome):
        if outcome != "admitted":
            return outcome
        try:
            async with asyncio.timeout_at(deadline):
                while (packet := str(await connection.recv())) != "41":
                    if packet == "2":
                        await connection.send("3")
        except exceptions.ConnectionClosed:
            return "closed"
        except TimeoutError:
            return "held"
    return "disconnected"


def _polling_connect(headers: dict[str, str], connect_packet: str) -> str:
    flows, _ = _flows()
    path = "/ws/socket.io/"
    params = {"EIO": "4", "transport": "polling"}
    with flows.edge_client() as gateway:
        opened = gateway.get(path, params=params, headers=headers)
        opened.raise_for_status()
        params["sid"] = json.loads(opened.text.removeprefix("0"))["sid"]
        post = headers | {"Content-Type": "text/plain"}
        gateway.post(path, params=params, headers=post, content=connect_packet).raise_for_status()
        while (
            outcome := _connect_outcome(gateway.get(path, params=params, headers=headers).text.split("\x1e"))
        ) is None:
            pass
        # Close the Engine.IO session so no abandoned poller stays in a room.
        gateway.post(path, params=params, headers=post, content="1")
    return outcome


def _socket_headers(request: dict[str, Any]) -> dict[str, str]:
    """Log one user in and return the headers a browser would connect with."""
    flows, _ = _flows()
    with flows.api_client(flows.KRATOS_PUBLIC) as browser:
        flows.login(browser, request["email"], request["password"])
        cookie = f"ory_kratos_session={flows._session_cookie(browser)}"
    return {"Origin": f"https://ory-gateway.test:{os.environ['ORY_EDGE_PORT']}", "Cookie": cookie}


def _command_socket_connect(request: dict[str, Any]) -> dict[str, object]:
    """CONNECT through the proxy with each auth payload, over each requested transport."""
    headers = _socket_headers(request)
    connectors: dict[str, Callable[[dict[str, str], str], str]] = {
        "websocket": lambda *arguments: asyncio.run(_websocket_connect(*arguments)),
        "polling": _polling_connect,
    }
    outcomes: dict[str, object] = {}
    for name, auth in request["attempts"].items():
        packet = "40" if auth is None else f"40{json.dumps(auth)}"
        for transport in request["transports"]:
            outcomes[f"{transport}_{name}"] = connectors[transport](headers, packet)
    return outcomes


def _command_socket_hold(request: dict[str, Any]) -> dict[str, object]:
    """Hold several admitted websockets at once and report how each one ended."""
    headers = _socket_headers(request)
    packet = f"40{json.dumps(request['auth'])}"

    async def hold() -> list[str]:
        # A socket that fails ends the command at once, so the caller does not wait out the hold.
        async with asyncio.TaskGroup() as group:
            held = []
            for _ in range(int(request["sockets"])):
                held.append(group.create_task(_hold_until_disconnected(headers, packet, request["hold_seconds"])))
                # Upgrades opened together share one upstream DNS answer and so one replica.
                await asyncio.sleep(1)
        return [item.result() for item in held]

    return {"outcomes": asyncio.run(hold())}


def _command_publish(request: dict[str, Any]) -> dict[str, object]:
    """Publish one event through Redis as an external worker does."""
    socketio = import_module("socketio")
    publisher = socketio.AsyncRedisManager(os.environ["REDIS_URL"], write_only=True)

    async def publish() -> None:
        await publisher.emit(
            request["event"], request["payload"], room=f"org:{request['organization_id']}", namespace=SOCKET_NAMESPACE
        )

    asyncio.run(publish())
    return {"published": True}


COMMANDS: dict[str, Callable[[dict[str, Any]], dict[str, object]]] = {
    "enroll": _command_enroll,
    "user": _command_user,
    "invite": _command_invite,
    "finish": _command_finish,
    "redeem": _command_redeem,
    "recovery_link": _command_recovery_link,
    "disabled": _command_disabled,
    "transition": _command_transition,
    "snapshot": _command_snapshot,
    "sessions": _command_sessions,
    "receipts": _command_receipts,
    "reports_control": _command_reports_control,
    "publish": _command_publish,
    "socket_connect": _command_socket_connect,
    "socket_hold": _command_socket_hold,
    "rejected_sessions": _command_rejected_sessions,
    "credential_queries": _command_credential_queries,
}


def main() -> None:
    request = cast(dict[str, Any], json.load(sys.stdin))
    os.environ["ORY_OPERATOR_DATABASE_URL"] = request["operator_url"]
    os.chdir("/app")
    result = COMMANDS[request["command"]](request)
    print(f"GATE_RESULT {json.dumps(result)}")


if __name__ == "__main__":
    main()
