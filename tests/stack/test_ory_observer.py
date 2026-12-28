"""The observer reads back what the real Socket.IO server saved. Needs no Docker."""

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
from typing import Any

import ory_observer
import pytest
import socketio

ENGINE_SID = "engine-sid"
SAVED = {"subject": "subject", "issuer": "issuer", "user_id": "user", "org_id": "organization"}


def _server(monkeypatch: pytest.MonkeyPatch, *, admit: bool) -> socketio.AsyncServer:
    """A real server holding one Engine.IO connection, saving a session as the application does."""
    server = socketio.AsyncServer(async_mode="asgi")

    async def connect(sid: str, _environ: dict[str, Any], _auth: dict[str, Any]) -> bool:
        if admit:
            await server.save_session(sid, SAVED)
        return admit

    async def discard(*_args: object) -> None:
        return None

    server.on("connect", connect)
    monkeypatch.setattr(server, "_send_packet", discard)
    socket = import_module("engineio.async_socket").AsyncSocket(server.eio, ENGINE_SID)
    server.eio.sockets[ENGINE_SID] = socket
    server.environ[ENGINE_SID] = {"HTTP_AUTHORIZATION": "Bearer token"}
    server.manager.initialize()
    return server


@pytest.mark.parametrize(("admit", "session"), [(True, SAVED), (False, None)], ids=["admitted", "refused"])
async def test_a_connect_records_the_session_the_server_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, admit: bool, session: dict[str, str] | None
) -> None:
    observations = tmp_path / "observations.jsonl"
    monkeypatch.setattr(ory_observer, "OBSERVATIONS", observations)
    monkeypatch.setattr(ory_observer, "_verify_bearer", lambda _value: ({"iss": "issuer"}, "subject"))
    server = _server(monkeypatch, admit=admit)
    ory_observer._observe_sockets(server)

    await server._handle_connect(ENGINE_SID, "/", {"org_id": "organization"})

    records = [json.loads(line) for line in observations.read_text(encoding="utf-8").splitlines()]
    connected = next(item for item in records if item["kind"] == "connect")
    assert (connected["accepted"], connected["issuer"], connected["session"]) == (admit, "issuer", session)
