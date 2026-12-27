"""The disposable stack leaves no secrets behind. Needs no Docker."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from ory_stack import STATE_FILE, Stack, StackError, run


def test_a_failed_command_writes_none_of_its_output_to_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The removed branch logged only under the user's cache directory.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    workdir = tmp_path / ".cache" / "run"
    workdir.mkdir(parents=True)

    with pytest.raises(StackError) as failure:
        run(["sh", "-c", "echo secret-password >&2; exit 3"], cwd=workdir, label="operator-role")

    assert "secret-password" not in str(failure.value)
    assert list(workdir.iterdir()) == []


def _stack(workdir: Path) -> Stack:
    config = workdir / "ory-config"
    config.mkdir()
    (config / "secret").write_text("key", encoding="utf-8")
    (workdir / "api").mkdir()
    env = {
        "KRATOS_CONFIG_DIR": str(config),
        "ORY_EDGE_PORT": "1",
        "KRATOS_PORT": "2",
        "FASTAPI_IMAGE": "none",
        "GATEWAY_POLICY_TOKEN": "",
    }
    stack = Stack(workdir, {"project": "gate", "env": env})
    stack.save()
    return stack


def test_teardown_after_a_partial_startup_removes_the_private_files(tmp_path: Path) -> None:
    _stack(tmp_path).down()

    assert not (tmp_path / "ory-config").exists()
    assert not (tmp_path / STATE_FILE).exists()


def test_a_failing_compose_down_still_removes_the_private_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stack = _stack(tmp_path)
    (tmp_path / "api" / "compose.gate.yaml").write_text("", encoding="utf-8")
    (tmp_path / "ory-config" / "oathkeeper.yaml").write_text("", encoding="utf-8")

    def refuse(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", "")

    monkeypatch.setattr(subprocess, "run", refuse)

    with pytest.raises(StackError):
        stack.down()

    assert not (tmp_path / "ory-config").exists()
    assert not (tmp_path / STATE_FILE).exists()
