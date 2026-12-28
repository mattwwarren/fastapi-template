"""The device gate touches only its own emulator. Needs no Android tooling."""

from __future__ import annotations

import signal
import subprocess
from pathlib import Path
from typing import cast

import ory_device
import pytest
from ory_device import Device, DeviceError, interrupted, teardown, wait_for_boot


class StubProcess:
    def poll(self) -> int | None:
        return None


class StubDevice:
    def __init__(self, avd_name: str) -> None:
        self.avd_name = avd_name
        self.calls: list[tuple[str, ...]] = []

    def adb(self, *arguments: str, check: bool = True) -> str:
        assert check is False
        self.calls.append(arguments)
        return "1\n" if arguments[0] == "shell" else f"{self.avd_name}\r\nOK\r\n"


def _boot(device: StubDevice) -> None:
    wait_for_boot(cast("subprocess.Popen[bytes]", StubProcess()), cast(Device, device), "ory-gate-mine")


def test_our_own_emulator_is_accepted() -> None:
    _boot(StubDevice("ory-gate-mine"))


def test_another_emulator_on_our_port_is_refused_before_it_is_touched() -> None:
    device = StubDevice("ory-gate-theirs")

    with pytest.raises(DeviceError, match="does not belong"):
        _boot(device)

    assert [call[:2] for call in device.calls] == [("shell", "getprop"), ("emu", "avd")]


class HungDevice:
    serial = "emulator-5554"

    def adb(self, *_arguments: str, check: bool = True) -> str:
        assert check is False
        raise subprocess.TimeoutExpired(["adb"], 120)


class StoppingProcess:
    def __init__(self) -> None:
        self.killed = False

    def wait(self, timeout: float) -> int:
        if not self.killed:
            raise subprocess.TimeoutExpired(["emulator"], timeout)
        return 0

    def kill(self) -> None:
        self.killed = True


def test_a_hung_emulator_kill_still_stops_the_process_and_deletes_the_avd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    deleted: list[str] = []
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    monkeypatch.setattr(ory_device, "run", lambda command, **_kwargs: deleted.append(command[-1]))
    (tmp_path / "device.json").write_text("{}", encoding="utf-8")
    process = StoppingProcess()
    previous = {handled: signal.getsignal(handled) for handled in ory_device.TEARDOWN_SIGNALS}

    try:
        teardown(
            cast("subprocess.Popen[bytes]", process),
            cast(Device, HungDevice()),
            "ory-gate-mine",
            tmp_path,
            owned=True,
        )
    finally:
        for handled, handler in previous.items():
            signal.signal(handled, handler)

    assert (process.killed, deleted) == (True, ["ory-gate-mine"])
    assert not (tmp_path / "device.json").exists()


def test_adb_comes_from_the_sdk_when_path_omits_platform_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adb = tmp_path / "platform-tools" / "adb"
    adb.parent.mkdir()
    adb.write_text("#!/bin/sh\n", encoding="utf-8")
    adb.chmod(0o755)
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")

    assert Device("emulator-5554").adb_path == str(adb)
    # The companion's scripts, run with this environment, find the same adb by name.
    assert ory_device.android_environment()["PATH"].split(":") == [str(adb.parent), "/usr/bin"]


def test_a_termination_signal_unwinds_through_the_teardown() -> None:
    with pytest.raises(DeviceError, match="SIGTERM"):
        interrupted(signal.SIGTERM, None)
