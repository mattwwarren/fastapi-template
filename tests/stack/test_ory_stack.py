"""The disposable stack leaves no secrets behind. Needs no Docker."""

from __future__ import annotations

from pathlib import Path

import pytest
from ory_stack import StackError, run


def test_a_failed_command_writes_none_of_its_output_to_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The removed branch logged only under the user's cache directory.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    workdir = tmp_path / ".cache" / "run"
    workdir.mkdir(parents=True)

    with pytest.raises(StackError) as failure:
        run(["sh", "-c", "echo secret-password >&2; exit 3"], cwd=workdir, label="operator-role")

    assert "secret-password" not in str(failure.value)
    assert list(workdir.iterdir()) == []
