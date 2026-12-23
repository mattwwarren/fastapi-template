"""Socket.IO server with JWT authentication and Redis pub/sub."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import socketio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from {{ project_slug }}.core import auth as auth_core
from {{ project_slug }}.core.config import settings
from {{ project_slug }}.services import user_service

LOGGER = logging.getLogger(__name__)

# Module-level server instance, initialized lazily by init_sio()
_sio: socketio.AsyncServer | None = None
_sio_app: socketio.ASGIApp | None = None
MAX_AUTHORIZATION_HEADER_VALUES = 1
ASGI_HEADER_PART_COUNT = 2


@dataclass(frozen=True)
class GatewayRejectionContext:
    subject: str | None = None
    user_id: UUID | None = None
    org_id: UUID | None = None


def _build_cors_origins() -> str | list[str]:
    """Determine CORS origins for Socket.IO."""
    if settings.socketio_cors_origins is not None:
        return [o.strip() for o in settings.socketio_cors_origins.split(",") if o.strip()]
    return settings.cors_allowed_origins


def init_sio(
    session_maker: async_sessionmaker[AsyncSession] | None = None,
) -> tuple[socketio.AsyncServer, socketio.ASGIApp]:
    """Create and configure the Socket.IO server.

    If REDIS_URL is set, uses AsyncRedisManager for cross-process pub/sub.
    Otherwise uses in-memory manager (single-process only).
    """
    global _sio, _sio_app  # noqa: PLW0603

    cors = _build_cors_origins()

    kwargs: dict[str, Any] = {
        "async_mode": "asgi",
        "cors_allowed_origins": cors,
        "logger": False,
        "engineio_logger": False,
    }

    if settings.redis_url:
        mgr = socketio.AsyncRedisManager(settings.redis_url)
        kwargs["client_manager"] = mgr
        LOGGER.info("socketio_redis_manager_enabled", extra={"redis_url": settings.redis_url.split("@")[-1]})

    sio = socketio.AsyncServer(**kwargs)
    _register_handlers(sio, session_maker)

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
            except (AttributeError, UnicodeDecodeError):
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
    if identity is not None and identity.subject is not None:
        details["subject"] = identity.subject
    if identity is not None and identity.user_id is not None:
        details["user_id"] = str(identity.user_id)
    if identity is not None and identity.org_id is not None:
        details["org_id"] = str(identity.org_id)
    if database_error:
        LOGGER.error("socketio_connect_rejected", extra=details)
    else:
        LOGGER.warning("socketio_connect_rejected", extra=details)


def _parse_gateway_organization(sid: str, auth_payload: dict[str, Any] | None, subject: str) -> UUID | None:
    if not isinstance(auth_payload, dict) or "org_id" not in auth_payload:
        _log_gateway_rejection(sid, "missing_org_id", identity=GatewayRejectionContext(subject=subject))
        return None
    requested_org = auth_payload["org_id"]
    if not isinstance(requested_org, str) or not requested_org.strip():
        _log_gateway_rejection(sid, "invalid_org_id", identity=GatewayRejectionContext(subject=subject))
        return None
    try:
        return UUID(requested_org)
    except ValueError:
        _log_gateway_rejection(sid, "invalid_org_id", identity=GatewayRejectionContext(subject=subject))
        return None


async def _resolve_gateway_user_id(
    sid: str,
    session_maker: async_sessionmaker[AsyncSession] | None,
    subject: str,
    org_id: UUID,
) -> UUID | None:
    user_id: UUID | None = None
    if session_maker is None:
        _log_gateway_rejection(
            sid,
            "database_error",
            identity=GatewayRejectionContext(subject=subject, org_id=org_id),
            database_error=True,
        )
        return None
    try:
        async with session_maker() as session:
            user = await user_service.get_user_by_kratos_identity_id(session, UUID(subject))
            if user is None or user.id is None:
                _log_gateway_rejection(
                    sid,
                    "unknown_identity",
                    identity=GatewayRejectionContext(subject=subject, org_id=org_id),
                )
                return None
            user_id = user.id
            is_member = await auth_core.authorize_selected_organization(
                session,
                user_id,
                org_id,
                source="socketio.auth.org_id",
            )
    except Exception:
        _log_gateway_rejection(
            sid,
            "database_error",
            identity=GatewayRejectionContext(subject=subject, user_id=user_id, org_id=org_id),
            database_error=True,
        )
        return None
    if not is_member:
        _log_gateway_rejection(
            sid,
            "not_member",
            identity=GatewayRejectionContext(subject=subject, user_id=user_id, org_id=org_id),
        )
        return None
    return user_id


async def _connect_gateway(
    sid: str,
    sio: socketio.AsyncServer,
    token: str,
    auth_payload: dict[str, Any] | None,
    session_maker: async_sessionmaker[AsyncSession] | None,
) -> bool:
    claims = await auth_core.verify_gateway_token(token)
    if claims is None:
        _log_gateway_rejection(sid, "invalid_token")
        return False
    subject = claims["sub"]
    org_id = _parse_gateway_organization(sid, auth_payload, subject)
    if org_id is None:
        return False
    user_id = await _resolve_gateway_user_id(sid, session_maker, subject, org_id)
    if user_id is None:
        return False

    room = f"org:{org_id}"
    await sio.enter_room(sid, room)
    await sio.save_session(sid, {"user_id": subject, "org_id": str(org_id)})
    LOGGER.info(
        "socketio_connected",
        extra={
            "sid": sid,
            "auth_source": "gateway",
            "subject": subject,
            "user_id": str(user_id),
            "org_id": str(org_id),
            "room": room,
        },
    )
    return True


async def _connect_direct(
    sid: str,
    sio: socketio.AsyncServer,
    auth_payload: dict[str, Any] | None,
) -> bool:
    if not isinstance(auth_payload, dict):
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "no_auth"})
        return False
    token = auth_payload.get("token")
    if not isinstance(token, str) or not token:
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "no_token"})
        return False
    claims = await auth_core.verify_token(token)
    if claims is None:
        LOGGER.warning("socketio_connect_rejected", extra={"sid": sid, "reason": "invalid_token"})
        return False

    org_id = claims.get("org_id")
    room = f"org:{org_id}" if org_id else None
    if room is not None:
        await sio.enter_room(sid, room)
    await sio.save_session(sid, {"user_id": claims.get("sub"), "org_id": org_id})
    event: dict[str, Any] = {"sid": sid, "org_id": org_id}
    if room is not None:
        event["room"] = room
    LOGGER.info("socketio_connected", extra=event)
    return True


def _register_handlers(
    sio: socketio.AsyncServer,
    session_maker: async_sessionmaker[AsyncSession] | None,
) -> None:
    """Register Socket.IO event handlers."""

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def connect(
        sid: str,
        environ: dict[str, Any],
        auth: dict[str, Any] | None = None,
    ) -> bool | None:
        """Handle client connection with JWT auth."""
        if auth_core.gateway_trust_configured():
            has_authorization, authorization, duplicate_authorization = _authorization_from_environ(environ)
            if has_authorization:
                token = auth_core._extract_bearer_token(authorization) if not duplicate_authorization else None
                if not token or any(character.isspace() for character in token):
                    _log_gateway_rejection(sid, "invalid_authorization")
                    return False
                return await _connect_gateway(sid, sio, token, auth, session_maker)
        return await _connect_direct(sid, sio, auth)

    @sio.event  # type: ignore[untyped-decorator]  # python-socketio ships no py.typed marker; AsyncServer.event() has no upstream type annotations
    async def disconnect(sid: str) -> None:
        """Handle client disconnection."""
        LOGGER.info("socketio_disconnected", extra={"sid": sid})
