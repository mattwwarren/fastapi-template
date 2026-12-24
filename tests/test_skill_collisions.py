"""Tests for skill ownership and incoming-copy collision checks."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check_skill_collisions.py"
SKIP = "Skip each conflicting upstream skill before copying"
EXPECTED_COLLISIONS = 2


def skill(root: Path, name: str, filename: str = "SKILL.md", declared: str | None = "default") -> Path:
    entry = root / name / filename
    entry.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = f"name: {name if declared == 'default' else declared}\n" if declared else ""
    entry.write_text(f'---\n{frontmatter}description: "Test skill."\n---\n', encoding="utf-8")
    return entry


def project(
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
            f"# Vendored package skills\n\n{rows}\nKeep upstream skills directly under `.claude/skills/<name>/`.\n",
            encoding="utf-8",
        )
    for name in (*local, *packages):
        skill(skills, name)
    return skills


def run(root: Path, incoming: Path | None = None) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(CHECKER)]
    if incoming is not None:
        command.extend(("--incoming", str(incoming)))
    return subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)


def load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_skill_collisions", CHECKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ignoring_case(lookup: Callable[[Path], bool]) -> Callable[[Path], bool]:
    def wrapper(path: Path) -> bool:
        if path.parent.is_dir():
            for sibling in path.parent.iterdir():
                if sibling.name.casefold() == path.name.casefold():
                    return lookup(sibling)
        return lookup(path)

    return wrapper


def test_case_insensitive_lookup_accepts_lone_skill_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project(tmp_path, ("local-skill",))
    checker = load_checker()
    for method in ("exists", "is_file", "is_symlink"):
        monkeypatch.setattr(Path, method, ignoring_case(getattr(Path, method)))

    assert checker.check(tmp_path, None) == 0


def test_disjoint_ownership_allows_package_refresh_and_new_candidate(tmp_path: Path) -> None:
    project(tmp_path, ("local-skill",), ("fastapi",))
    incoming = tmp_path / "candidate" / ".claude" / "skills"
    skill(incoming, "fastapi")
    skill(incoming, "new-package-skill")

    result = run(tmp_path, incoming)

    assert result.returncode == 0, result.stderr


def test_package_collision_with_lowercase_implement_is_read_only(tmp_path: Path) -> None:
    skills = project(tmp_path, ("implement",))
    (skills / "implement" / "SKILL.md").unlink()
    entry = skill(skills, "implement", "skill.md")
    readme = skills / "README.md"
    readme.write_text("# Vendored package skills\n\n- `implement/` from Future Package 1.0\n", encoding="utf-8")
    before = (skills / "hand-authored.txt").read_bytes(), readme.read_bytes(), entry.read_bytes()

    result = run(tmp_path)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert all(value in output for value in ("implement", "hand-authored.txt", "README.md", "skill.md", SKIP))
    assert before == (
        (skills / "hand-authored.txt").read_bytes(),
        readme.read_bytes(),
        entry.read_bytes(),
    )


def test_incoming_collision_fails_before_copy_without_package_row(tmp_path: Path) -> None:
    skills = project(tmp_path, ("implement",))
    candidate = tmp_path / "incoming" / ".claude" / "skills"
    entry = skill(candidate, "implement")

    result = run(tmp_path, candidate)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert all(value in output for value in ("implement", entry.relative_to(tmp_path).as_posix(), SKIP))
    assert (skills / "implement" / "SKILL.md").is_file()


def test_local_only_checkout_ignores_nested_skill_references(tmp_path: Path) -> None:
    skills = project(tmp_path, ("local-skill",), readme=False)
    nested = skills / "local-skill" / "references" / "examples" / "SKILL.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("not skill frontmatter\n", encoding="utf-8")

    assert run(tmp_path).returncode == 0


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("unclaimed", "unclaimed skill path"),
        ("stale", "has no direct skill entry"),
        ("mismatch", "does not match directory"),
        ("missing-name", "nonempty string name"),
        ("bad-row", "malformed package row"),
        ("missing-readme", "README.md is missing"),
    ],
)
def test_rejects_invalid_ownership_and_skill_inputs(tmp_path: Path, case: str, expected: str) -> None:
    local = () if case == "missing-readme" else ("local-skill",)
    skills = project(tmp_path, local, readme=case != "missing-readme")
    if case == "unclaimed":
        skill(skills, "unclaimed-skill")
    elif case == "stale":
        (skills / "hand-authored.txt").write_text("missing-skill\n", encoding="utf-8")
    elif case in {"mismatch", "missing-name"}:
        skill(skills, "local-skill", declared="different-name" if case == "mismatch" else None)
    elif case == "bad-row":
        (skills / "README.md").write_text(
            "# Vendored package skills\n\n- `package-skill/` without source\n", encoding="utf-8"
        )
    elif case == "missing-readme":
        skill(skills, "upstream-skill")

    result = run(tmp_path)

    assert result.returncode != 0
    assert expected in result.stderr
    if case == "unclaimed":
        assert "add 'unclaimed-skill' to .claude/skills/hand-authored.txt" in result.stderr
    elif case == "stale":
        claim = next(line for line in result.stderr.splitlines() if expected in line)
        assert ".claude/skills/hand-authored.txt" in claim


def test_reports_all_collisions_in_sorted_order(tmp_path: Path) -> None:
    project(tmp_path, ("zeta-skill", "alpha-skill"), ("zeta-skill", "alpha-skill"))

    result = run(tmp_path)
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert output.index("skill collision 'alpha-skill'") < output.index("skill collision 'zeta-skill'")
    assert output.count("skill collision '") == EXPECTED_COLLISIONS
    assert SKIP in output
