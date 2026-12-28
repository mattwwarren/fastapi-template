"""Socket.IO server with JWT authentication and Redis pub/sub."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import socketio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fastapi_template.core import auth as auth_core
from fastapi_template.core.config import Settings, gateway_trust_configured, settings
from fastapi_template.realtime.revocation import (
    # COPIER:PROFILE-ORY-BEGIN
    POLICY_CHECK_TIMEOUT_SECONDS,
    # COPIER:PROFILE-ORY-END
    SocketAccessSnapshot,
    # COPIER:PROFILE-ORY-BEGIN
    SocketPolicySnapshot,
    # COPIER:PROFILE-ORY-END
    SocketRevocationWatcher,
    SocketSnapshot,
    check_clock,
    revocation_watchers,
)

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services.gateway_policy import API_SERVICE_ID, check_service_access

# COPIER:PROFILE-ORY-END
from fastapi_template.services.identity_service import IdentityResolver

LOGGER = logging.getLogger(__name__)

# Module-level server instance, initialized lazily by init_sio()
_sio: socketio.AsyncServer | None = None
_sio_app: socketio.ASGIApp | None = None
MAX_AUTHORIZATION_HEADER_VALUES = 1
ASGI_HEADER_PART_COUNT = 2


@dataclass(frozen=True)
class GatewayRejectionContext:
    user_id: UUID | None = None
    org_id: UUID | None = None


@dataclass(frozen=True)
class _ConnectionContext:
    session_maker: async_sessionmaker[AsyncSession] | None
    configuration: Settings | None
    revocation_watcher: SocketRevocationWatcher | None = None


def _build_cors_origins(configuration: Settings | None = None) -> str | list[str]:
    """Determine CORS origins for Socket.IO."""
    selected = configuration if configuration is not None else settings
    if selected.socketio_cors_origins is not None:
        return [o.strip() for o in selected.socketio_cors_origins.split(",") if o.strip()]
    return selected.cors_allowed_origins


def init_sio(
    session_maker: async_sessionmaker[AsyncSession] | None = None,
    configuration: Settings | None = None,
) -> tuple[socketio.AsyncServer, socketio.ASGIApp]:
    """Create and configure the Socket.IO server.

    If REDIS_URL is set, uses AsyncRedisManager for cross-process pub/sub.
    Otherwise uses in-memory manager (single-process only).
    """
    global _sio, _sio_app  # noqa: PLW0603

    selected = configuration if configuration is not None else settings
    cors = _build_cors_origins(selected)

    kwargs: dict[str, Any] = {
        "async_mode": "asgi",
        "cors_allowed_origins": cors,
        "logger": False,
        "engineio_logger": False,
    }

    if selected.redis_url:
        mgr = socketio.AsyncRedisManager(selected.redis_url)
        kwargs["client_manager"] = mgr
        LOGGER.info("socketio_redis_manager_enabled", extra={"redis_url": selected.redis_url.split("@")[-1]})

    sio = socketio.AsyncServer(**kwargs)
    if session_maker is not None:
        revocation_watcher = SocketRevocationWatcher(sio, session_maker, selected)
        revocation_watchers[sio] = revocation_watcher
        _register_handlers(sio, session_maker, configuration, revocation_watcher)
    else:
        _register_handlers(sio, session_maker, configuration)

    sio_app = socketio.ASGIApp(sio, socketio_path="/ws/socket.io")
    _sio = sio
    _sio_app = sio_app
    return sio, sio_app


def get_sio() -> socketio.AsyncServer:
    """Get the Socket.IO server instance."""
    if _sio is None:
        msg = "Socket.IO server not initialized. Call init_sio() first."
        raise RuntimeError(msg)
    return _sio


def get_sio_app() -> socketio.ASGIApp:
    """Get the Socket.IO ASGI app for mounting."""
    if _sio_app is None:
        msg = "Socket.IO app not initialized. Call init_sio() first."
        raise RuntimeError(msg)
    return _sio_app


def get_revocation_watcher(sio: socketio.AsyncServer) -> SocketRevocationWatcher | None:
    """Return the watcher owned by one Socket.IO server."""
    return revocation_watchers.get(sio)


def _authorization_from_environ(environ: dict[str, Any]) -> tuple[bool, str | None, bool]:
    """Return header presence, value, and whether duplicate values were present."""
    scope = environ.get("asgi.scope")
    raw_headers = scope.get("headers") if isinstance(scope, dict) else None
    if isinstance(raw_headers, list):
        raw_values = [
            header[1]
            for header in raw_headers
            if isinstance(header, (tuple, list))
            and len(header) == ASGI_HEADER_PART_COUNT
            and isinstance(header[0], bytes)
            and header[0].lower() == b"authorization"
        ]
        if len(raw_values) > MAX_AUTHORIZATION_HEADER_VALUES:
            return True, None, True
        if raw_values:
            try:
                return True, raw_values[0].decode("latin-1"), False
            except AttributeError, UnicodeDecodeError:
                return True, None, False
    if "HTTP_AUTHORIZATION" not in environ:
        return False, None, False
    value = environ.get("HTTP_AUTHORIZATION")
    return True, value if isinstance(value, str) else None, False


def _log_gateway_rejection(
    sid: str,
    reason: str,
    *,
    identity: GatewayRejectionContext | None = None,
    database_error: bool = False,
) -> None:
    details: dict[str, Any] = {"sid": sid, "auth_source": "gateway", "reason": reason}
    if identity is not None and identity.user_id is not None:
        details["user_id"] = str(identity.user_id)
    if identity is not None and identity.org_id is not None:
        details["org_id"] = str(identity.org_id)
    if database_error:
        LOGGER.error("socketio_connect_rejected", extra=details)
    else:
        LOGGER.warning("socketio_connect_rejected", extra=details)


def _parse_gateway_organization(sid: str, auth_payload: dict[str, Any] | None) -> UUID | None:
    if not isinstance(auth_payload, dict) or "org_id" not in auth_payload:
        _log_gateway_rejection(sid, "missing_org_id")
        return None
    requested_org = auth_payload["org_id"]
    if not isinstance(requested_org, str) or not requested_org.strip():
        _log_gateway_rejection(sid, "invalid_org_id")
        return None
    try:
        return UUID(requested_org)
    except ValueError:
        _log_gateway_rejection(sid, "invalid_org_id")
        return None


async def _verify_gateway_identity(
    sid: str,
    token: str,
    auth_payload: dict[str, Any] | None,
    context: _ConnectionContext,
) -> tuple[auth_core._VerifiedIdentity, UUID] | None:
    configuration = context.configuration
    if configuration is None:
        claims = await auth_core.verify_gateway_token(token)
    else:
        claims = await auth_core.verify_gateway_token(token, configuration)
    if claims is None:
        _log_gateway_rejection(sid, "invalid_token")
        return None
    try:
        identity = auth_core._extract_verified_identity(
            claims,
            configuration=configuration if configuration is not None else settings,
            gateway_mode=True,
            require_email=False,
        )
    except auth_core.TokenValidationError:
        _log_gateway_rejection(sid, "invalid_identity")
        return None
    org_id = _parse_gateway_organization(sid, auth_payload)
    if org_id is None:
        return None
    return identity, org_id


async def _resolve_gateway_user(
    sid: str,
    identity: auth_core._VerifiedIdentity,
    org_id: UUID,
    context: _ConnectionContext,
) -> UUID | None:
    if context.session_maker is None:
        _log_gateway_rejection(
            sid, "database_error", identity=GatewayRejectionContext(org_id=org_id), database_error=True
        )
        return None
    resolver = IdentityResolver()
    user_id: UUID | None = None
    try:
        async with context.session_maker() as session:
            user_id = await resolver.resolve_kratos(session, identity.subject, identity.issuer)
            if user_id is None:
                _log_gateway_rejection(
                    sid, auth_core.RefusalReason.UNKNOWN_IDENTITY, identity=GatewayRejectionContext(org_id=org_id)
                )
                return None
            role = await resolver.membership_role(session, user_id, org_id)
            if role is None:
                _log_gateway_rejection(
                    sid,
                    auth_core.RefusalReason.NOT_MEMBER,
                    identity=GatewayRejectionContext(user_id=user_id, org_id=org_id),
                )
                return None
    except Exception:
        _log_gateway_rejection(
            sid,
            "database_error",
            identity=GatewayRejectionContext(user_id=user_id, org_id=org_id),
            database_error=True,
        )
        return None
    return user_id


# COPIER:PROFILE-ORY-BEGIN
async def _admit_service(
    sid: str,
    identity: auth_core._VerifiedIdentity,
    user_id: UUID,
    org_id: UUID,
    context: _ConnectionContext,
) -> SocketPolicySnapshot | None:
    """Check service policy before a gateway socket joins any room."""
    if context.session_maker is None or context.configuration is None or context.revocation_watcher is None:
        _log_gateway_rejection(sid, "revocation_unavailable")
        return None
    check_started = check_clock()
    try:
        async with asyncio.timeout(POLICY_CHECK_TIMEOUT_SECONDS):
            async with context.session_maker() as session:
                subject_id = UUID(identity.subject)
                decision = await check_service_access(session, context.configuration, subject_id, API_SERVICE_ID)
    except Exception:
        _log_gateway_rejection(sid, "policy_unavailable", database_error=True)
        return None
    if not decision.allowed:
        _log_gateway_rejection(sid, "service_policy_denied")
        return None
    return SocketPolicySnapshot(
        subject_id=subject_id,
        user_id=user_id,
        org_id=org_id,
        revisions=(decision.subject_revision, decision.service_revision, decision.pair_revision),
        successful_check_started=check_started,
    )


# COPIER:PROFILE-ORY-END


class _ConnectionInvalidatedError(RuntimeError):
    """A disconnect arrived before socket admission completed."""


def _require_still_connected(sid: str, sio: socketio.AsyncServer) -> None:
    """Reject setup when a disconnect arrived before admission completed."""
    if not sio.manager.is_connected(sid, "/"):
        raise _ConnectionInvalidatedError


async def _connect_gateway(
    sid: str,
    sio: socketio.AsyncServer,
    token: str,
    auth_payload: dict[str, Any] | None,
    context: _ConnectionContext,
) -> bool:
    verified = await _verify_gateway_identity(sid, token, auth_payload, context)
    if verified is None:
        return False
    identity, org_id = verified
    # Staleness is measured from before the access check, not from after it.
    check_started = check_clock()
    user_id = await _resolve_gateway_user(sid, identity, org_id, context)
    if user_id is None:
        return False
    snapshot: SocketSnapshot = SocketAccessSnapshot(
        user_id=user_id,
        org_id=org_id,
        successful_check_started=check_started,
    )
    # COPIER:PROFILE-ORY-BEGIN
    policy_snapshot = await _admit_service(sid, identity, user_id, org_id, context)
    if policy_snapshot is None:
        return False
    snapshot = policy_snapshot
    # COPIER:PROFILE-ORY-END
    room = f"org:{org_id}"
    LOGGER.debug(
        "organization_selected",
        extra={"user_id": str(user_id), "organization_id": str(org_id), "source": "socketio.auth.org_id"},
    )
    entered_room = False
    try:
        await sio.enter_room(sid, room)
        entered_room = True
        await sio.save_session(
            sid,
            {
                "user_id": str(user_id),
                "subject": identity.subject,
                "issuer": identity.issuer,
                "org_id": str(org_id),
            },
        )
        if context.revocation_watcher is not None:
            # The handler may already have run its unwatch, so check on both sides.
            _require_still_connected(sid, sio)
            await context.revocation_watcher.watch(sid, snapshot)
            _require_still_connected(sid, sio)
    except Exception:
        # A failed watcher registration must not leave a partially admitted socket.
        if context.revocation_watcher is not None:
            await context.revocation_watcher.unwatch(sid)
        if entered_room:
            try:
                async with asyncio.timeout(5.0):
                    await sio.leave_room(sid, room)
            except Exception:
                LOGGER.warning("socketio_connect_cleanup_failed", extra={"reason": "room_cleanup_failed"})
        _log_gateway_rejection(sid, "connection_setup_failed")
        return False
    LOGGER.info(
        "socketio_connected",
        extra={
            "sid": sid,
            "auth_source": "gateway",
            "user_id": str(user_id),
            "org_id": str(org_id),
            "room": room,
        },
    )
    return True


async def _verify_direct_identity(
    sid: str,
    auth_payload: dict[str, Any] | None,
    context: _ConnectionContext,
) -> auth_core._VerifiedIdentity | None:
    if not isinstance(auth_payload, dict):
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "no_auth"})
        return None
    token = auth_payload.get("token")
    if not isinstance(token, str) or not token:
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "no_token"})
        return None
    configuration = context.configuration
    if configuration is None:
        claims = await auth_core.verify_token(token)
    else:
        claims = await auth_core.verify_token(token, configuration)
    if claims is None:
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "invalid_token"})
        return None

    selected = configuration if configuration is not None else settings
    try:
        identity = auth_core._extract_verified_identity(
            claims,
            configuration=selected,
            gateway_mode=False,
            require_email=False,
        )
    except auth_core.TokenValidationError as err:
        LOGGER.warning(
            "socketio_connect_rejected",
            extra={"sid": sid, "auth_source": str(selected.auth_provider_type), "reason": err.reason},
        )
        return None
    return identity


def _log_direct_database_error(
    sid: str,
    auth_source: str,
    *,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
) -> None:
    details: dict[str, str] = {"sid": sid, "auth_source": auth_source, "reason": "database_error"}
    if user_id is not None:
        details["user_id"] = str(user_id)
    if org_id is not None:
        details["org_id"] = str(org_id)
    LOGGER.error("socketio_connect_rejected", extra=details)


async def _resolve_direct_user(
    sid: str,
    identity: auth_core._VerifiedIdentity,
    token_org_id: UUID | None,
    context: _ConnectionContext,
) -> UUID | None:
    if context.session_maker is None:
        _log_direct_database_error(sid, identity.auth_source, org_id=token_org_id)
        return None
    resolver = IdentityResolver()
    user_id: UUID | None = None
    try:
        async with context.session_maker() as session:
            if identity.issuer is not None:
                user_id = await resolver.resolve_provider(session, identity.issuer, identity.subject)
            if user_id is None:
                LOGGER.warning(
                    "socketio_connect_rejected",
                    extra={
                        "sid": sid,
                        "auth_source": identity.auth_source,
                        "reason": auth_core.RefusalReason.UNKNOWN_IDENTITY,
                    },
                )
                return None
            if token_org_id is not None:
                role = await resolver.membership_role(session, user_id, token_org_id)
                if role is None:
                    LOGGER.warning(
                        "socketio_connect_rejected",
                        extra={
                            "sid": sid,
                            "auth_source": identity.auth_source,
                            "user_id": str(user_id),
                            "org_id": str(token_org_id),
                            "reason": auth_core.RefusalReason.NOT_MEMBER,
                        },
                    )
                    return None
    except Exception:
        _log_direct_database_error(sid, identity.auth_source, user_id=user_id, org_id=token_org_id)
        return None
    return user_id


async def _connect_direct(
    sid: str,
    sio: socketio.AsyncServer,
    auth_payload: dict[str, Any] | None,
    context: _ConnectionContext,
) -> bool:
    identity = await _verify_direct_identity(sid, auth_payload, context)
    if identity is None:
        return False
    # Only the verified token selects a direct room; a payload org_id is ignored.
    # Staleness is measured from before the access check, not from after it.
    check_started = check_clock()
    user_id = await _resolve_direct_user(sid, identity, identity.organization_id, context)
    if user_id is None:
        return False
    snapshot = SocketAccessSnapshot(
        user_id=user_id,
        org_id=identity.organization_id,
        successful_check_started=check_started,
    )
    return await _finish_direct_connection(sid, sio, identity, snapshot, context)


async def _finish_direct_connection(
    sid: str,
    sio: socketio.AsyncServer,
    identity: auth_core._VerifiedIdentity,
    snapshot: SocketAccessSnapshot,
    context: _ConnectionContext,
) -> bool:
    """Register a verified direct user and unwind partial admission on failure."""
    user_id = snapshot.user_id
    token_org_id = snapshot.org_id
    room = f"org:{token_org_id}" if token_org_id is not None else None
    entered_room = False
    try:
        if room is not None:
            await sio.enter_room(sid, room)
            entered_room = True
        await sio.save_session(
            sid,
            {
                "user_id": str(user_id),
                "subject": identity.subject,
                "issuer": identity.issuer,
                "org_id": str(token_org_id) if token_org_id is not None else None,
            },
        )
        if context.revocation_watcher is not None:
            _require_still_connected(sid, sio)
            await context.revocation_watcher.watch(sid, snapshot)
            _require_still_connected(sid, sio)
    except Exception:
        if context.revocation_watcher is not None:
            await context.revocation_watcher.unwatch(sid)
        if entered_room and room is not None:
            try:
                async with asyncio.timeout(5.0):
                    await sio.leave_room(sid, room)
            except Exception:
                LOGGER.warning("socketio_connect_cleanup_failed", extra={"reason": "room_cleanup_failed"})
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "connection_setup_failed"})
        return False
    if room is not None:
        LOGGER.debug(
            "organization_selected",
            extra={
                "user_id": str(user_id),
                "organization_id": str(token_org_id),
                "source": "direct-token",
            },
        )
    event: dict[str, Any] = {"sid": sid, "user_id": str(user_id), "auth_source": identity.auth_source}
    if token_org_id is not None:
        event["org_id"] = str(token_org_id)
    if room is not None:
        event["room"] = room
    LOGGER.info("socketio_connected", extra=event)
    return True


def _register_handlers(
    sio: socketio.AsyncServer,
    session_maker: async_sessionmaker[AsyncSession] | None,
    configuration: Settings | None = None,
    revocation_watcher: SocketRevocationWatcher | None = None,
) -> None:
    """Register Socket.IO event handlers."""
    context = _ConnectionContext(
        session_maker=session_maker,
        configuration=configuration,
        revocation_watcher=revocation_watcher,
    )

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def connect(
        sid: str,
        environ: dict[str, Any],
        auth: dict[str, Any] | None = None,
    ) -> bool | None:
        """Handle client connection with JWT auth."""
        if gateway_trust_configured(configuration):
            has_authorization, authorization, duplicate_authorization = _authorization_from_environ(environ)
            if has_authorization:
                token = auth_core._extract_bearer_token(authorization) if not duplicate_authorization else None
                if not token or any(character.isspace() for character in token):
                    _log_gateway_rejection(sid, "invalid_authorization")
                    return False
                return await _connect_gateway(sid, sio, token, auth, context)
        return await _connect_direct(sid, sio, auth, context)

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def disconnect(sid: str) -> None:
        """Handle client disconnection."""
        if context.revocation_watcher is not None:
            await context.revocation_watcher.unwatch(sid)
        LOGGER.info("socketio_disconnected", extra={"sid": sid})
