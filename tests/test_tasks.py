"""Tests for the copier post-generation tasks in _tasks.py."""

import importlib.util
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

import pytest
import yaml

TASKS_PATH = Path(__file__).resolve().parent.parent / "_tasks.py"
GIT = shutil.which("git")
NESTED_CI_NOTICE = "The generated .github/workflows/ci.yml is inside a project subdirectory"
ROOT_WORKFLOW_PATH_FILTER_COUNT = 2


class NestedProjectCase(NamedTuple):
    nested_parts: tuple[str, ...]
    expected_filter: str
    linked_worktree: bool
    root_workflow_exists: bool


def _load_tasks_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_tasks", TASKS_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> None:
    assert GIT is not None
    subprocess.run([GIT, *args], cwd=cwd, check=True, capture_output=True, text=True)


def _git_path() -> str:
    assert GIT is not None
    return GIT


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    return path


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main = _init_repo(tmp_path / "main")
    (main / "README.md").write_text("hello\n")
    _git(main, "add", "README.md")
    _git(main, "commit", "-q", "-m", "initial")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(worktree))
    return main, worktree


def _which_without(*missing: str) -> Callable[[str], str | None]:
    real_which = shutil.which

    def fake_which(name: str) -> str | None:
        if name in missing:
            return None
        return real_which(name)

    return fake_which


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep git from reading the developer's config or discovering repos above tmp_path."""
    assert GIT is not None, "git binary is required for these tests"
    gitconfig = tmp_path.parent / f"{tmp_path.name}.gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def tasks() -> ModuleType:
    return _load_tasks_module()


def test_install_precommit_skips_when_not_a_git_repo(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is False
    assert "Not a git repository" in captured.out
    assert "git init" in captured.out
    assert captured.err == ""


def test_install_precommit_skips_in_linked_worktree(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main, worktree = _init_repo_with_worktree(tmp_path)
    monkeypatch.chdir(worktree)

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is False
    assert "worktree" in captured.out
    assert "shared across all worktrees" in captured.out
    assert captured.err == ""
    assert not (main / ".git" / "hooks" / "pre-commit").exists()


@pytest.mark.parametrize("existing_hook", [False, True], ids=["no-hook", "existing-hook"])
def test_install_precommit_skips_in_nested_project_without_touching_parent_hooks(
    existing_hook: bool,
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent = _init_repo(tmp_path)
    generated = parent / "services" / "generated"
    generated.mkdir(parents=True)
    (generated / ".pre-commit-config.yaml").write_text("repos: []\n")

    hooks_dir = parent / ".git" / "hooks"
    if existing_hook:
        (hooks_dir / "pre-commit").write_bytes(b"existing parent hook\n")
    hooks_before = {path.name: path.read_bytes() for path in hooks_dir.iterdir() if path.is_file()}

    monkeypatch.chdir(generated)
    result = tasks.install_precommit()

    captured = capsys.readouterr()
    hooks_after = {path.name: path.read_bytes() for path in hooks_dir.iterdir() if path.is_file()}
    assert result is False
    assert hooks_after == hooks_before
    assert "Git top-level" in captured.out
    assert "skipping" in captured.out
    assert captured.err == ""


def test_install_precommit_installs_hooks_in_real_repo(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_repo(tmp_path)
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    monkeypatch.chdir(tmp_path)

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is True
    assert (tmp_path / ".git" / "hooks" / "pre-commit").exists()
    assert "Pre-commit hooks installed" in captured.out
    assert captured.err == ""


def test_skill_collision_precommit_hook_passes_then_fails_on_collision(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parent.parent
    precommit_path = shutil.which("pre-commit")
    assert precommit_path is not None, "pre-commit executable is required for this integration test"
    config = yaml.safe_load((source / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [
        hook
        for repository in config["repos"]
        if repository["repo"] == "local"
        for hook in repository["hooks"]
        if hook["id"] == "check-skill-collisions"
    ]
    assert len(hooks) == 1, "repository config must define exactly one collision hook"

    _init_repo(tmp_path)
    (tmp_path / ".pre-commit-config.yaml").write_text(
        yaml.safe_dump({"repos": [{"repo": "local", "hooks": hooks}]}, sort_keys=False),
        encoding="utf-8",
    )
    script_target = tmp_path / "scripts" / "check_skill_collisions.py"
    script_target.parent.mkdir()
    shutil.copyfile(source / "scripts" / "check_skill_collisions.py", script_target)

    skills_root = tmp_path / ".claude" / "skills"
    skills_root.mkdir(parents=True)
    (skills_root / "hand-authored.txt").write_text("local-skill\n", encoding="utf-8")
    (skills_root / "README.md").write_text(
        "# Vendored package skills\n\n"
        "- `package-skill/` from Test Package 1.0\n\n"
        "Keep upstream skills directly under `.claude/skills/<name>/`.\n",
        encoding="utf-8",
    )
    for name in ("local-skill", "package-skill"):
        entry = skills_root / name / "SKILL.md"
        entry.parent.mkdir()
        entry.write_text(f"---\nname: {name}\ndescription: Test skill.\n---\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")

    def run_hook() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [precommit_path, "run", "check-skill-collisions", "--all-files"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    clean = run_hook()
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "check-skill-collisions" in clean.stdout

    (skills_root / "README.md").write_text(
        "# Vendored package skills\n\n"
        "- `package-skill/` from Test Package 1.0\n"
        "- `local-skill/` from Future Test Package 1.0\n\n"
        "Keep upstream skills directly under `.claude/skills/<name>/`.\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".claude/skills/README.md")

    collision = run_hook()
    output = collision.stdout + collision.stderr
    assert collision.returncode != 0
    assert "check-skill-collisions" in output
    assert "local-skill" in output
    assert "Skip each conflicting upstream skill before copying" in output


def test_install_precommit_skips_when_pre_commit_binary_missing(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tasks.shutil, "which", _which_without("pre-commit"))

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is False
    assert "pre-commit not found" in captured.out
    assert not (tmp_path / ".git" / "hooks" / "pre-commit").exists()


def test_install_precommit_skips_when_git_binary_missing(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tasks.shutil, "which", _which_without("git"))

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is False
    assert "Not a git repository" in captured.out
    assert captured.err == ""


def test_install_precommit_reports_real_failure(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_repo(tmp_path / "project")
    monkeypatch.chdir(tmp_path / "project")
    failing_precommit = tmp_path / "bin" / "pre-commit"
    failing_precommit.parent.mkdir()
    failing_precommit.write_text("#!/bin/sh\nexit 1\n")
    failing_precommit.chmod(0o755)
    real_which = shutil.which

    def which_failing_precommit(name: str) -> str | None:
        if name == "pre-commit":
            return str(failing_precommit)
        return real_which(name)

    monkeypatch.setattr(tasks.shutil, "which", which_failing_precommit)

    result = tasks.install_precommit()

    captured = capsys.readouterr()
    assert result is False
    assert "Failed to install pre-commit hooks" in captured.err
    assert "pre-commit install" in captured.out


def test_git_dirs_returns_none_outside_git_repo(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    assert tasks._git_dirs(_git_path()) is None


def test_git_dirs_equal_in_normal_repo(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    dirs = tasks._git_dirs(_git_path())

    assert dirs is not None
    git_dir, common_dir = dirs
    assert Path(git_dir).resolve() == Path(common_dir).resolve()


def test_git_dirs_equal_in_subdirectory_of_normal_repo(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_repo(tmp_path)
    subdir = tmp_path / "services" / "generated"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)

    dirs = tasks._git_dirs(_git_path())

    assert dirs is not None
    git_dir, common_dir = dirs
    assert Path(git_dir).resolve() == Path(common_dir).resolve()


def test_git_dirs_differs_for_linked_worktree(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, worktree = _init_repo_with_worktree(tmp_path)
    monkeypatch.chdir(worktree)

    dirs = tasks._git_dirs(_git_path())

    assert dirs is not None
    git_dir, common_dir = dirs
    assert Path(git_dir).resolve() != Path(common_dir).resolve()


@pytest.mark.parametrize(
    "case",
    [
        NestedProjectCase(("api",), "api/**", False, True),
        NestedProjectCase(("services", "quoted directory's api"), "services/quoted directory's api/**", False, True),
        NestedProjectCase(("services", "glob[1]?*+!", "api"), r"services/glob\[1\]\?\*\+\!/api/**", False, True),
        NestedProjectCase(("services", "api"), "services/api/**", True, True),
        NestedProjectCase(("api",), "api/**", False, False),
    ],
    ids=["api", "spaces-and-quote", "literal-glob-characters", "linked-worktree", "missing-parent-workflow"],
)
def test_main_reports_root_workflow_filters_for_nested_projects(
    case: NestedProjectCase,
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nested_parts = case.nested_parts
    expected_filter = case.expected_filter
    linked_worktree = case.linked_worktree
    root_workflow_exists = case.root_workflow_exists
    if linked_worktree:
        _, parent = _init_repo_with_worktree(tmp_path)
    else:
        parent = _init_repo(tmp_path / "parent")
    root_workflow = parent / ".github" / "workflows" / "ci.yml"
    root_bytes = b"name: Parent CI\non:\n  push:\n"
    if root_workflow_exists:
        root_workflow.parent.mkdir(parents=True)
        root_workflow.write_bytes(root_bytes)

    project = parent.joinpath(*nested_parts)
    project.mkdir(parents=True)
    nested_workflow = project / ".github" / "workflows" / "ci.yml"
    nested_workflow.parent.mkdir(parents=True)
    nested_bytes = b"name: Nested CI reference\non:\n  push:\n"
    nested_workflow.write_bytes(nested_bytes)

    monkeypatch.chdir(project)
    monkeypatch.setattr(tasks.shutil, "which", _which_without("uv", "pre-commit"))

    exit_code = tasks.main()

    output = capsys.readouterr().out
    assert exit_code == 0
    assert output.count(NESTED_CI_NOTICE) == 1
    assert "repository-root .github/workflows/" in output
    assert "dedicated root workflow for this service" in output
    assert output.count(f"paths: [{json.dumps(expected_filter)}]") == ROOT_WORKFLOW_PATH_FILTER_COUNT
    assert '"on":' in output
    assert str(parent) not in output
    if root_workflow_exists:
        assert root_workflow.read_bytes() == root_bytes
    else:
        assert not root_workflow.exists()
    assert nested_workflow.read_bytes() == nested_bytes


@pytest.mark.parametrize(
    "location",
    ["git-root", "linked-worktree-root", "standalone-directory", "git-missing"],
)
def test_main_does_not_report_nested_ci_without_a_nested_git_prefix(
    location: str,
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if location == "linked-worktree-root":
        _, root = _init_repo_with_worktree(tmp_path)
    elif location == "git-root":
        root = _init_repo(tmp_path)
    else:
        root = tmp_path
    monkeypatch.chdir(root)
    missing = ("uv", "pre-commit", "git") if location == "git-missing" else ("uv", "pre-commit")
    monkeypatch.setattr(tasks.shutil, "which", _which_without(*missing))

    exit_code = tasks.main()

    assert exit_code == 0
    assert NESTED_CI_NOTICE not in capsys.readouterr().out


def test_main_summary_warns_when_hooks_not_installed(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tasks.shutil, "which", _which_without("uv"))

    exit_code = tasks.main()

    output = capsys.readouterr().out
    summary = output.split("Step 4/4")[-1]
    assert exit_code == 0
    assert "Pre-commit hooks are not installed" in summary
    assert NESTED_CI_NOTICE not in output


def test_main_summary_confirms_when_hooks_installed(
    tasks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tasks.shutil, "which", _which_without("uv"))

    exit_code = tasks.main()

    summary = capsys.readouterr().out.split("Step 4/4")[-1]
    assert exit_code == 0
    assert "ready for development" in summary
    assert "not installed" not in summary
