"""Tests for upstream skill discovery, drift summaries, and guarded publication."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from conftest import FakeUpstreamFactory, ProjectFactory, RecordingGH, SkillFactory

ROOT = Path(__file__).resolve().parents[1]
DRIFT_PATH = ROOT / "scripts" / "skill_drift.py"
REPOSITORY = "mattwwarren/fastapi-template"
PR_NUMBER = 42
SELECTED_NUMBER = 6
EXPECTED_GUARD_RUNS = 2
BOT_BRANCH_NAME = "bot/skill-drift"
BASE_LOCK = 'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.1.0"\n'
SCAN_CAPTURE = {
    "node_modules": "",
    "project_root": "/redacted/project",
    "target_environment": "/redacted/project/.venv",
    "skills": [
        {
            "description": "<redacted-description>",
            "name": "fastapi",
            "package": "fastapi",
            "version": "0.141.1",
            "path": "/redacted/skill-path",
        },
        {
            "description": "<redacted-description>",
            "name": "sqlmodel",
            "package": "sqlmodel",
            "version": "0.0.47",
            "path": "/redacted/skill-path",
        },
    ],
    "warnings": [],
}


pytestmark = pytest.mark.usefixtures("isolated_git")


def load_drift() -> ModuleType:
    spec = importlib.util.spec_from_file_location("skill_drift", DRIFT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


drift = load_drift()


def git(root: Path, *args: str) -> str:
    result = subprocess.run([git_path(), *args], cwd=root, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def git_path() -> str:
    executable = shutil.which("git")
    if executable is None:
        pytest.fail("git executable is required for these tests")
    return executable


def init_repo(root: Path, project: ProjectFactory, skill: SkillFactory) -> tuple[Path, str]:
    skills = project(root, ("implement",), ("fastapi",))
    (skills / "implement" / "SKILL.md").unlink()
    local_entry = skill(skills, "implement", "skill.md")
    local_entry.write_text(
        "---\nname: implement\ndescription: Local implementation guide.\n---\nlocal bytes\n",
        encoding="utf-8",
    )
    package_entry = skill(skills, "fastapi")
    package_entry.write_text(
        "---\nname: fastapi\ndescription: FastAPI skill.\n---\nbase content\n",
        encoding="utf-8",
    )
    (skills / "README.md").write_text(
        "# Vendored package skills\n\n"
        "These directories contain package skills, not hand-authored guidance.\n\n"
        "- `fastapi/` from FastAPI 0.1.0\n\n"
        "Keep upstream skills directly under `.claude/skills/<name>/`.\n\n"
        "## Upstream licenses\n\nMIT License (MIT)\n",
        encoding="utf-8",
    )
    (root / "uv.lock").write_text(BASE_LOCK, encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts" / "check_skill_collisions.py", scripts / "check_skill_collisions.py")
    git(root, "init", "-q", "--initial-branch=main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    source_sha = git(root, "rev-parse", "HEAD")
    remote = root.parent / "origin.git"
    subprocess.run([git_path(), "init", "-q", "--bare", "--initial-branch=main", str(remote)], check=True)
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-q", "origin", "HEAD:refs/heads/main")
    return remote, source_sha


def update_skill(root: Path, version: str, body: str) -> None:
    skill_path = root / ".claude" / "skills" / "fastapi" / "SKILL.md"
    skill_path.write_text(
        f"---\nname: fastapi\ndescription: FastAPI skill.\n---\n{body}\n",
        encoding="utf-8",
    )
    readme_path = root / ".claude" / "skills" / "README.md"
    current = readme_path.read_text(encoding="utf-8")
    readme_path.write_text(
        drift.render_inventory(current, [drift.Skill("fastapi", "fastapi", version)]),
        encoding="utf-8",
    )
    (root / "uv.lock").write_text(
        f'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    git(root, "add", "--", ".claude/skills", "uv.lock")


def seed_bot_branch(remote: Path, tmp_path: Path, version: str, body: str) -> str:
    checkout = tmp_path / f"bot-{version.replace('.', '-')}-{body.replace(' ', '-')[:8]}"
    subprocess.run([git_path(), "clone", "-q", str(remote), str(checkout)], check=True)
    git(checkout, "checkout", "-q", "-b", drift.BOT_BRANCH)
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.invalid")
    update_skill(checkout, version, body)
    git(checkout, "commit", "-q", "-m", "previous drift")
    git(checkout, "push", "-q", "origin", f"HEAD:refs/heads/{drift.BOT_BRANCH}")
    return git(checkout, "rev-parse", "HEAD")


def seed_unrelated_commit(remote: Path, tmp_path: Path) -> str:
    checkout = tmp_path / "race-source"
    subprocess.run([git_path(), "clone", "-q", str(remote), str(checkout)], check=True)
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.invalid")
    (checkout / "race.txt").write_text("concurrent remote update\n", encoding="utf-8")
    git(checkout, "add", "race.txt")
    git(checkout, "commit", "-q", "-m", "concurrent update")
    race_sha = git(checkout, "rev-parse", "HEAD")
    git(checkout, "push", "-q", "origin", f"{race_sha}:refs/heads/race-object")
    return race_sha


def move_ref_around_push(monkeypatch: pytest.MonkeyPatch, remote: Path, ref: str, sha: str, *, after: bool) -> None:
    """Simulate a concurrent writer just before the push starts, or just after it lands."""
    real_run = drift.run_checked

    def run(
        command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        pushing = list(command[:2]) == ["git", "push"]
        if pushing and not after:
            git(remote, "update-ref", ref, sha)
        result: subprocess.CompletedProcess[str] = real_run(command, cwd=cwd, env=env)
        if pushing and after:
            git(remote, "update-ref", ref, sha)
        return result

    monkeypatch.setattr(drift, "run_checked", run)


def pr_record(number: int, head_sha: str, **changes: object) -> dict[str, object]:
    repository = changes.pop("repository", REPOSITORY)
    head = changes.pop("head", "bot/skill-drift")
    base = changes.pop("base", "main")
    state = changes.pop("state", "OPEN")
    cross_repository = changes.pop("cross_repository", False)
    owner = repository if not cross_repository else "fork-owner/fastapi-template"
    record: dict[str, object] = {
        "baseRefName": base,
        "headRefName": head,
        "headRefOid": head_sha,
        "headRepository": {"id": "<redacted-id>", "name": "fastapi-template", "nameWithOwner": owner},
        "isCrossRepository": cross_repository,
        "number": number,
        "state": state,
        "url": f"https://github.com/{repository}/pull/{number}",
    }
    record.update(changes)
    return record


def queue_create(recording_gh: RecordingGH, *, final_prs: str = "[]", viewed: str | None = None) -> None:
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", "[]")
    recording_gh.respond("pr list", final_prs)
    recording_gh.respond("pr create", f"https://github.com/{REPOSITORY}/pull/41\n")
    recording_gh.respond("pr view", viewed or json.dumps(pr_record(41, "__HEAD_SHA__")))


def set_publish_env(monkeypatch: pytest.MonkeyPatch, source_sha: str, summary_path: Path) -> None:
    monkeypatch.setenv("SKILL_DRIFT_TOKEN", "recorded-secret-must-not-be-logged")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setenv("GITHUB_SHA", source_sha)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    summary_path.write_text("", encoding="utf-8")


@pytest.fixture
def publishing_repo(project: ProjectFactory, skill: SkillFactory) -> Callable[[Path], tuple[Path, str]]:
    def build(root: Path) -> tuple[Path, str]:
        return init_repo(root, project, skill)

    return build


def test_pinned_scan_capture_parses_names_packages_versions_and_paths() -> None:
    skills = drift.parse_scan(json.dumps(SCAN_CAPTURE))

    assert [(skill.name, skill.package, skill.version) for skill in skills] == [
        ("fastapi", "fastapi", "0.141.1"),
        ("sqlmodel", "sqlmodel", "0.0.47"),
    ]
    drift.validate_scan_versions(
        skills,
        'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.141.1"\n'
        '\n[[package]]\nname = "sqlmodel"\nversion = "0.0.47"\n',
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("not-json", "invalid JSON"),
        (json.dumps({"skills": [], "warnings": ["package scan failed"]}), "incomplete"),
        (json.dumps({"skills": [], "warnings": []}), "no skills"),
    ],
)
def test_scan_rejects_invalid_or_incomplete_discovery(payload: str, message: str) -> None:
    with pytest.raises(drift.DriftError, match=message):
        drift.parse_scan(payload)


def test_scan_rejects_duplicate_skill_names() -> None:
    duplicate = dict(SCAN_CAPTURE)
    duplicate["skills"] = [*SCAN_CAPTURE["skills"], SCAN_CAPTURE["skills"][0]]

    with pytest.raises(drift.DriftError, match="duplicate skill name"):
        drift.parse_scan(json.dumps(duplicate))


def package_lock(versions: Mapping[str, str]) -> str:
    records = "".join(f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n' for name, version in versions.items())
    return f"version = 1\n{records}"


@dataclass
class Upstream:
    """A hermetic checkout and the isolated tree the fake installer will produce."""

    repo: Path
    incoming: Path
    versions: dict[str, str]
    locked: dict[str, str]


@pytest.fixture
def upstream(project: ProjectFactory, skill: SkillFactory, tmp_path: Path) -> Upstream:
    repo = tmp_path / "repo"
    init_repo(repo, project, skill)
    (repo / "pyproject.toml").write_text(
        '[dependency-groups]\nskill-tools = ["library-skills==0.0.5"]\n', encoding="utf-8"
    )
    reference = repo / ".claude" / "skills" / "fastapi" / "references" / "old.md"
    reference.parent.mkdir()
    reference.write_text("old reference\n", encoding="utf-8")
    unrelated = repo / "notes.md"
    unrelated.write_text("committed notes\n", encoding="utf-8")
    commit_all(repo)
    # Dirt outside the scoped paths must neither count as drift nor enter the patch.
    unrelated.write_text("uncommitted edit\n", encoding="utf-8")
    incoming = tmp_path / "upstream-skills"
    shutil.copytree(repo / ".claude" / "skills" / "fastapi", incoming / "fastapi")
    return Upstream(repo, incoming, {"fastapi": "0.1.0"}, {"fastapi": "0.1.0"})


def lock_only(state: Upstream, _skill: SkillFactory) -> set[str]:
    state.locked["starlette"] = "1.0.0"
    return {"uv.lock"}


def content_only(state: Upstream, _skill: SkillFactory) -> set[str]:
    entry = state.incoming / "fastapi" / "SKILL.md"
    entry.write_text(entry.read_text(encoding="utf-8") + "more guidance\n", encoding="utf-8")
    return {".claude/skills/fastapi/SKILL.md"}


def new_skill(state: Upstream, skill: SkillFactory) -> set[str]:
    skill(state.incoming, "sqlmodel")
    state.versions["sqlmodel"] = state.locked["sqlmodel"] = "0.3.0"
    return {".claude/skills/sqlmodel/SKILL.md", ".claude/skills/README.md", "uv.lock"}


def added_reference(state: Upstream, _skill: SkillFactory) -> set[str]:
    (state.incoming / "fastapi" / "references" / "new.md").write_text("new reference\n", encoding="utf-8")
    return {".claude/skills/fastapi/references/new.md"}


def removed_reference(state: Upstream, _skill: SkillFactory) -> set[str]:
    (state.incoming / "fastapi" / "references" / "old.md").unlink()
    return {".claude/skills/fastapi/references/old.md"}


def discover_into(
    state: Upstream, fake_upstream: FakeUpstreamFactory, patch_path: Path
) -> tuple[bool, list[tuple[list[str], Path]]]:
    commands = fake_upstream(drift, incoming=state.incoming, lock=package_lock(state.locked), versions=state.versions)
    return drift.discover(state.repo, patch_path), commands


def publication_clone(repo: Path, tmp_path: Path) -> Path:
    checkout = tmp_path / "publication"
    subprocess.run([git_path(), "clone", "-q", str(repo), str(checkout)], check=True)
    return checkout


def test_discover_clean_week_skips_gh_and_publication(
    upstream: Upstream,
    fake_upstream: FakeUpstreamFactory,
    tmp_path: Path,
) -> None:
    patch_path = tmp_path / "drift.patch"

    drifted, commands = discover_into(upstream, fake_upstream, patch_path)

    assert drifted is False
    assert (tmp_path / "github-output").read_text(encoding="utf-8") == "drift=false\n"
    assert not patch_path.exists()
    guards = [command for command, _ in commands if command[:2] == ["uv", "run"]]
    assert len(guards) == EXPECTED_GUARD_RUNS
    assert "--incoming" in guards[0]
    assert "--incoming" not in guards[1]
    assert all("gh" not in command for command, _ in commands)
    temp_cwds = [cwd for command, cwd in commands if command[0] == "uvx" or command[:2] == ["uv", "sync"]]
    assert temp_cwds
    assert all(cwd.parent.parent == tmp_path / "runner-temp" for cwd in temp_cwds)


@pytest.mark.parametrize("change", [lock_only, content_only, new_skill, added_reference, removed_reference])
def test_discover_drift_writes_a_patch_that_publication_accepts(
    change: Callable[[Upstream, SkillFactory], set[str]],
    upstream: Upstream,
    skill: SkillFactory,
    fake_upstream: FakeUpstreamFactory,
    tmp_path: Path,
) -> None:
    expected = change(upstream, skill)
    patch_path = tmp_path / "drift.patch"

    drifted, _ = discover_into(upstream, fake_upstream, patch_path)

    assert drifted is True
    assert (tmp_path / "github-output").read_text(encoding="utf-8") == "drift=true\n"
    checkout = publication_clone(upstream.repo, tmp_path)
    assert set(drift.prepare_publication(checkout, patch_path)) == expected


def test_discover_includes_gitignored_skill_files_but_not_bytecode(
    upstream: Upstream,
    fake_upstream: FakeUpstreamFactory,
    tmp_path: Path,
) -> None:
    (upstream.repo / ".gitignore").write_text(".env.*\n__pycache__/\n", encoding="utf-8")
    commit_all(upstream.repo)
    references = upstream.incoming / "fastapi" / "references"
    (references / ".env.example").write_text("EXAMPLE=1\n", encoding="utf-8")
    cache = references / "__pycache__"
    cache.mkdir()
    (cache / "example.cpython-314.pyc").write_bytes(b"bytecode")
    patch_path = tmp_path / "drift.patch"

    drifted, _ = discover_into(upstream, fake_upstream, patch_path)

    assert drifted is True
    checkout = publication_clone(upstream.repo, tmp_path)
    assert drift.prepare_publication(checkout, patch_path) == [".claude/skills/fastapi/references/.env.example"]


def test_discover_patch_preserves_non_utf8_reference_bytes(
    upstream: Upstream,
    fake_upstream: FakeUpstreamFactory,
    tmp_path: Path,
) -> None:
    source = upstream.incoming / "fastapi" / "references" / "latin1.md"
    source.write_bytes("café\n".encode("latin-1"))
    patch_path = tmp_path / "drift.patch"

    discover_into(upstream, fake_upstream, patch_path)
    checkout = publication_clone(upstream.repo, tmp_path)
    drift.prepare_publication(checkout, patch_path)

    staged = git(checkout, "rev-parse", ":.claude/skills/fastapi/references/latin1.md")
    assert staged == git(checkout, "hash-object", str(source))


def test_missing_collision_guard_blocks_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[Sequence[str]] = []

    def missing_guard(
        command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        _ = (cwd, env)
        return subprocess.CompletedProcess(command, 2, "", "cannot open collision guard")

    monkeypatch.setattr(drift, "run_command", missing_guard)

    with pytest.raises(drift.DriftError, match="collision guard failed"):
        drift.run_collision_check(tmp_path, None)

    assert len(calls) == 1
    assert calls[0][-1] == "scripts/check_skill_collisions.py"


def test_install_failure_stops_before_scan_or_replacement(
    project: ProjectFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    skills = project(root, (), ("fastapi",))
    (root / "pyproject.toml").write_text(
        '[dependency-groups]\nskill-tools = ["library-skills==0.0.5"]\n', encoding="utf-8"
    )
    (root / "uv.lock").write_text(BASE_LOCK, encoding="utf-8")
    previous_skill = (skills / "fastapi" / "SKILL.md").read_bytes()
    commands: list[list[str]] = []

    def failed_install(
        command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        args = list(command)
        commands.append(args)
        _ = (cwd, env)
        failed = command[0] == "uvx" and command[2] == "install"
        return subprocess.CompletedProcess(args, 2 if failed else 0, "", "installer failed" if failed else "")

    monkeypatch.setattr(drift, "run_command", failed_install)

    with pytest.raises(drift.DriftError, match="installer failed"):
        drift.discover(root, tmp_path / "drift.patch")

    assert [command[0] for command in commands] == ["uv", "uv", "uvx"]
    assert commands[-1][2] == "install"
    assert (skills / "fastapi" / "SKILL.md").read_bytes() == previous_skill
    assert not (tmp_path / "drift.patch").exists()


def test_scoped_diff_error_is_not_treated_as_drift(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def failed_diff(
        command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        _ = (cwd, env)
        failed = command[1] == "diff"
        return subprocess.CompletedProcess(command, 2 if failed else 0, "", "diff failed" if failed else "")

    monkeypatch.setattr(drift, "run_command", failed_diff)

    with pytest.raises(drift.DriftError, match="scoped git diff failed"):
        drift.git_diff_code(tmp_path, ["fastapi"])


def test_inventory_grammar_is_the_collision_checkers_and_needs_no_pyyaml() -> None:
    source = "# Vendored package skills\n\n* `fastapi/` from FastAPI 0.1.0\n"
    with pytest.raises(drift.DriftError, match="malformed package row"):
        drift.parse_inventory(source)
    script = (
        "import runpy, sys\n"
        "sys.modules['yaml'] = None\n"
        "module = runpy.run_path(sys.argv[1], run_name='probe')\n"
        "rows, _, _ = module['parse_inventory']('# Vendored package skills\\n- `a/` from A 1\\n')\n"
        "print(rows[0].name)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(DRIFT_PATH)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "a\n"


def test_render_inventory_changes_only_rows_and_preserves_display_spelling() -> None:
    source = (
        "# Vendored package skills\n\n"
        "These directories contain package skills, not hand-authored guidance.\n\n"
        "- `fastapi/` from FastAPI 0.141.1\n"
        "- `sqlmodel/` from SQLModel 0.0.47\n\n"
        "Keep upstream skills directly under `.claude/skills/<name>/`.\n\n"
        "## Upstream licenses\n\nMIT License (MIT)\n"
    )

    rendered = drift.render_inventory(
        source,
        [drift.Skill("sqlmodel", "sqlmodel", "0.0.48"), drift.Skill("fastapi", "fastapi", "0.142.0")],
    )

    assert "- `fastapi/` from FastAPI 0.142.0\n- `sqlmodel/` from SQLModel 0.0.48\n" in rendered
    assert drift.inventory_without_rows(source) == drift.inventory_without_rows(rendered)


def test_refresh_replaces_references_without_touching_local_ownership(
    project: ProjectFactory,
    skill: SkillFactory,
    tmp_path: Path,
) -> None:
    skills = project(tmp_path, ("implement",), ("fastapi",))
    local_entry = skill(skills, "implement", "skill.md")
    local_entry.write_text("local bytes stay intact\n", encoding="utf-8")
    ownership_before = (skills / "hand-authored.txt").read_bytes()
    (skills / "fastapi" / "references").mkdir()
    (skills / "fastapi" / "references" / "old.md").write_text("old reference\n", encoding="utf-8")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    candidate = skill(incoming, "fastapi")
    candidate.write_text("---\nname: fastapi\ndescription: New skill.\n---\n", encoding="utf-8")
    (incoming / "fastapi" / "references").mkdir()
    (incoming / "fastapi" / "references" / "new.md").write_text("new reference\n", encoding="utf-8")

    drift.replace_package_skills(tmp_path, incoming, [drift.Skill("fastapi", "fastapi", "1.0.0")])

    assert not (skills / "fastapi" / "references" / "old.md").exists()
    assert (skills / "fastapi" / "references" / "new.md").is_file()
    assert local_entry.read_text(encoding="utf-8") == "local bytes stay intact\n"
    assert (skills / "hand-authored.txt").read_bytes() == ownership_before


def test_refresh_rejects_missing_previously_owned_skill(
    project: ProjectFactory,
    tmp_path: Path,
) -> None:
    project(tmp_path, (), ("fastapi",))
    incoming = tmp_path / "incoming"
    incoming.mkdir()

    with pytest.raises(drift.DriftError, match="missing previously vendored skills"):
        drift.replace_package_skills(tmp_path, incoming, [])


def test_incoming_tree_rejects_symlinks(tmp_path: Path) -> None:
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "fastapi").mkdir()
    target = incoming / "fastapi" / "SKILL.md"
    target.write_text("skill\n", encoding="utf-8")
    (incoming / "fastapi" / "reference.md").symlink_to(target)

    with pytest.raises(drift.DriftError, match="symlink"):
        drift.safe_skill_tree(incoming, {"fastapi"})


def test_lock_changes_cover_multiple_versions_additions_removals_and_metadata() -> None:
    old = (
        'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.1.0"\nsource = "registry"\n'
        '\n[[package]]\nname = "gone-package"\nversion = "2.0.0"\n'
        '\n[[package]]\nname = "metadata-package"\nversion = "3.0.0"\nsource = "registry"\n'
    )
    new = (
        'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.1.0"\nsource = "registry"\n'
        '\n[[package]]\nname = "fastapi"\nversion = "0.2.0"\nsource = "git"\n'
        '\n[[package]]\nname = "new-package"\nversion = "4.0.0"\n'
        '\n[[package]]\nname = "metadata-package"\nversion = "3.0.0"\nsource = "git"\n'
    )

    changes, global_metadata_changed = drift.package_changes(old, new)

    assert not global_metadata_changed
    assert [(item.name, item.old_versions, item.new_versions, item.metadata_changed) for item in changes] == [
        ("fastapi", ("0.1.0",), ("0.1.0", "0.2.0"), False),
        ("gone-package", ("2.0.0",), (), False),
        ("metadata-package", ("3.0.0",), ("3.0.0",), True),
        ("new-package", (), ("4.0.0",), False),
    ]


def test_title_is_sorted_bounded_and_counts_omitted_names() -> None:
    exact = drift.build_title(["x" * 42])
    overflow = drift.build_title(["b" * 20, "a" * 30])

    assert len(exact) == drift.TITLE_LIMIT
    assert overflow == drift.TITLE_PREFIX + f"{'a' * 30} +1 packages"
    assert len(overflow) == drift.TITLE_LIMIT


def commit_all(repo: Path) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "extend base")


def staged_patch(repo: Path, patch_path: Path) -> Path:
    """Capture the staged change with rename detection on, then restore the clean base."""
    git(repo, "add", "-A")
    subprocess.run(
        [git_path(), "diff", "--cached", "--binary", "--full-index", "-M", f"--output={patch_path}", "HEAD"],
        cwd=repo,
        check=True,
    )
    git(repo, "reset", "-q", "--hard", "HEAD")
    return patch_path


def takeover_hand_authored_skill(repo: Path) -> None:
    readme = repo / ".claude" / "skills" / "README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(
        text.replace("FastAPI 0.1.0\n", "FastAPI 0.1.0\n- `implement/` from FastAPI 0.1.0\n"), encoding="utf-8"
    )
    (repo / ".claude" / "skills" / "implement" / "skill.md").write_text(
        "---\nname: implement\ndescription: Upstream guide.\n---\nupstream bytes\n", encoding="utf-8"
    )


def rename_into_skill_scope(repo: Path) -> None:
    references = repo / ".claude" / "skills" / "fastapi" / "references"
    references.mkdir()
    git(repo, "mv", "notes.md", str(references / "notes.md"))


def remove_vendored_package(repo: Path) -> None:
    shutil.rmtree(repo / ".claude" / "skills" / "sqlmodel")
    readme = repo / ".claude" / "skills" / "README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(text.replace("- `sqlmodel/` from SQLModel 0.1.0\n", ""), encoding="utf-8")


def break_skill_frontmatter(repo: Path) -> None:
    (repo / ".claude" / "skills" / "fastapi" / "SKILL.md").write_text(
        "---\nname: other\ndescription: Wrong name.\n---\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (takeover_hand_authored_skill, "hand-authored"),
        (rename_into_skill_scope, r"unexpected path: notes\.md"),
        (remove_vendored_package, "removes vendored packages: sqlmodel"),
        (break_skill_frontmatter, "collision guard failed"),
    ],
)
def test_prepare_publication_rejects_patches_that_escape_ownership(
    tamper: Callable[[Path], None],
    message: str,
    publishing_repo: Callable[[Path], tuple[Path, str]],
    skill: SkillFactory,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    publishing_repo(repo)
    (repo / "notes.md").write_text("notes outside the skill scope\n" * 5, encoding="utf-8")
    skill(repo / ".claude" / "skills", "sqlmodel")
    readme = repo / ".claude" / "skills" / "README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(
        text.replace("FastAPI 0.1.0\n", "FastAPI 0.1.0\n- `sqlmodel/` from SQLModel 0.1.0\n"), encoding="utf-8"
    )
    commit_all(repo)
    tamper(repo)
    patch_path = staged_patch(repo, tmp_path / "tampered.patch")

    with pytest.raises(drift.DriftError, match=message):
        drift.prepare_publication(repo, patch_path)


def test_summary_names_content_only_skill_changes(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    skill_path = repo / ".claude" / "skills" / "fastapi" / "SKILL.md"
    skill_path.write_text("---\nname: fastapi\ndescription: Updated skill.\n---\nnew body\n", encoding="utf-8")
    git(repo, "add", ".claude/skills/fastapi/SKILL.md")

    title, body = drift.summary_content(repo, source_sha)

    assert title == drift.TITLE_PREFIX + "FastAPI"
    assert "`fastapi/` from FastAPI 0.1.0 (version unchanged; skill content or references changed)" in body
    assert "→" not in body


def test_summary_dedupes_package_spellings_and_reports_the_version_bump(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new body")

    title, body = drift.summary_content(repo, source_sha)

    assert title == drift.TITLE_PREFIX + "FastAPI"
    assert "`fastapi/` from FastAPI 0.1.0 → 0.2.0" in body
    assert "version unchanged" not in body


def test_summary_reports_a_readme_only_version_bump(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    readme = repo / ".claude" / "skills" / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8").replace("FastAPI 0.1.0", "FastAPI 0.2.0"), encoding="utf-8")
    git(repo, "add", ".claude/skills/README.md")

    title, body = drift.summary_content(repo, source_sha)

    assert title == drift.TITLE_PREFIX + "FastAPI"
    assert "`fastapi/` from FastAPI 0.1.0 → 0.2.0" in body


def test_summary_marks_a_newly_vendored_skill(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    skill: SkillFactory,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    skill(repo / ".claude" / "skills", "sqlmodel")
    readme = repo / ".claude" / "skills" / "README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(
        text.replace("FastAPI 0.1.0\n", "FastAPI 0.1.0\n- `sqlmodel/` from SQLModel 0.3.0\n"), encoding="utf-8"
    )
    git(repo, "add", "-A")

    title, body = drift.summary_content(repo, source_sha)

    assert title == drift.TITLE_PREFIX + "SQLModel"
    assert "`sqlmodel/` from SQLModel 0.3.0 (new)" in body
    assert "version unchanged" not in body


def test_workflow_is_scheduled_manual_main_only_and_separates_secret_job() -> None:
    workflow = (ROOT / ".github" / "workflows" / "skill-drift.yml").read_text(encoding="utf-8")
    discovery = workflow.split("  publish:\n", maxsplit=1)[0]
    publication = workflow.split("  publish:\n", maxsplit=1)[1]

    assert "cron: '17 6 * * 1'" in workflow
    assert "workflow_dispatch:" in workflow
    assert "if: github.ref == 'refs/heads/main'" in discovery
    assert "cancel-in-progress: false" in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "persist-credentials: false" in discovery
    assert "SKILL_DRIFT_TOKEN" not in discovery
    assert "needs.discover.outputs.drift == 'true'" in publication
    assert "SKILL_DRIFT_TOKEN" in publication
    assert "actions/download-artifact@v8" in publication
    parsed = yaml.safe_load(workflow)
    assert parsed["permissions"] == {"contents": "read"}
    assert {name: job["permissions"] for name, job in parsed["jobs"].items()} == {
        "discover": {"contents": "read"},
        "publish": {"contents": "read"},
    }


def test_recording_gh_uses_observed_empty_array_and_nested_pr_projection(
    recording_gh: RecordingGH,
) -> None:
    recording_gh.respond("pr list", "[]")
    assert drift.lookup_open_pr(REPOSITORY, cwd=ROOT, env={"GH_TOKEN": "secret"}) is None

    record = pr_record(PR_NUMBER, "a" * 40)
    recording_gh.respond("pr list", json.dumps([record]))
    selected = drift.lookup_open_pr(REPOSITORY, cwd=ROOT, env={"GH_TOKEN": "secret"})

    assert selected is not None
    assert selected.number == PR_NUMBER
    assert selected.url == f"https://github.com/{REPOSITORY}/pull/{PR_NUMBER}"
    assert [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log] == ["pr list", "pr list"]
    assert "secret" not in json.dumps(recording_gh.log)
    assert recording_gh.pending == 0


def cast_args(value: object) -> list[str]:
    assert isinstance(value, list)
    assert all(isinstance(item, str) for item in value)
    return value


def test_recording_gh_discards_forks_and_fails_multiple_same_repository_matches(
    recording_gh: RecordingGH,
) -> None:
    fork = pr_record(5, "b" * 40, cross_repository=True)
    selected = pr_record(SELECTED_NUMBER, "c" * 40)
    recording_gh.respond("pr list", json.dumps([fork, selected]))

    result = drift.lookup_open_pr(REPOSITORY, cwd=ROOT, env={"GH_TOKEN": "secret"})

    assert result is not None
    assert result.number == SELECTED_NUMBER
    recording_gh.respond("pr list", json.dumps([selected, pr_record(7, "d" * 40)]))
    with pytest.raises(drift.DriftError, match="multiple same-repository"):
        drift.lookup_open_pr(REPOSITORY, cwd=ROOT, env={"GH_TOKEN": "secret"})


def test_recording_gh_lookup_failure_is_not_treated_as_absence(recording_gh: RecordingGH) -> None:
    recording_gh.respond("pr list", "", returncode=1)

    with pytest.raises(drift.DriftError, match=r"command failed \(1\)"):
        drift.lookup_open_pr(REPOSITORY, cwd=ROOT, env={"GH_TOKEN": "secret"})


def test_publish_creates_one_verified_pr_and_pushes_leased_branch(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new reference content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    queue_create(recording_gh, viewed=json.dumps(pr_record(41, "__HEAD_SHA__")))

    url = drift.publish(repo)

    pushed = git(repo, "ls-remote", "origin", f"refs/heads/{drift.BOT_BRANCH}").split()[0]
    assert url == f"https://github.com/{REPOSITORY}/pull/41"
    assert pushed == git(repo, "rev-parse", "HEAD")
    assert pushed != source_sha
    log = recording_gh.log
    commands = [" ".join(cast_args(entry["args"])[:2]) for entry in log]
    assert commands == ["auth setup-git", "pr list", "pr list", "pr create", "pr view"]
    create_args = cast_args(log[3]["args"])
    assert create_args[2:4] == ["--repo", REPOSITORY]
    assert create_args[create_args.index("--base") + 1] == "main"
    assert create_args[create_args.index("--head") + 1] == drift.BOT_BRANCH
    assert create_args[create_args.index("--label") + 1] == "enhancement"
    assert create_args[create_args.index("--title") + 1] == drift.TITLE_PREFIX + "FastAPI"
    assert "`fastapi`: 0.1.0 → 0.2.0" in str(log[3]["body"])
    assert "new reference content" not in str(log[3]["body"])
    assert "Verified PR: " + url in (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "recorded-secret-must-not-be-logged" not in json.dumps(log)


def test_stale_bot_branch_without_open_pr_is_reused_for_creation(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous content")
    update_skill(repo, "0.3.0", "current content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    queue_create(recording_gh, viewed=json.dumps(pr_record(41, "__HEAD_SHA__")))

    url = drift.publish(repo)

    new_tip = git(repo, "ls-remote", "origin", f"refs/heads/{drift.BOT_BRANCH}").split()[0]
    assert url.endswith("/pull/41")
    assert new_tip != old_tip
    assert new_tip == git(repo, "rev-parse", "HEAD")


def test_stale_main_stops_before_bot_push_or_pr_mutation(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new content")
    racing_main = tmp_path / "main-race"
    subprocess.run([git_path(), "clone", "-q", str(remote), str(racing_main)], check=True)
    git(racing_main, "config", "user.name", "Test")
    git(racing_main, "config", "user.email", "test@example.invalid")
    (racing_main / "main-race.txt").write_text("main advanced\n", encoding="utf-8")
    git(racing_main, "add", "main-race.txt")
    git(racing_main, "commit", "-q", "-m", "advance main")
    git(racing_main, "push", "-q", "origin", "HEAD:refs/heads/main")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", "[]")

    with pytest.raises(drift.DriftError, match="source main changed"):
        drift.publish(repo)

    assert git(remote, "for-each-ref", "--format=%(refname)", f"refs/heads/{drift.BOT_BRANCH}") == ""
    assert [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log] == [
        "auth setup-git",
        "pr list",
    ]
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == ""


def test_lost_remote_lease_stops_before_pr_lookup_or_mutation(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous content")
    # The parent of the drift commit: a plain push would fast-forward it, so only the lease refuses.
    move_ref_around_push(monkeypatch, remote, f"refs/heads/{drift.BOT_BRANCH}", source_sha, after=False)
    update_skill(repo, "0.3.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", json.dumps([pr_record(18, old_tip)]))

    with pytest.raises(drift.DriftError, match=r"command failed \(1\): git push"):
        drift.publish(repo)

    assert git(remote, "rev-parse", f"refs/heads/{drift.BOT_BRANCH}") == source_sha
    assert [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log] == [
        "auth setup-git",
        "pr list",
    ]
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == ""


def test_existing_pr_head_differing_from_bot_tip_stops_before_push(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous content")
    update_skill(repo, "0.3.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", json.dumps([pr_record(18, "f" * 40)]))

    with pytest.raises(drift.DriftError, match="does not match bot branch"):
        drift.publish(repo)

    assert git(remote, "rev-parse", f"refs/heads/{drift.BOT_BRANCH}") == old_tip
    assert git(repo, "rev-parse", "HEAD") == source_sha
    assert [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log] == [
        "auth setup-git",
        "pr list",
    ]


@pytest.mark.parametrize(
    "race",
    [
        (existing_pr, branch, message)
        for existing_pr in (False, True)
        for branch, message in (
            (BOT_BRANCH_NAME, "bot branch changed before PR mutation"),
            ("main", "source main changed"),
        )
    ],
)
def test_ref_moving_after_push_stops_before_pr_mutation(
    race: tuple[bool, str, str],
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    existing_pr, branch, message = race
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous content")
    race_sha = seed_unrelated_commit(remote, tmp_path)
    move_ref_around_push(monkeypatch, remote, f"refs/heads/{branch}", race_sha, after=True)
    update_skill(repo, "0.3.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", json.dumps([pr_record(18, old_tip)] if existing_pr else []))

    with pytest.raises(drift.DriftError, match=message):
        drift.publish(repo)

    assert git(remote, "rev-parse", f"refs/heads/{branch}") == race_sha
    assert [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log] == [
        "auth setup-git",
        "pr list",
    ]
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == ""


def test_fork_pr_is_ignored_when_selecting_same_repository_pr(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    fork_list = json.dumps([pr_record(5, "b" * 40, cross_repository=True)])
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", fork_list)
    recording_gh.respond("pr list", fork_list)
    recording_gh.respond("pr create", f"https://github.com/{REPOSITORY}/pull/41\n")
    recording_gh.respond("pr view", json.dumps(pr_record(41, "__HEAD_SHA__")))

    assert drift.publish(repo) == f"https://github.com/{REPOSITORY}/pull/41"
    assert [" ".join(cast_args(row["args"])[:2]) for row in recording_gh.log] == [
        "auth setup-git",
        "pr list",
        "pr list",
        "pr create",
        "pr view",
    ]


def test_publish_updates_same_pr_and_uses_new_head_sha(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous skill content")
    update_skill(repo, "0.3.0", "current skill content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", json.dumps([pr_record(18, old_tip)]))
    recording_gh.respond("pr list", json.dumps([pr_record(18, "__HEAD_SHA__")]))
    recording_gh.respond("pr edit")
    recording_gh.respond("pr view", json.dumps(pr_record(18, "__HEAD_SHA__")))

    url = drift.publish(repo)

    new_tip = git(repo, "ls-remote", "origin", f"refs/heads/{drift.BOT_BRANCH}").split()[0]
    assert url == f"https://github.com/{REPOSITORY}/pull/18"
    assert new_tip == git(repo, "rev-parse", "HEAD")
    assert new_tip != old_tip
    commands = [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log]
    assert commands == ["auth setup-git", "pr list", "pr list", "pr edit", "pr view"]
    edit_args = cast_args(recording_gh.log[3]["args"])
    assert edit_args[2] == "18"
    assert edit_args[3:5] == ["--repo", REPOSITORY]
    assert edit_args[edit_args.index("--add-label") + 1] == "enhancement"
    assert edit_args[edit_args.index("--title") + 1] == drift.TITLE_PREFIX + "FastAPI"
    assert "`fastapi`: 0.1.0 → 0.3.0" in str(recording_gh.log[3]["body"])


def test_identical_tree_same_base_skips_push_but_edits_existing_pr(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    tip = seed_bot_branch(remote, tmp_path, "0.2.0", "same content")
    update_skill(repo, "0.2.0", "same content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    record = json.dumps([pr_record(21, tip)])
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", record)
    recording_gh.respond("pr list", record)
    recording_gh.respond("pr edit")
    recording_gh.respond("pr view", json.dumps(pr_record(21, tip)))

    drift.publish(repo)

    assert git(repo, "rev-parse", "HEAD") == source_sha
    assert git(repo, "ls-remote", "origin", f"refs/heads/{drift.BOT_BRANCH}").split()[0] == tip
    commands = [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log]
    assert commands == ["auth setup-git", "pr list", "pr list", "pr edit", "pr view"]


@pytest.mark.parametrize(
    "transition",
    [
        "disappeared",
        "retargeted",
        "replacement",
        "changed-repository",
        "changed-head",
        "multiple",
        "lookup-error",
        "appeared",
    ],
)
def test_publish_stops_on_prewrite_pr_selection_change(
    transition: str,
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    remote, source_sha = publishing_repo(repo)
    old_tip = seed_bot_branch(remote, tmp_path, "0.2.0", "previous content")
    update_skill(repo, "0.3.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    initial = None if transition == "appeared" else pr_record(18, old_tip)
    if transition == "disappeared":
        final_text, final_status = "[]", 0
    elif transition == "retargeted":
        final_text, final_status = json.dumps([pr_record(18, "__HEAD_SHA__", base="release")]), 0
    elif transition == "replacement":
        final_text, final_status = json.dumps([pr_record(19, "__HEAD_SHA__")]), 0
    elif transition == "changed-repository":
        final_text, final_status = json.dumps([pr_record(18, "__HEAD_SHA__", repository="other/repo")]), 0
    elif transition == "changed-head":
        final_text, final_status = json.dumps([pr_record(18, "f" * 40)]), 0
    elif transition == "multiple":
        final_text, final_status = json.dumps([pr_record(18, "__HEAD_SHA__"), pr_record(19, "__HEAD_SHA__")]), 0
    elif transition == "lookup-error":
        final_text, final_status = "lookup failed", 1
    else:
        final_text, final_status = json.dumps([pr_record(19, "__HEAD_SHA__")]), 0
    recording_gh.respond("auth setup-git")
    recording_gh.respond("pr list", "[]" if initial is None else json.dumps([initial]))
    recording_gh.respond("pr list", final_text, returncode=final_status)

    with pytest.raises(drift.DriftError):
        drift.publish(repo)

    commands = [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log]
    assert commands == ["auth setup-git", "pr list", "pr list"]
    assert git(repo, "rev-parse", "HEAD") != source_sha
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("state", ["CLOSED", "RETARGETED", "OPEN"])
def test_publish_does_not_report_success_when_postwrite_view_mismatches(
    state: str,
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new content")
    set_publish_env(monkeypatch, source_sha, tmp_path / "summary.md")
    wrong_sha = "e" * 40 if state == "OPEN" else "__HEAD_SHA__"
    base = "release" if state == "RETARGETED" else "main"
    queue_create(
        recording_gh,
        viewed=json.dumps(pr_record(41, wrong_sha, state="OPEN" if state == "RETARGETED" else state, base=base)),
    )

    with pytest.raises(drift.DriftError):
        drift.publish(repo)

    commands = [" ".join(cast_args(entry["args"])[:2]) for entry in recording_gh.log]
    assert commands == ["auth setup-git", "pr list", "pr list", "pr create", "pr view"]
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == ""


def test_missing_publication_secret_fails_before_gh_or_git_push(
    publishing_repo: Callable[[Path], tuple[Path, str]],
    recording_gh: RecordingGH,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _, source_sha = publishing_repo(repo)
    update_skill(repo, "0.2.0", "new content")
    monkeypatch.delenv("SKILL_DRIFT_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setenv("GITHUB_SHA", source_sha)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))

    with pytest.raises(drift.DriftError, match="SKILL_DRIFT_TOKEN is required"):
        drift.publish(repo)

    assert recording_gh.log == []
    assert git(repo, "rev-parse", "HEAD") == source_sha


@pytest.mark.parametrize(
    ("arguments", "guidance"),
    [
        (["discover", "--patch-output", "drift.patch"], "Nothing was published."),
        (["prepare-publication", "--patch", "drift.patch"], "Nothing was published."),
        (["publish"], "Inspect the open PR and the bot/skill-drift branch"),
    ],
)
def test_failures_print_recovery_guidance(
    arguments: list[str],
    guidance: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SKILL_DRIFT_TOKEN", raising=False)

    assert drift.main(arguments) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "skill drift failed:" in captured.err
    assert guidance in captured.err
    assert "dispatch Upstream Skill Drift again from current main" in captured.err
