"""Check skill ownership before copying package skills into a project."""

from __future__ import annotations

import argparse
import importlib
import re
import sys
from collections.abc import Sequence
from pathlib import Path

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PACKAGE_ROW = re.compile(r"- `(?P<name>[a-z0-9]+(?:-[a-z0-9]+)*)/` from (?P<source>.+)")
HEADING = "# Vendored package skills"
SKIP = "Skip each conflicting upstream skill before copying; leave the hand-authored skill untouched."


class CheckError(ValueError):
    """An ownership or skill input is malformed."""


def display(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        message = f"cannot read {path}: {error}"
        raise CheckError(message) from error


def package_rows(lines: Sequence[str], shown: str) -> list[tuple[int, re.Match[str]]]:
    """Return each inventory row's line index and match; `shown` names the source in errors."""
    try:
        start = lines.index(HEADING) + 1
    except ValueError as error:
        message = f"{shown} is missing '{HEADING}'"
        raise CheckError(message) from error

    rows: list[tuple[int, re.Match[str]]] = []
    names: set[str] = set()
    for index, line in enumerate(lines[start:], start=start):
        row = line.strip()
        bullet = row.startswith(("-", "*"))
        if not rows and not bullet:
            continue
        if rows and not row:
            continue
        if rows and not bullet:
            break
        match = PACKAGE_ROW.fullmatch(row)
        source = f"{shown}:{index + 1}"
        if match is None:
            message = f"malformed package row in {source}; expected '- `name/` from package version'"
            raise CheckError(message)
        name = match.group("name")
        if name in names:
            message = f"duplicate upstream claim {name!r} in {source}"
            raise CheckError(message)
        names.add(name)
        rows.append((index, match))
    return rows


def package_claims(path: Path, root: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    shown = display(path, root)
    return {match.group("name"): shown for _, match in package_rows(read(path).splitlines(), shown)}


def entry_for(directory: Path, root: Path, incoming: bool) -> Path | None:
    upper, lower = directory / "SKILL.md", directory / "skill.md"
    # Compare listed names: a case-insensitive filesystem answers both paths for one file.
    try:
        names = {path.name for path in directory.iterdir()}
    except OSError as error:
        message = f"cannot list skill directory {directory}: {error}"
        raise CheckError(message) from error
    has_upper, has_lower = upper.name in names, lower.name in names
    if (has_upper and not upper.is_file()) or (has_lower and not lower.is_file()):
        message = f"skill entry is not a regular file in {display(directory, root)}"
        raise CheckError(message)
    if has_upper and has_lower:
        message = f"ambiguous skill entries in {display(directory, root)}"
        raise CheckError(message)
    if has_upper:
        return upper
    if has_lower and not incoming and directory.name == "implement":
        return lower
    if has_lower:
        message = f"skill entry must be named SKILL.md: {display(lower, root)}"
        raise CheckError(message)
    return None


def entries(root: Path, display_root: Path, *, incoming: bool = False) -> dict[str, Path]:
    if not root.is_dir():
        message = f"skill directory does not exist or is not a directory: {root}"
        raise CheckError(message)
    result: dict[str, Path] = {}
    try:
        directories = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as error:
        message = f"cannot list skill directory {root}: {error}"
        raise CheckError(message) from error
    for directory in directories:
        if not directory.is_dir():
            continue
        entry = entry_for(directory, display_root, incoming)
        if entry is None:
            continue
        if NAME.fullmatch(directory.name) is None:
            message = f"invalid skill directory name in {display(entry, display_root)}"
            raise CheckError(message)
        result[directory.name] = entry
    return result


def validate_entry(path: Path, name: str, root: Path) -> None:
    shown = display(path, root)
    lines = read(path).splitlines()
    if not lines or lines[0] != "---":
        message = f"{shown} must start with delimited YAML frontmatter"
        raise CheckError(message)
    try:
        end = lines.index("---", 1)
    except ValueError as error:
        message = f"{shown} has no closing YAML frontmatter delimiter"
        raise CheckError(message) from error
    # Loaded at run time: the hook supplies PyYAML, generated projects have no stubs for mypy,
    # and skill_drift.py imports this module's inventory grammar without PyYAML installed.
    yaml = importlib.import_module("yaml")
    try:
        frontmatter: object = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as error:
        message = f"invalid YAML frontmatter in {shown}: {error}"
        raise CheckError(message) from error
    if not isinstance(frontmatter, dict):
        message = f"{shown} frontmatter must be a YAML mapping"
        raise CheckError(message)
    declared = frontmatter.get("name")
    if not isinstance(declared, str) or not declared.strip():
        message = f"{shown} frontmatter must contain a nonempty string name"
        raise CheckError(message)
    if declared != name:
        message = f"{shown} name {declared!r} does not match directory {name!r}"
        raise CheckError(message)


def local_claims(path: Path, root: Path) -> set[str]:
    local: set[str] = set()
    for number, row in enumerate(read(path).splitlines(), start=1):
        name = row.strip()
        if not name:
            continue
        if NAME.fullmatch(name) is None:
            message = f"invalid hand-authored name {name!r} in {display(path, root)}:{number}"
            raise CheckError(message)
        if name in local:
            message = f"duplicate hand-authored claim {name!r} in {display(path, root)}:{number}"
            raise CheckError(message)
        local.add(name)
    return local


def report_conflicts(
    local_file: Path,
    local: set[str],
    upstream: dict[str, list[str]],
    installed: dict[str, Path],
    project: Path,
) -> bool:
    conflicts = sorted(local & set(upstream))
    for name in conflicts:
        paths = upstream[name]
        installed_path = display(installed[name], project) if name in installed else "no installed entry"
        print(
            f"skill collision {name!r}: {_display_owner(local_file, project)}; upstream: "
            f"{', '.join(paths)}; installed: {installed_path}",
            file=sys.stderr,
        )
    if conflicts:
        print(SKIP, file=sys.stderr)
    return bool(conflicts)


def ownership_problems(
    package_file: Path,
    local: set[str],
    packages: dict[str, str],
    installed: dict[str, Path],
    project: Path,
) -> list[str]:
    claimed = local | set(packages)
    problems: list[str] = []
    installed_names = set(installed)
    if not package_file.exists() and installed_names - local:
        problems.append(f"{display(package_file, project)} is missing for non-local installed skills")
    for name in sorted(claimed - installed_names):
        source = ".claude/skills/hand-authored.txt" if name in local else packages[name]
        problems.append(
            f"claim {name!r} in {source} has no direct skill entry; remove that row or restore the skill's SKILL.md"
        )
    for name in sorted(installed_names - claimed):
        problems.append(
            f"unclaimed skill path {display(installed[name], project)}; add {name!r} to "
            ".claude/skills/hand-authored.txt if hand-authored, or to the package list in "
            ".claude/skills/README.md if vendored"
        )
    return problems


def check(project: Path, incoming: Path | None) -> int:
    skill_root = project / ".claude" / "skills"
    local_file, package_file = skill_root / "hand-authored.txt", skill_root / "README.md"
    local = local_claims(local_file, project)
    packages = package_claims(package_file, project)
    installed = entries(skill_root, project)
    candidates = entries(incoming, project, incoming=True) if incoming is not None else {}
    upstream = {name: [source] for name, source in packages.items()}
    for name, path in candidates.items():
        upstream.setdefault(name, []).append(display(path, project))
    if report_conflicts(local_file, local, upstream, installed, project):
        return 1

    for installed_set in (installed, candidates):
        for name, path in installed_set.items():
            validate_entry(path, name, project)
    problems = ownership_problems(package_file, local, packages, installed, project)
    if problems:
        print("\n".join(f"error: {problem}" for problem in problems), file=sys.stderr)
        return 1
    print("Skill ownership check passed.")
    return 0


def _display_owner(path: Path, root: Path) -> str:
    return f"hand-authored claim in {display(path, root)}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incoming", type=Path, help="isolated incoming .claude/skills directory")
    args = parser.parse_args(argv)
    project = Path.cwd().resolve()
    incoming = args.incoming.resolve() if args.incoming is not None else None
    try:
        return check(project, incoming)
    except CheckError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
