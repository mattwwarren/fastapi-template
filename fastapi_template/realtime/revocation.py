"""Per-replica Socket.IO policy renewal and local eviction."""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

import socketio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.config import Settings

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.models.gateway_policy import GatewayField

# COPIER:PROFILE-ORY-END
from fastapi_template.models.user import User

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services.gateway_policy import API_SERVICE_ID, GatewayDecisionReason, check_service_access

# COPIER:PROFILE-ORY-END
from fastapi_template.services.identity_service import IdentityResolver

LOGGER = logging.getLogger(__name__)
RENEWAL_INTERVAL_SECONDS = 20.0
MAX_STALE_SECONDS = 45.0
POLICY_CHECK_TIMEOUT_SECONDS = 5.0
CLEANUP_TIMEOUT_SECONDS = 5.0
SOCKET_NAMESPACE = "/"
GRACEFUL_CLEANUP_TIMEOUT_SECONDS = 4.0
MAX_CONCURRENT_RENEWALS = 128
# Snapshots must be stamped with the clock the watcher measures staleness on.
check_clock = time.monotonic


class SocketSnapshot(Protocol):
    """What the watcher needs from any snapshot, whatever its kind."""

    @property
    def user_id(self) -> UUID: ...

    @property
    def org_id(self) -> UUID | None: ...

    @property
    def successful_check_started(self) -> float: ...


@dataclass(frozen=True)
class SocketAccessSnapshot:
    """Local application access state retained for one direct connection."""

    user_id: UUID
    org_id: UUID | None
    successful_check_started: float


# COPIER:PROFILE-ORY-BEGIN
@dataclass(frozen=True)
class SocketPolicySnapshot:
    """Internal IDs and scoped Ory policy revisions retained for one SID."""

    subject_id: UUID
    user_id: UUID
    org_id: UUID
    revisions: tuple[int, int, int]
    successful_check_started: float


# COPIER:PROFILE-ORY-END


class SocketEvictionReason(StrEnum):
    """Why a socket was evicted, or its transport could not be closed."""

    AUTHORITY_UNAVAILABLE = "authority_unavailable"
    POLICY_CHANGED = "policy_changed"
    RENEWAL_EXPIRED = "renewal_expired"
    TRANSPORT_CLOSE_FAILED = "transport_close_failed"


class SocketRevocationWatcherClosedError(RuntimeError):
    """Raised when a connection tries to register after application shutdown."""


class SocketRevocationWatcher:
    """Own renewal tasks for one Socket.IO server instance."""

    def __init__(
        self,
        sio: socketio.AsyncServer,
        session_maker: async_sessionmaker[AsyncSession],
        configuration: Settings,
    ) -> None:
        self.sio = sio
        self.session_maker = session_maker
        self.configuration = configuration
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # The stale bound does not depend on the checker task staying alive.
        self._deadlines: dict[str, asyncio.TimerHandle] = {}
        self._expiries: set[asyncio.Task[None]] = set()
        # Not sized from the DB pool: a check releases its connection for the Kratos
        # call, and the pool itself queues the short database phases.
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_RENEWALS)
        self._closed = False

    async def watch(self, sid: str, snapshot: SocketSnapshot) -> None:
        """Start a fresh checker, replacing any old registration for this SID."""
        await self.unwatch(sid)
        if self._closed:
            message = "Socket.IO revocation watcher is closed"
            raise SocketRevocationWatcherClosedError(message)
        self._tasks[sid] = asyncio.create_task(self._run(sid, snapshot), name="socketio-policy-renewal")
        self._arm(sid, snapshot.successful_check_started)

    async def unwatch(self, sid: str) -> None:
        """Cancel a disconnected SID without awaiting the current checker itself."""
        self._disarm(sid)
        task = self._tasks.pop(sid, None)
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def close(self) -> None:
        """Drain every watcher before the application disposes its database engine."""
        self._closed = True
        for sid in list(self._deadlines):
            self._disarm(sid)
        tasks = [*self._tasks.values(), *self._expiries]
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _arm(self, sid: str, last_success_started: float) -> None:
        self._disarm(sid)
        delay = max(0.0, last_success_started + MAX_STALE_SECONDS - time.monotonic())
        self._deadlines[sid] = asyncio.get_running_loop().call_later(delay, self._expire, sid, last_success_started)

    def _disarm(self, sid: str) -> None:
        deadline = self._deadlines.pop(sid, None)
        if deadline is not None:
            deadline.cancel()

    def _expire(self, sid: str, last_success_started: float) -> None:
        """Evict a socket whose checker is hung or dead."""
        checker = self._tasks.pop(sid, None)
        if checker is not None:
            checker.cancel()
        eviction = asyncio.create_task(
            self._evict(sid, SocketEvictionReason.RENEWAL_EXPIRED, time.monotonic() - last_success_started),
            name="socketio-policy-expiry",
        )
        self._expiries.add(eviction)
        eviction.add_done_callback(self._expiries.discard)

    async def _local_revocation_reason(self, snapshot: SocketSnapshot) -> SocketEvictionReason | None:
        """Recheck local account and selected tenant access using a fresh session."""
        async with self.session_maker() as session:
            enabled = await session.scalar(select(col(User.enabled)).where(col(User.id) == snapshot.user_id))
            if enabled is not True:
                return SocketEvictionReason.POLICY_CHANGED
            if snapshot.org_id is None:
                return None
            role = await IdentityResolver().membership_role(session, snapshot.user_id, snapshot.org_id)
            return None if role is not None else SocketEvictionReason.POLICY_CHANGED

    # COPIER:PROFILE-ORY-BEGIN
    async def _gateway_revocation_reason(self, snapshot: SocketPolicySnapshot) -> SocketEvictionReason | None:
        """Recheck Ory service policy, mapped identity, and selected tenant access."""
        async with self.session_maker() as session:
            decision = await check_service_access(
                session,
                self.configuration,
                snapshot.subject_id,
                API_SERVICE_ID,
            )
            if decision.reason == GatewayDecisionReason.AUTHORITY_UNAVAILABLE:
                return SocketEvictionReason.AUTHORITY_UNAVAILABLE
            if not decision.allowed:
                return SocketEvictionReason.POLICY_CHANGED
            if (
                decision.subject_revision,
                decision.service_revision,
                decision.pair_revision,
            ) != snapshot.revisions:
                return SocketEvictionReason.POLICY_CHANGED
            resolver = IdentityResolver()
            mapped_user = await resolver.resolve_kratos(
                session,
                str(snapshot.subject_id),
                self.configuration.oathkeeper_issuer,
            )
            if mapped_user != snapshot.user_id:
                return SocketEvictionReason.POLICY_CHANGED
            role = await resolver.membership_role(session, snapshot.user_id, snapshot.org_id)
            return None if role is not None else SocketEvictionReason.POLICY_CHANGED

    # COPIER:PROFILE-ORY-END

    async def _revocation_reason(self, snapshot: SocketSnapshot) -> SocketEvictionReason | None:
        """Why this socket must be evicted, or None while it is still authorized."""
        # COPIER:PROFILE-ORY-BEGIN
        if isinstance(snapshot, SocketPolicySnapshot):
            return await self._gateway_revocation_reason(snapshot)
        # COPIER:PROFILE-ORY-END
        return await self._local_revocation_reason(snapshot)

    async def _acquire_slot(self, expires_at: float) -> bool:
        """Wait for a renewal slot no longer than the last success stays fresh."""
        try:
            async with asyncio.timeout(expires_at - time.monotonic()):
                await self._semaphore.acquire()
        except TimeoutError:
            return False
        return True

    async def _run(self, sid: str, snapshot: SocketSnapshot) -> None:
        last_success_started = snapshot.successful_check_started
        next_start = last_success_started + RENEWAL_INTERVAL_SECONDS
        while not self._closed:
            delay = max(0.0, next_start - time.monotonic())
            if delay:
                await asyncio.sleep(delay)
            expires_at = last_success_started + MAX_STALE_SECONDS
            if expires_at <= time.monotonic() or not await self._acquire_slot(expires_at):
                await self._evict(sid, SocketEvictionReason.RENEWAL_EXPIRED, time.monotonic() - last_success_started)
                return
            # Queueing spends only the stale budget; the check timeout starts with the check.
            check_started = time.monotonic()
            try:
                async with asyncio.timeout(min(POLICY_CHECK_TIMEOUT_SECONDS, expires_at - check_started)):
                    reason = await self._revocation_reason(snapshot)
            except asyncio.CancelledError:
                raise
            except Exception:
                await self._evict(
                    sid, SocketEvictionReason.AUTHORITY_UNAVAILABLE, time.monotonic() - last_success_started
                )
                return
            finally:
                self._semaphore.release()
            if reason is not None:
                await self._evict(sid, reason, time.monotonic() - last_success_started)
                return
            last_success_started = check_started
            self._arm(sid, check_started)
            next_start = check_started + RENEWAL_INTERVAL_SECONDS

    async def _evict(self, sid: str, reason: SocketEvictionReason, elapsed: float) -> None:
        self._disarm(sid)
        details: dict[str, object] = {"reason": reason, "elapsed_ms": round(elapsed * 1000)}
        # COPIER:PROFILE-ORY-BEGIN
        details[GatewayField.SERVICE_ID] = API_SERVICE_ID
        # COPIER:PROFILE-ORY-END
        LOGGER.warning(
            "socketio_policy_revoked",
            extra=details,
        )
        deadline = asyncio.get_running_loop().time() + CLEANUP_TIMEOUT_SECONDS
        try:
            async with asyncio.timeout(GRACEFUL_CLEANUP_TIMEOUT_SECONDS):
                for room in self.sio.rooms(sid, namespace=SOCKET_NAMESPACE):
                    if room != sid:
                        await self.sio.leave_room(sid, room, namespace=SOCKET_NAMESPACE)
                await self.sio.disconnect(sid, namespace=SOCKET_NAMESPACE)
        except Exception:
            engineio_sid = self.sio.manager.eio_sid_from_sid(sid, namespace=SOCKET_NAMESPACE)
            remaining = deadline - asyncio.get_running_loop().time()
            if engineio_sid is not None and remaining > 0:
                try:
                    async with asyncio.timeout(remaining):
                        await self.sio.eio.disconnect(engineio_sid)
                except Exception:
                    failure: dict[str, object] = {"reason": SocketEvictionReason.TRANSPORT_CLOSE_FAILED}
                    # COPIER:PROFILE-ORY-BEGIN
                    failure[GatewayField.SERVICE_ID] = API_SERVICE_ID
                    # COPIER:PROFILE-ORY-END
                    LOGGER.warning("socketio_policy_disconnect_failed", extra=failure)
        finally:
            await self.unwatch(sid)


# The watcher owned by each Ory-enabled Socket.IO server.
revocation_watchers: weakref.WeakKeyDictionary[socketio.AsyncServer, SocketRevocationWatcher] = (
    weakref.WeakKeyDictionary()
)
