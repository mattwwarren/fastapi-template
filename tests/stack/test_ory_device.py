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


def _adb_in(directory: Path) -> Path:
    adb = directory / "adb"
    adb.parent.mkdir(parents=True)
    adb.write_text("#!/bin/sh\n", encoding="utf-8")
    adb.chmod(0o755)
    return adb


@pytest.mark.parametrize("on_path", [True, False], ids=["adb-on-path", "sdk-only"])
def test_adb_comes_from_path_and_else_from_the_sdk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_path: bool
) -> None:
    sdk_adb = _adb_in(tmp_path / "sdk" / "platform-tools")
    host = tmp_path / "bin"
    host_adb = _adb_in(host) if on_path else None
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(host))

    assert Device("emulator-5554").adb_path == str(host_adb or sdk_adb)
    # The companion's scripts look adb up by name: the host's entries stay ahead of the SDK's.
    assert ory_device.android_environment()["PATH"].split(":") == [str(host), str(sdk_adb.parent)]


def test_a_home_nothing_warmed_reports_no_reuse(tmp_path: Path) -> None:
    assert ory_device.build_reuse(tmp_path) is None


def _warmed(home: Path, report: str | None) -> Path:
    script = home / ory_device.BUILD_CACHE_SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text(ory_device.BUILD_CACHE_INIT, encoding="utf-8")
    (home / ory_device.COLD_REPORT).write_text("from_cache=5 executed=45 seconds=400\n", encoding="utf-8")
    if report is not None:
        (home / ory_device.BUILD_REPORT).write_text(report, encoding="utf-8")
    return home


def test_a_build_that_reused_the_warmed_cache_is_reported(tmp_path: Path) -> None:
    home = _warmed(tmp_path, "from_cache=12 executed=38 seconds=200\n")

    assert ory_device.build_reuse(home) == "from_cache=12 executed=38 seconds=200 cold_from_cache=5"


@pytest.mark.parametrize("report", [None, "from_cache=5 executed=45 seconds=400\n"], ids=["no-report", "as-cold"])
def test_a_warmed_home_the_build_did_not_reuse_fails(tmp_path: Path, report: str | None) -> None:
    with pytest.raises(DeviceError, match="reused nothing"):
        ory_device.build_reuse(_warmed(tmp_path, report))


def test_a_termination_signal_unwinds_through_the_teardown() -> None:
    with pytest.raises(DeviceError, match="SIGTERM"):
        interrupted(signal.SIGTERM, None)
