"""The device gate touches only its own emulator. Needs no Android tooling."""

from __future__ import annotations

import subprocess
from typing import cast

import pytest
from ory_device import Device, DeviceError, wait_for_boot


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
