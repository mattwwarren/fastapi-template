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
    SocketEvictionReason,
    SocketPolicySnapshot,
    SocketRevocationWatcher,
    SocketRevocationWatcherClosedError,
)
from fastapi_template.services.gateway_policy import GatewayDecisionReason, GatewayPolicyDecision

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
    check = AsyncMock(return_value=None)
    monkeypatch.setattr(watcher, "_revocation_reason", check)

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

    async def check(_snapshot: SocketPolicySnapshot) -> str | None:
        if failure is not None:
            raise failure
        await asyncio.Event().wait()
        return None

    monkeypatch.setattr(watcher, "_revocation_reason", check)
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

    await watcher._evict("sid", SocketEvictionReason.POLICY_CHANGED, 0.0)

    server.eio.disconnect.assert_awaited_once_with("transport")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "logged"), [("authority_unavailable", "authority_unavailable"), ("explicit_deny", "policy_changed")]
)
async def test_eviction_names_an_outage_apart_from_a_policy_change(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, refusal: str, logged: str
) -> None:
    server = _server()
    watcher = SocketRevocationWatcher(server, MagicMock(), Settings.model_construct(db_pool_size=1, db_max_overflow=0))
    decision = GatewayPolicyDecision(False, GatewayDecisionReason(refusal), 0, 0, 0)
    monkeypatch.setattr(revocation, "check_service_access", AsyncMock(return_value=decision))
    monkeypatch.setattr(revocation, "RENEWAL_INTERVAL_SECONDS", SHORT_SECONDS)

    await watcher.watch("sid", _snapshot(time.monotonic()))
    await _until_evicted(server)
    await watcher.close()

    assert [record.__dict__["reason"] for record in caplog.records if record.msg == "socketio_policy_revoked"] == [
        logged
    ]


@pytest.mark.asyncio
async def test_closed_watcher_refuses_new_sockets() -> None:
    watcher = _watcher(_server())
    await watcher.close()

    with pytest.raises(SocketRevocationWatcherClosedError):
        await watcher.watch("sid", _snapshot(time.monotonic()))


@pytest.mark.asyncio
async def test_queued_renewals_are_not_charged_the_check_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ten due sockets through two slots take far longer than one check may."""
    monkeypatch.setattr(revocation, "MAX_CONCURRENT_RENEWALS", 2)
    monkeypatch.setattr(revocation, "POLICY_CHECK_TIMEOUT_SECONDS", 0.3)
    server = _server()
    watcher = SocketRevocationWatcher(server, MagicMock(), Settings.model_construct(db_pool_size=1, db_max_overflow=0))
    checked: set[object] = set()
    running: list[int] = [0, 0]

    async def slow_but_healthy(snapshot: SocketPolicySnapshot) -> str | None:
        running[0] += 1
        running[1] = max(running)
        await asyncio.sleep(0.1)
        running[0] -= 1
        checked.add(snapshot.subject_id)
        return None

    monkeypatch.setattr(watcher, "_revocation_reason", slow_but_healthy)
    due = time.monotonic() - revocation.RENEWAL_INTERVAL_SECONDS
    for index in range(10):
        await watcher.watch(f"sid-{index}", _snapshot(due))

    async with asyncio.timeout(3.0):
        while len(checked) < 10:
            await asyncio.sleep(SHORT_SECONDS)
    await watcher.close()

    server.disconnect.assert_not_awaited()
    # The pool size does not cap how many checks wait on Kratos at once.
    assert running[1] == 2


@pytest.mark.asyncio
async def test_a_renewal_that_never_gets_a_slot_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(revocation, "MAX_CONCURRENT_RENEWALS", 0)
    server = _server()
    watcher = _watcher(server)
    check = AsyncMock(return_value=None)
    monkeypatch.setattr(watcher, "_revocation_reason", check)

    await watcher.watch("sid", _snapshot(time.monotonic() - revocation.MAX_STALE_SECONDS + 0.05))
    await _until_evicted(server)
    await watcher.close()

    check.assert_not_awaited()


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


@pytest.mark.asyncio
async def test_a_dead_checker_is_still_evicted_at_the_stale_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    watcher = _watcher(server)

    async def crash(*_args: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(watcher, "_run", crash)
    monkeypatch.setattr(revocation, "MAX_STALE_SECONDS", SHORT_SECONDS)

    await watcher.watch("sid", _snapshot(time.monotonic()))
    await _until_evicted(server)
    await watcher.close()

    server.disconnect.assert_awaited_once_with("sid", namespace="/")
