"""Shared maintainer-test builders and command recorders."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Protocol

import pytest


class SkillFactory(Protocol):
    def __call__(
        self,
        root: Path,
        name: str,
        filename: str = "SKILL.md",
        declared: str | None = "default",
    ) -> Path: ...


class ProjectFactory(Protocol):
    def __call__(
        self,
        root: Path,
        local: tuple[str, ...],
        packages: tuple[str, ...] = (),
        *,
        readme: bool = True,
    ) -> Path: ...


class LowercaseImplementFactory(Protocol):
    def __call__(self, root: Path) -> tuple[Path, Path]: ...


class FakeUpstreamFactory(Protocol):
    def __call__(
        self,
        drift: ModuleType,
        *,
        incoming: Path,
        lock: str,
        versions: Mapping[str, str],
    ) -> list[tuple[list[str], Path]]: ...


class RecordingGH:
    """Queue observed gh command responses and expose their ordered log."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self._state: dict[str, object] = {"responses": [], "log": []}
        self._write()

    def respond(self, command: str, stdout: str = "", returncode: int = 0) -> None:
        self._state = json.loads(self.state_path.read_text(encoding="utf-8"))
        responses = self._state["responses"]
        assert isinstance(responses, list)
        responses.append({"command": command, "stdout": stdout, "returncode": returncode})
        self._write()

    @property
    def log(self) -> list[dict[str, object]]:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        log = state["log"]
        assert isinstance(log, list)
        return log

    @property
    def pending(self) -> int:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        responses = state["responses"]
        assert isinstance(responses, list)
        return len(responses)

    def _write(self) -> None:
        self.state_path.write_text(json.dumps(self._state), encoding="utf-8")


@pytest.fixture
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep git from reading the developer's config or discovering repos above tmp_path."""
    assert shutil.which("git") is not None, "git binary is required for these tests"
    gitconfig = tmp_path.parent / f"{tmp_path.name}.gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def skill() -> SkillFactory:
    """Build the same minimal direct skill entry used by ownership tests."""

    def build(
        root: Path,
        name: str,
        filename: str = "SKILL.md",
        declared: str | None = "default",
    ) -> Path:
        entry = root / name / filename
        entry.parent.mkdir(parents=True, exist_ok=True)
        frontmatter = f"name: {name if declared == 'default' else declared}\n" if declared else ""
        entry.write_text(f'---\n{frontmatter}description: "Test skill."\n---\n', encoding="utf-8")
        return entry

    return build


@pytest.fixture
def project(skill: SkillFactory) -> ProjectFactory:
    """Build a project tree with ownership inventory and optional README."""

    def build(
        root: Path,
        local: tuple[str, ...],
        packages: tuple[str, ...] = (),
        *,
        readme: bool = True,
    ) -> Path:
        skills = root / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "hand-authored.txt").write_text("".join(f"{name}\n" for name in local), encoding="utf-8")
        if readme:
            rows = "".join(f"- `{name}/` from Test Package 1.0\n" for name in packages)
            (skills / "README.md").write_text(
                f"# Vendored package skills\n\n{rows}Keep upstream skills directly under `.claude/skills/<name>/`.\n",
                encoding="utf-8",
            )
        for name in (*local, *packages):
            skill(skills, name)
        return skills

    return build


@pytest.fixture
def lowercase_implement(
    project: ProjectFactory,
    skill: SkillFactory,
) -> LowercaseImplementFactory:
    """Build the hand-authored lowercase `implement/skill.md` exception."""

    def build(root: Path) -> tuple[Path, Path]:
        skills = project(root, ("implement",))
        (skills / "implement" / "SKILL.md").unlink()
        entry = skill(skills, "implement", "skill.md")
        (skills / "README.md").write_text(
            "# Vendored package skills\n\n- `implement/` from Future Package 1.0\n",
            encoding="utf-8",
        )
        return skills, entry

    return build


@pytest.fixture
def recording_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingGH:
    """Put a strict, ordered gh recorder first on PATH for one test."""
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    state_path = tmp_path / "gh-state.json"
    recorder = RecordingGH(state_path)
    executable = binary_dir / "gh"
    executable.write_text(
        "#!" + sys.executable + "\n"
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        f"state_path = Path({str(state_path)!r})\n"
        "state = json.loads(state_path.read_text(encoding='utf-8'))\n"
        "args = sys.argv[1:]\n"
        "command = ' '.join(args[:2])\n"
        "body = None\n"
        "for index, arg in enumerate(args):\n"
        "    if arg == '--body-file' and index + 1 < len(args):\n"
        "        body = Path(args[index + 1]).read_text(encoding='utf-8')\n"
        "    elif arg.startswith('--body-file='):\n"
        "        body = Path(arg.split('=', 1)[1]).read_text(encoding='utf-8')\n"
        "state['log'].append({'args': args, 'body': body})\n"
        "responses = state['responses']\n"
        "if not responses or responses[0]['command'] != command:\n"
        "    state_path.write_text(json.dumps(state), encoding='utf-8')\n"
        "    print('unexpected gh invocation: ' + command, file=sys.stderr)\n"
        "    raise SystemExit(97)\n"
        "response = responses.pop(0)\n"
        "state_path.write_text(json.dumps(state), encoding='utf-8')\n"
        "stdout = response['stdout']\n"
        "if '__HEAD_SHA__' in stdout:\n"
        "    result = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True)\n"
        "    head = result.stdout.strip()\n"
        "    stdout = stdout.replace('__HEAD_SHA__', head)\n"
        "sys.stdout.write(stdout)\n"
        "sys.exit(response['returncode'])\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return recorder


@pytest.fixture
def fake_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeUpstreamFactory:
    """Fake only discovery's network commands; git and the collision checker run for real.

    Scan entries follow the redacted capture of the pinned scanner in test_skill_drift.py.
    """
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    monkeypatch.delenv("SKILL_DRIFT_TOKEN", raising=False)

    def install(
        drift: ModuleType,
        *,
        incoming: Path,
        lock: str,
        versions: Mapping[str, str],
    ) -> list[tuple[list[str], Path]]:
        commands: list[tuple[list[str], Path]] = []
        real_run = drift.run_command
        scan = {
            "skills": [
                {"name": name, "package": name, "version": version, "path": "/redacted/skill-path"}
                for name, version in versions.items()
            ],
            "warnings": [],
        }

        def run(
            command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
        ) -> subprocess.CompletedProcess[str]:
            args = list(command)
            commands.append((args, cwd))
            stdout = ""
            if args[0] == "git":
                completed: subprocess.CompletedProcess[str] = real_run(args, cwd=cwd, env=env)
                return completed
            if args[:2] == ["uv", "lock"]:
                (cwd / "uv.lock").write_text(lock, encoding="utf-8")
            elif args[:2] == ["uv", "run"]:
                script = args.index("scripts/check_skill_collisions.py")
                return subprocess.run(
                    [sys.executable, *args[script:]], cwd=cwd, capture_output=True, text=True, check=False
                )
            elif args[0] == "uvx" and args[2] == "install":
                shutil.copytree(incoming, cwd / ".claude" / "skills")
            elif args[0] == "uvx" and args[2] == "scan":
                stdout = json.dumps(scan)
            elif args[:2] != ["uv", "sync"]:
                pytest.fail(f"unexpected discovery command: {args}")
            return subprocess.CompletedProcess(args, 0, stdout, "")

        monkeypatch.setattr(drift, "run_command", run)
        return commands

    return install
