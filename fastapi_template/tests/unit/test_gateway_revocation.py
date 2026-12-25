"""A socket is evicted when its policy can no longer be proven."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from fastapi_template.core.config import Settings
from fastapi_template.realtime import revocation
from fastapi_template.realtime.revocation import (
    SocketPolicySnapshot,
    SocketRevocationWatcher,
    SocketRevocationWatcherClosedError,
)

SHORT_SECONDS = 0.01


def _snapshot(started: float) -> SocketPolicySnapshot:
    return SocketPolicySnapshot(uuid4(), uuid4(), uuid4(), (1, 1, 0), started)


def _server() -> MagicMock:
    server = MagicMock()
    server.rooms.return_value = ["sid", "org:one"]
    server.leave_room = AsyncMock()
    server.disconnect = AsyncMock()
    server.eio.disconnect = AsyncMock()
    server.manager.eio_sid_from_sid.return_value = "transport"
    return server


def _watcher(server: MagicMock) -> SocketRevocationWatcher:
    return SocketRevocationWatcher(server, MagicMock(), Settings.model_construct(db_pool_size=5, db_max_overflow=10))


async def _until_evicted(server: MagicMock) -> None:
    async with asyncio.timeout(1.0):
        while not server.disconnect.await_count:
            await asyncio.sleep(SHORT_SECONDS)


@pytest.mark.asyncio
async def test_stale_success_evicts_without_another_check(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    watcher = _watcher(server)
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(watcher, "_still_authorized", check)

    await watcher.watch("sid", _snapshot(time.monotonic() - revocation.MAX_STALE_SECONDS))
    await _until_evicted(server)
    await watcher.close()

    check.assert_not_awaited()
    server.leave_room.assert_awaited_once_with("sid", "org:one", namespace="/")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("database down"), None], ids=["error", "hung"])
async def test_unprovable_policy_evicts(monkeypatch: pytest.MonkeyPatch, failure: Exception | None) -> None:
    server = _server()
    watcher = _watcher(server)

    async def check(_snapshot: SocketPolicySnapshot) -> bool:
        if failure is not None:
            raise failure
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(watcher, "_still_authorized", check)
    monkeypatch.setattr(revocation, "RENEWAL_INTERVAL_SECONDS", SHORT_SECONDS)
    monkeypatch.setattr(revocation, "POLICY_CHECK_TIMEOUT_SECONDS", SHORT_SECONDS)

    await watcher.watch("sid", _snapshot(time.monotonic()))
    await _until_evicted(server)
    await watcher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_fails", [False, True])
async def test_failed_room_cleanup_still_closes_the_transport(transport_fails: bool) -> None:
    server = _server()
    server.leave_room.side_effect = RuntimeError("redis down")
    if transport_fails:
        server.eio.disconnect.side_effect = RuntimeError("socket wedged")
    watcher = _watcher(server)

    await watcher._evict("sid", "policy_changed", 0.0)

    server.eio.disconnect.assert_awaited_once_with("transport")


@pytest.mark.asyncio
async def test_closed_watcher_refuses_new_sockets() -> None:
    watcher = _watcher(_server())
    await watcher.close()

    with pytest.raises(SocketRevocationWatcherClosedError):
        await watcher.watch("sid", _snapshot(time.monotonic()))


def test_renewal_concurrency_is_bounded_by_the_connection_pool() -> None:
    small = Settings.model_construct(db_pool_size=2, db_max_overflow=3)
    large = Settings.model_construct(db_pool_size=500, db_max_overflow=0)

    assert SocketRevocationWatcher(_server(), MagicMock(), small).renewal_limit == 5
    assert SocketRevocationWatcher(_server(), MagicMock(), large).renewal_limit == revocation.MAX_CONCURRENT_RENEWALS


@pytest.mark.asyncio
async def test_rewatching_a_sid_cancels_the_earlier_checker() -> None:
    watcher = _watcher(_server())
    await watcher.watch("sid", _snapshot(time.monotonic()))
    first = watcher._tasks["sid"]

    await watcher.watch("sid", _snapshot(time.monotonic()))

    assert first.cancelled()
    assert watcher._tasks["sid"] is not first
    await watcher.close()


@pytest.mark.asyncio
async def test_close_drains_every_checker() -> None:
    watcher = _watcher(_server())
    await watcher.watch("one", _snapshot(time.monotonic()))
    await watcher.watch("two", _snapshot(time.monotonic()))
    tasks = list(watcher._tasks.values())

    await watcher.close()

    assert all(task.done() for task in tasks)
    assert not watcher._tasks
