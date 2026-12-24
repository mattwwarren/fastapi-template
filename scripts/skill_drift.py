"""Refresh vendored skills and publish an inspected drift patch as one PR."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import NoReturn, cast
from urllib.parse import urlsplit


def load_checker() -> ModuleType:
    """Load the sibling collision checker, which owns the skill inventory grammar."""
    path = Path(__file__).with_name("check_skill_collisions.py")
    spec = importlib.util.spec_from_file_location("check_skill_collisions", path)
    if spec is None or spec.loader is None:
        message = f"cannot load skill collision checker {path}"
        raise ImportError(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECKER = load_checker()
TITLE_PREFIX = "chore: upstream skill drift — "
TITLE_LIMIT = 72
BOT_BRANCH = "bot/skill-drift"
BASE_BRANCH = "main"
SKILLS_PATH = ".claude/skills"
README_PATH = f"{SKILLS_PATH}/README.md"
OWNERSHIP_PATH = f"{SKILLS_PATH}/hand-authored.txt"
LOCK_PATH = "uv.lock"
PR_LABEL = "enhancement"
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
PR_FIELDS = "number,state,isCrossRepository,headRepository,headRefName,baseRefName,headRefOid,url"
GIT_NO_MATCH = 2
INVENTORY_SOURCE_PARTS = 2
RAW_MODE_PARTS = 5
SKILL_PATH_PARTS = 3
REDISPATCH = "dispatch Upstream Skill Drift again from current main."
NOTHING_PUBLISHED = f"Nothing was published. Fix the cause above, then {REDISPATCH}"
RECOVERY = {
    "discover": NOTHING_PUBLISHED,
    "prepare-publication": NOTHING_PUBLISHED,
    "publish": (
        f"Publication did not finish, and a branch push or PR change may remain. Inspect the open PR "
        f"and the {BOT_BRANCH} branch, then {REDISPATCH}"
    ),
}


class DriftError(RuntimeError):
    """A drift workflow input or boundary failed validation."""


@dataclass(frozen=True)
class Skill:
    name: str
    package: str
    version: str


@dataclass(frozen=True)
class InventoryRow:
    name: str
    package_display: str
    version: str

    @property
    def package(self) -> str:
        return normalize_name(self.package_display)


@dataclass(frozen=True)
class PullRequest:
    number: int
    repository: str
    head: str
    base: str
    head_sha: str
    url: str


@dataclass(frozen=True)
class PackageChange:
    name: str
    old_versions: tuple[str, ...]
    new_versions: tuple[str, ...]
    metadata_changed: bool


@dataclass(frozen=True)
class Publication:
    repository: str
    source_sha: str
    summary_path: Path
    title: str
    body: str
    env: Mapping[str, str]


def fail(message: str, cause: BaseException | None = None) -> NoReturn:
    if cause is None:
        raise DriftError(message)
    raise DriftError(message) from cause


def process_environment(env: Mapping[str, str] | None) -> dict[str, str]:
    environment = os.environ.copy()
    if env is not None:
        environment.update(env)
    return environment


async def run_external(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=process_environment(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    returncode = process.returncode
    if returncode is None:
        fail(f"command did not return an exit status: {command[0]}")
    return subprocess.CompletedProcess(
        list(command),
        returncode,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    if not command:
        fail("cannot run an empty command")
    executable, arguments = command[0], command[1:]
    if executable not in {"git", "gh", "uv", "uvx"}:
        fail(f"unsupported executable in skill drift command: {executable}")
    resolved = shutil.which(executable)
    if resolved is None:
        fail(f"{executable} executable is required")
    return asyncio.run(run_external([resolved, *arguments], cwd=cwd, env=env))


def run_checked(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = run_command(command, cwd=cwd, env=env)
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        fail(f"command failed ({result.returncode}): {' '.join(command)}\n{detail}")
    return result


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as file:
            parsed = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        fail(f"cannot parse TOML {path}: {error}", error)
    return cast(dict[str, object], parsed)


def installer_pin(pyproject: Path) -> str:
    data = read_toml(pyproject)
    groups: object = data.get("dependency-groups")
    if not isinstance(groups, dict):
        fail("pyproject.toml is missing dependency-groups")
    skill_tools: object = groups.get("skill-tools")
    if not isinstance(skill_tools, list) or len(skill_tools) != 1 or not isinstance(skill_tools[0], str):
        fail("dependency group skill-tools must contain exactly one pinned library-skills requirement")
    match = re.fullmatch(r"library-skills==(?P<version>[^\s;]+)", skill_tools[0])
    if match is None:
        fail("dependency group skill-tools must pin library-skills with ==")
    return match.group("version")


def parse_scan_entry(item: object, index: int) -> Skill:
    if not isinstance(item, dict):
        fail(f"library-skills scan entry {index} is not an object")
    name: object = item.get("name")
    package: object = item.get("package")
    version: object = item.get("version")
    path: object = item.get("path")
    values = (name, package, version, path)
    if not all(isinstance(value, str) and value.strip() for value in values):
        fail(f"library-skills scan entry {index} is missing name, package, version, or path")
    if not isinstance(name, str) or not isinstance(package, str) or not isinstance(version, str):
        fail(f"library-skills scan entry {index} is missing a string field")
    if CHECKER.NAME.fullmatch(name) is None:
        fail(f"library-skills scan contains unsafe skill name {name!r}")
    return Skill(name=name, package=package, version=version)


def parse_scan(raw: str) -> list[Skill]:
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError as error:
        fail(f"library-skills scan returned invalid JSON: {error}", error)
    if not isinstance(payload, dict):
        fail("library-skills scan JSON must be an object")
    items: object = payload.get("skills")
    warnings: object = payload.get("warnings")
    if not isinstance(items, list) or not isinstance(warnings, list):
        fail("library-skills scan JSON is missing skills or warnings arrays")
    if warnings:
        fail(f"library-skills scan is incomplete: {json.dumps(warnings, sort_keys=True)}")

    skills = [parse_scan_entry(item, index) for index, item in enumerate(items)]
    names = [skill.name for skill in skills]
    if len(names) != len(set(names)):
        fail("library-skills scan contains duplicate skill names")
    if not skills:
        fail("library-skills scan discovered no skills")
    return skills


def lock_packages(raw: str) -> tuple[dict[str, set[str]], dict[str, tuple[str, ...]], dict[str, object]]:
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as error:
        fail(f"cannot parse uv.lock: {error}", error)
    packages_value: object = data.get("package")
    if not isinstance(packages_value, list):
        fail("uv.lock is missing package records")

    versions: dict[str, set[str]] = {}
    displays: dict[str, tuple[str, ...]] = {}
    records: dict[str, list[str]] = {}
    for index, package in enumerate(packages_value):
        if not isinstance(package, dict):
            fail(f"uv.lock package record {index} is not a table")
        name: object = package.get("name")
        version: object = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            fail(f"uv.lock package record {index} has no name or version")
        normalized = normalize_name(name)
        versions.setdefault(normalized, set()).add(version)
        previous_names = set(displays.get(normalized, ()))
        previous_names.add(name)
        displays[normalized] = tuple(sorted(previous_names))
        records.setdefault(normalized, []).append(json.dumps(package, sort_keys=True, separators=(",", ":")))
    return versions, displays, {key: tuple(value) for key, value in records.items()}


def parse_inventory_row(match: re.Match[str]) -> InventoryRow:
    line = match.string
    source = match.group("source").rsplit(" ", 1)
    if len(source) != INVENTORY_SOURCE_PARTS or not source[1]:
        fail(f"malformed package inventory row: {line}")
    return InventoryRow(match.group("name"), source[0], source[1])


def parse_inventory(text: str) -> tuple[list[InventoryRow], int, int]:
    lines = text.splitlines()
    try:
        matches = CHECKER.package_rows(lines, "skill README")
    except CHECKER.CheckError as error:
        fail(str(error), error)
    if not matches:
        fail("skill README has no package inventory rows")
    rows = [parse_inventory_row(match) for _, match in matches]
    end = matches[-1][0] + 1
    while end < len(lines) and not lines[end].strip():
        end += 1
    return rows, matches[0][0], end


def inventory_map(rows: Sequence[InventoryRow]) -> dict[str, InventoryRow]:
    return {row.name: row for row in rows}


def render_inventory(text: str, skills: Sequence[Skill]) -> str:
    rows, start, end = parse_inventory(text)
    old_rows = inventory_map(rows)
    rendered: list[str] = []
    for skill in sorted(skills, key=lambda item: item.name):
        old = old_rows.get(skill.name)
        package_display = (
            old.package_display if old and old.package == normalize_name(skill.package) else skill.package
        )
        rendered.append(f"- `{skill.name}/` from {package_display} {skill.version}")
    if not rendered:
        fail("cannot render an empty skill package inventory")
    lines = text.splitlines()
    updated = [*lines[:start], *rendered, "", *lines[end:]]
    return "\n".join(updated).rstrip("\n") + "\n"


def read_existing_inventory(root: Path) -> list[InventoryRow]:
    path = root / README_PATH
    try:
        return parse_inventory(path.read_text(encoding="utf-8"))[0]
    except OSError as error:
        fail(f"cannot read skill inventory {path}: {error}", error)


def validate_scan_versions(skills: Sequence[Skill], lock_text: str) -> None:
    locked, _, _ = lock_packages(lock_text)
    for skill in skills:
        versions = locked.get(normalize_name(skill.package), set())
        if skill.version not in versions:
            fail(
                f"scan version mismatch for skill {skill.name!r}: "
                f"{skill.package} {skill.version} not in uv.lock versions {sorted(versions)}"
            )


def safe_skill_tree(incoming: Path, expected_names: set[str]) -> None:
    if incoming.is_symlink() or not incoming.is_dir():
        fail(f"incoming skill directory is missing or unsafe: {incoming}")
    found = {path.name for path in incoming.iterdir() if path.is_dir()}
    files = [path.name for path in incoming.iterdir() if not path.is_dir()]
    if found != expected_names or files:
        fail(
            f"incoming skill entries do not match scan names: expected={sorted(expected_names)} "
            f"directories={sorted(found)} files={sorted(files)}"
        )
    for path in incoming.rglob("*"):
        if path.is_symlink():
            fail(f"incoming skill tree contains symlink: {path}")
        if not path.is_file() and not path.is_dir():
            fail(f"incoming skill tree contains unsupported entry: {path}")


def run_collision_check(root: Path, incoming: Path | None) -> None:
    command = ["uv", "run", "--no-project", "--with", "pyyaml", "python", "scripts/check_skill_collisions.py"]
    if incoming is not None:
        command.extend(("--incoming", str(incoming)))
    result = run_command(command, cwd=root)
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        label = "incoming" if incoming is not None else "installed"
        fail(f"skill collision guard failed for {label} skills ({result.returncode}):\n{detail}")


def replace_package_skills(root: Path, incoming: Path, skills: Sequence[Skill]) -> None:
    skill_root = root / SKILLS_PATH
    inventory_path = root / README_PATH
    old_rows = read_existing_inventory(root)
    old_names = {row.name for row in old_rows}
    new_names = {skill.name for skill in skills}
    missing = sorted(old_names - new_names)
    if missing:
        fail(f"upstream scan is missing previously vendored skills: {', '.join(missing)}")

    for name in sorted(old_names | new_names):
        source = incoming / name
        target = skill_root / name
        if target.exists() or target.is_symlink():
            if target.is_symlink():
                fail(f"existing package skill path is unsafe: {target}")
            if name not in old_names:
                fail(f"refusing to replace non-package skill path {target}")
            if target.is_symlink() or not target.is_dir():
                fail(f"existing package skill path is unsafe: {target}")
            shutil.rmtree(target)
        if not source.is_dir():
            fail(f"validated incoming skill path disappeared: {source}")
        shutil.copytree(source, target, symlinks=False)

    try:
        readme = inventory_path.read_text(encoding="utf-8")
        inventory_path.write_text(render_inventory(readme, skills), encoding="utf-8")
    except OSError as error:
        fail(f"cannot update skill inventory {inventory_path}: {error}", error)


def set_github_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def git_diff_code(root: Path, skill_names: Sequence[str]) -> int:
    # No --exclude-standard: the root .gitignore must not drop files a package ships inside its skill.
    skill_dirs = [f"{SKILLS_PATH}/{name}" for name in skill_names]
    untracked = run_checked(
        ["git", "ls-files", "--others", "--exclude=__pycache__/", "-z", "--", *skill_dirs],
        cwd=root,
    ).stdout
    new_paths = [path for path in untracked.split("\0") if path]
    if new_paths:
        run_checked(["git", "add", "--force", "-N", "--", *new_paths], cwd=root)
    result = run_command(["git", "diff", "--exit-code", "--", f"{SKILLS_PATH}/", LOCK_PATH], cwd=root)
    if result.returncode not in (0, 1):
        detail = result.stderr or result.stdout
        fail(f"scoped git diff failed ({result.returncode}):\n{detail}")
    return result.returncode


def discover(root: Path, patch_output: Path) -> bool:
    pin = installer_pin(root / "pyproject.toml")
    run_checked(["uv", "lock", "--upgrade"], cwd=root)
    lock_text = (root / LOCK_PATH).read_text(encoding="utf-8")
    scratch_root = Path(os.environ.get("RUNNER_TEMP", str(root / ".cw" / "tmp")))
    scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="skill-drift-", dir=scratch_root) as temporary:
        temporary_root = Path(temporary)
        project_root = temporary_root / "project"
        project_root.mkdir()
        shutil.copy2(root / "pyproject.toml", project_root / "pyproject.toml")
        shutil.copy2(root / LOCK_PATH, project_root / LOCK_PATH)
        run_checked(["uv", "sync", "--locked", "--no-install-project"], cwd=project_root)
        run_checked(
            ["uvx", f"library-skills@{pin}", "install", "--claude", "--yes", "--copy", "--all"],
            cwd=project_root,
        )
        scan = run_checked(["uvx", f"library-skills@{pin}", "scan", "--all", "--json"], cwd=project_root)
        skills = parse_scan(scan.stdout)
        validate_scan_versions(skills, lock_text)
        incoming = project_root / SKILLS_PATH
        safe_skill_tree(incoming, {skill.name for skill in skills})
        old_names = {row.name for row in read_existing_inventory(root)}
        missing = sorted(old_names - {skill.name for skill in skills})
        if missing:
            fail(f"upstream scan is missing previously vendored skills: {', '.join(missing)}")
        run_collision_check(root, incoming)
        replace_package_skills(root, incoming, skills)
        run_collision_check(root, None)

    changed = git_diff_code(root, [skill.name for skill in skills])
    if changed == 0:
        set_github_output("drift", "false")
        print("No upstream skill drift detected.")
        return False
    patch_output.parent.mkdir(parents=True, exist_ok=True)
    # git writes the patch itself: decoding it here would corrupt non-UTF-8 reference files.
    command = ["git", "diff", "--binary", "--full-index", f"--output={patch_output.resolve()}"]
    run_checked([*command, "--", f"{SKILLS_PATH}/", LOCK_PATH], cwd=root)
    if not patch_output.stat().st_size:
        fail("scoped diff reported drift but produced an empty patch")
    set_github_output("drift", "true")
    print(f"Upstream skill drift detected; patch written to {patch_output}.")
    return True


def staged_paths(root: Path) -> list[str]:
    result = run_checked(["git", "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD"], cwd=root)
    return [path for path in result.stdout.split("\0") if path]


def staged_modes(root: Path) -> list[tuple[str, str]]:
    result = run_checked(["git", "diff", "--cached", "--no-renames", "--raw", "--no-abbrev", "HEAD"], cwd=root)
    modes: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        metadata, path = line.split("\t", 1)
        parts = metadata.split()
        if len(parts) != RAW_MODE_PARTS or not parts[0].startswith(":"):
            fail(f"malformed staged mode record: {line}")
        old_mode, new_mode = parts[0][1:], parts[1]
        if old_mode not in {"100644", "000000"} or new_mode not in {"100644", "000000"}:
            fail(f"unexpected file mode in staged patch: {path} {old_mode}->{new_mode}")
        modes.append((path, new_mode))
    return modes


def staged_blob(root: Path, path: str) -> str:
    result = run_checked(["git", "show", f":{path}"], cwd=root)
    return result.stdout


def head_blob(root: Path, path: str) -> str:
    result = run_checked(["git", "show", f"HEAD:{path}"], cwd=root)
    return result.stdout


def inventory_without_rows(text: str) -> str:
    _, start, end = parse_inventory(text)
    lines = text.splitlines()
    return "\n".join([*lines[:start], *lines[end:]])


def validate_staged_ownership(root: Path, after_names: set[str]) -> None:
    """Judge inventory claims by HEAD, never by what the patch says about itself."""
    local = {line.strip() for line in head_blob(root, OWNERSHIP_PATH).splitlines() if line.strip()}
    taken = sorted(local & after_names)
    if taken:
        fail(f"drift patch claims hand-authored skills as packages: {', '.join(taken)}")
    before_rows, _, _ = parse_inventory(head_blob(root, README_PATH))
    removed = sorted({row.name for row in before_rows} - after_names)
    if removed:
        fail(f"drift patch removes vendored packages: {', '.join(removed)}")


def validate_staged_patch(root: Path) -> list[str]:
    paths = staged_paths(root)
    if not paths:
        fail("drift patch did not stage any changes")
    after_text = staged_blob(root, README_PATH)
    after_rows, _, _ = parse_inventory(after_text)
    allowed_skill_names = {row.name for row in after_rows}
    validate_staged_ownership(root, allowed_skill_names)
    prefix = f"{SKILLS_PATH}/"
    for path in paths:
        if path in {LOCK_PATH, README_PATH}:
            continue
        parts = path.split("/")
        if not path.startswith(prefix) or len(parts) < SKILL_PATH_PARTS or parts[2] not in allowed_skill_names:
            fail(f"drift patch contains unexpected path: {path}")
    if README_PATH in paths and inventory_without_rows(head_blob(root, README_PATH)) != inventory_without_rows(
        after_text
    ):
        fail("drift patch changes README content outside the initial package inventory")
    staged_modes(root)
    return paths


def check_staged_skills(root: Path) -> None:
    """Run the collision guard on the index; `git apply --cached` leaves the working tree untouched."""
    with tempfile.TemporaryDirectory(prefix="skill-drift-index-") as temporary:
        run_checked(["git", "checkout-index", "--all", f"--prefix={temporary}/"], cwd=root)
        run_collision_check(Path(temporary), None)


def prepare_publication(root: Path, patch_path: Path) -> list[str]:
    status = run_checked(["git", "status", "--porcelain"], cwd=root).stdout
    if status:
        fail(f"publication checkout is not clean before patch application:\n{status}")
    if run_checked(["git", "diff", "--cached", "--quiet"], cwd=root).returncode != 0:
        fail("publication checkout has pre-staged changes")
    check = run_command(["git", "apply", "--cached", "--check", str(patch_path)], cwd=root)
    if check.returncode != 0:
        detail = check.stderr or check.stdout
        fail(f"drift patch does not apply to this base:\n{detail}")
    apply = run_command(["git", "apply", "--cached", "--binary", str(patch_path)], cwd=root)
    if apply.returncode != 0:
        detail = apply.stderr or apply.stdout
        fail(f"cannot apply drift patch to index:\n{detail}")
    paths = validate_staged_patch(root)
    check_staged_skills(root)
    return paths


def package_changes(old_lock: str, new_lock: str) -> tuple[list[PackageChange], bool]:
    old_versions, old_names, old_records = lock_packages(old_lock)
    new_versions, new_names, new_records = lock_packages(new_lock)
    changes: list[PackageChange] = []
    for name in sorted(set(old_versions) | set(new_versions)):
        old = tuple(sorted(old_versions.get(name, set())))
        new = tuple(sorted(new_versions.get(name, set())))
        changed_versions = old != new
        metadata_changed = old == new and old_records.get(name) != new_records.get(name)
        if changed_versions or metadata_changed:
            candidates = sorted(set(old_names.get(name, ())) | set(new_names.get(name, ())))
            display = candidates[0] if candidates else name
            changes.append(PackageChange(display, old, new, metadata_changed))
    old_data = tomllib.loads(old_lock)
    new_data = tomllib.loads(new_lock)
    old_top = {key: value for key, value in old_data.items() if key != "package"}
    new_top = {key: value for key, value in new_data.items() if key != "package"}
    return changes, old_top != new_top


def version_text(versions: Sequence[str]) -> str:
    return ", ".join(versions) if versions else "absent"


def build_title(package_names: Sequence[str], limit: int = TITLE_LIMIT) -> str:
    names = sorted(set(package_names)) or [LOCK_PATH]
    full = TITLE_PREFIX + ", ".join(names)
    if len(full) <= limit:
        return full
    for shown_count in range(len(names), -1, -1):
        omitted = len(names) - shown_count
        suffix = f"+{omitted} packages"
        shown = ", ".join(names[:shown_count])
        details = f"{shown} {suffix}" if shown else suffix
        title = TITLE_PREFIX + details
        if len(title) <= limit:
            return title
    fail(f"title limit {limit} is too small for the overflow marker")


def read_inventory_text(root: Path, *, staged: bool) -> str:
    if staged:
        return staged_blob(root, README_PATH)
    return head_blob(root, README_PATH)


def skill_version_text(old: InventoryRow | None, row: InventoryRow) -> str:
    if old is None:
        return f"{row.version} (new)"
    if old.version != row.version:
        return f"{old.version} → {row.version}"
    return f"{row.version} (version unchanged; skill content or references changed)"


def changed_skill_rows(
    paths: Sequence[str],
    old_rows: Mapping[str, InventoryRow],
    new_rows: Mapping[str, InventoryRow],
) -> tuple[set[str], list[str]]:
    skill_names = {
        parts[2]
        for path in paths
        if path.startswith(f"{SKILLS_PATH}/")
        and path != README_PATH
        and len(parts := path.split("/")) >= SKILL_PATH_PARTS
    }
    # A lock bumped outside this workflow can move only the inventory row, with identical skill files.
    skill_names |= {
        name
        for name, row in new_rows.items()
        if (old := old_rows.get(name)) is None or (old.package, old.version) != (row.package, row.version)
    }
    package_names: set[str] = set()
    skill_lines: list[str] = []
    for name in sorted(skill_names):
        row = new_rows.get(name) or old_rows.get(name)
        if row is None:
            fail(f"changed skill path {name!r} is missing from the package inventory")
        package_names.add(row.package_display)
        skill_lines.append(f"- `{name}/` from {row.package_display} {skill_version_text(old_rows.get(name), row)}")
    return package_names, skill_lines


def lock_change_lines(changes: Sequence[PackageChange], global_metadata_changed: bool) -> list[str]:
    if changes:
        lines = []
        for change in changes:
            old = version_text(change.old_versions)
            new = version_text(change.new_versions)
            if change.metadata_changed:
                lines.append(f"- `{change.name}`: unchanged version {new}; lock metadata changed")
            else:
                lines.append(f"- `{change.name}`: {old} → {new}")
        if global_metadata_changed:
            lines.append("- `uv.lock`: global lock metadata changed alongside package records.")
        return lines
    if global_metadata_changed:
        return ["- `uv.lock`: global lock metadata changed without package version changes"]
    return ["- No lock package versions changed."]


def summary_content(root: Path, source_sha: str) -> tuple[str, str]:
    old_lock = head_blob(root, LOCK_PATH)
    new_lock = staged_blob(root, LOCK_PATH)
    changes, global_metadata_changed = package_changes(old_lock, new_lock)
    old_rows, _, _ = parse_inventory(read_inventory_text(root, staged=False))
    new_rows, _, _ = parse_inventory(read_inventory_text(root, staged=True))
    old_map = inventory_map(old_rows)
    new_map = inventory_map(new_rows)
    skill_packages, skill_lines = changed_skill_rows(staged_paths(root), old_map, new_map)
    # One spelling per package: the inventory's display name wins over the lock's.
    spellings = {normalize_name(change.name): change.name for change in changes}
    spellings.update({normalize_name(name): name for name in skill_packages})
    package_names = set(spellings.values())

    if not package_names and global_metadata_changed:
        package_names.add(LOCK_PATH)
    if not package_names:
        fail("staged drift contains no package or lock metadata changes")

    lines = [
        f"Upstream skill drift detected from `{source_sha}`.",
        "",
        "Package and lock changes:",
        *lock_change_lines(changes, global_metadata_changed),
    ]
    if skill_lines:
        lines.extend(("", "Changed skill paths:", *skill_lines))
    title = build_title(sorted(package_names))
    body = "\n".join(lines) + "\n"
    return title, body


def remote_ref(root: Path, ref: str) -> str | None:
    result = run_command(["git", "ls-remote", "--exit-code", "--refs", "origin", ref], cwd=root)
    if result.returncode == GIT_NO_MATCH and not result.stdout.strip():
        return None
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        fail(f"cannot observe remote {ref} (git ls-remote exit {result.returncode}): {detail}")
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        fail(f"remote {ref} observation is malformed: {result.stdout!r}")
    fields = lines[0].split()
    if len(fields) != INVENTORY_SOURCE_PARTS or fields[1] != ref or SHA.fullmatch(fields[0]) is None:
        fail(f"remote {ref} observation is malformed: {result.stdout!r}")
    return fields[0]


def parse_pr_record(value: object, repository: str) -> PullRequest:
    if not isinstance(value, dict):
        fail("GitHub PR response must be an object")
    number: object = value.get("number")
    if type(number) is not int or number < 1:
        fail("GitHub PR response has invalid number")
    validate_pr_owner(value, repository, number)
    head, base = parse_pr_branches(value, number)
    head_sha = parse_pr_sha(value, number)
    url = parse_pr_url(value, repository, number)
    return PullRequest(number, repository, head, base, head_sha, url)


def validate_pr_owner(value: Mapping[str, object], repository: str, number: int) -> None:
    if value.get("isCrossRepository") is not False:
        fail("selected GitHub PR is a fork")
    head_repository = value.get("headRepository")
    if not isinstance(head_repository, dict):
        fail("GitHub PR response is missing headRepository")
    if head_repository.get("nameWithOwner") != repository:
        fail(f"GitHub PR {number} head repository does not match {repository}")
    if value.get("state") != "OPEN":
        fail(f"GitHub PR {number} is not open: {value.get('state')!r}")


def parse_pr_branches(value: Mapping[str, object], number: int) -> tuple[str, str]:
    head: object = value.get("headRefName")
    base: object = value.get("baseRefName")
    if not isinstance(head, str) or not isinstance(base, str):
        fail(f"GitHub PR {number} is missing head or base branch")
    if head != BOT_BRANCH or base != BASE_BRANCH:
        fail(f"GitHub PR {number} branch mismatch: expected {BOT_BRANCH}->{BASE_BRANCH}, observed {head}->{base}")
    return head, base


def parse_pr_sha(value: Mapping[str, object], number: int) -> str:
    head_sha: object = value.get("headRefOid")
    if not isinstance(head_sha, str) or SHA.fullmatch(head_sha) is None:
        fail(f"GitHub PR {number} has invalid head SHA")
    return head_sha


def parse_pr_url(value: Mapping[str, object], repository: str, number: int) -> str:
    url: object = value.get("url")
    expected_path = f"/{repository}/pull/{number}"
    if not isinstance(url, str):
        fail(f"GitHub PR {number} is missing URL")
    parsed_url = urlsplit(url)
    if parsed_url.scheme != "https" or parsed_url.netloc != "github.com" or parsed_url.path != expected_path:
        fail(f"GitHub PR {number} URL does not identify {repository}#{number}: {url!r}")
    return url


def lookup_open_pr(repository: str, *, cwd: Path, env: Mapping[str, str]) -> PullRequest | None:
    result = run_checked(
        ["gh", "pr", "list", "--repo", repository, "--head", BOT_BRANCH, "--state", "open", "--json", PR_FIELDS],
        cwd=cwd,
        env=env,
    )
    try:
        payload: object = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        fail(f"gh pr list returned invalid JSON: {error}", error)
    if not isinstance(payload, list):
        fail("gh pr list JSON must be an array")
    matches: list[PullRequest] = []
    for item in payload:
        if not isinstance(item, dict):
            fail("gh pr list returned a non-object entry")
        cross_repository: object = item.get("isCrossRepository")
        if not isinstance(cross_repository, bool):
            fail("gh pr list entry is missing isCrossRepository")
        if cross_repository:
            continue
        matches.append(parse_pr_record(item, repository))
    if len(matches) > 1:
        numbers = ", ".join(str(item.number) for item in matches)
        fail(f"multiple same-repository open PRs use {BOT_BRANCH}: {numbers}")
    return matches[0] if matches else None


def require_remote_main(root: Path, source_sha: str) -> None:
    observed = remote_ref(root, f"refs/heads/{BASE_BRANCH}")
    if observed != source_sha:
        fail(f"source main changed: expected {source_sha}, observed {observed}")


def verify_pr_selection(
    initial: PullRequest | None,
    final: PullRequest | None,
    expected_sha: str,
) -> None:
    if initial is None:
        if final is not None:
            fail(f"open PR appeared during publication: expected none, observed {final.number}")
        return
    if final is None:
        fail(f"selected PR disappeared during publication: expected {initial.number}, observed none")
    expected_identity = (initial.number, initial.repository, initial.head, initial.base)
    observed_identity = (final.number, final.repository, final.head, final.base)
    if observed_identity != expected_identity:
        fail(f"open PR selection changed: expected {expected_identity}, observed {observed_identity}")
    if final.head_sha != expected_sha:
        fail(f"selected PR head changed: expected {expected_sha}, observed {final.head_sha}")


def create_url_number(output: str, repository: str) -> tuple[int, str]:
    candidates = re.findall(r"https://github\.com/[^\s]+/pull/[0-9]+", output)
    if len(candidates) != 1:
        fail(f"gh pr create did not return exactly one PR URL: {output!r}")
    url = candidates[0].rstrip(".,)")
    parsed_url = urlsplit(url)
    match = re.fullmatch(re.escape(f"/{repository}/pull/") + r"(?P<number>[0-9]+)", parsed_url.path)
    if parsed_url.scheme != "https" or parsed_url.netloc != "github.com" or match is None:
        fail(f"gh pr create returned a URL for the wrong repository: {url!r}")
    return int(match.group("number")), url


def verify_live_pr(
    repository: str,
    number: int,
    expected_sha: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> PullRequest:
    result = run_checked(
        ["gh", "pr", "view", str(number), "--repo", repository, "--json", PR_FIELDS],
        cwd=cwd,
        env=env,
    )
    try:
        payload: object = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        fail(f"gh pr view returned invalid JSON: {error}", error)
    pr = parse_pr_record(payload, repository)
    if pr.number != number:
        fail(f"gh pr view number mismatch: expected {number}, observed {pr.number}")
    if pr.head_sha != expected_sha:
        fail(f"gh pr view head mismatch: expected {expected_sha}, observed {pr.head_sha}")
    return pr


def publication_from_environment(root: Path) -> Publication:
    token = os.environ.get("SKILL_DRIFT_TOKEN")
    if not token:
        fail("SKILL_DRIFT_TOKEN is required before drift publication")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    source_sha = os.environ.get("GITHUB_SHA", "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        fail("GITHUB_REPOSITORY is missing or malformed")
    if SHA.fullmatch(source_sha) is None:
        fail("GITHUB_SHA is missing or malformed")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        fail("GITHUB_STEP_SUMMARY is missing before publication")
    validate_staged_patch(root)
    title, body = summary_content(root, source_sha)
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    return Publication(repository, source_sha, Path(summary_path), title, body, env)


def tree_matches_source(root: Path, tip: str, source_sha: str, desired_tree: str) -> bool:
    run_checked(
        [
            "git",
            "fetch",
            "--no-tags",
            "origin",
            f"refs/heads/{BOT_BRANCH}:refs/remotes/origin/{BOT_BRANCH}",
        ],
        cwd=root,
    )
    remote_parent = run_command(["git", "rev-parse", f"{tip}^"], cwd=root)
    if remote_parent.returncode != 0:
        return False
    remote_tree = run_checked(["git", "rev-parse", f"{tip}^{{tree}}"], cwd=root).stdout.strip()
    return remote_parent.stdout.strip() == source_sha and remote_tree == desired_tree


def push_bot_branch(
    root: Path,
    initial_tip: str | None,
    env: Mapping[str, str],
) -> str:
    run_checked(
        [
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            "chore: update upstream skill drift",
        ],
        cwd=root,
    )
    expected_sha = run_checked(["git", "rev-parse", "HEAD"], cwd=root).stdout.strip()
    lease = f"refs/heads/{BOT_BRANCH}:{initial_tip or ''}"
    run_checked(
        ["git", "push", f"--force-with-lease={lease}", "origin", f"HEAD:refs/heads/{BOT_BRANCH}"],
        cwd=root,
        env=env,
    )
    return expected_sha


def advance_bot_branch(
    root: Path,
    source_sha: str,
    initial_tip: str | None,
    env: Mapping[str, str],
) -> str:
    require_remote_main(root, source_sha)
    desired_tree = run_checked(["git", "write-tree"], cwd=root).stdout.strip()
    if initial_tip is not None and tree_matches_source(root, initial_tip, source_sha, desired_tree):
        return initial_tip
    return push_bot_branch(root, initial_tip, env)


def mutate_and_verify_pr(
    publication: Publication,
    initial_pr: PullRequest | None,
    expected_sha: str,
    body_path: Path,
    *,
    cwd: Path,
) -> PullRequest:
    final_pr = lookup_open_pr(publication.repository, cwd=cwd, env=publication.env)
    verify_pr_selection(initial_pr, final_pr, expected_sha)
    if initial_pr is None:
        result = run_checked(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                publication.repository,
                "--base",
                BASE_BRANCH,
                "--head",
                BOT_BRANCH,
                "--title",
                publication.title,
                "--body-file",
                str(body_path),
                "--label",
                PR_LABEL,
            ],
            cwd=cwd,
            env=publication.env,
        )
        number, expected_url = create_url_number(result.stdout, publication.repository)
    else:
        number = initial_pr.number
        expected_url = initial_pr.url
        run_checked(
            [
                "gh",
                "pr",
                "edit",
                str(number),
                "--repo",
                publication.repository,
                "--title",
                publication.title,
                "--body-file",
                str(body_path),
                "--add-label",
                PR_LABEL,
            ],
            cwd=cwd,
            env=publication.env,
        )
    verified = verify_live_pr(publication.repository, number, expected_sha, cwd=cwd, env=publication.env)
    if verified.url != expected_url:
        fail(f"verified PR URL mismatch: expected {expected_url}, observed {verified.url}")
    return verified


def publish(root: Path) -> str:
    publication = publication_from_environment(root)
    body_path = Path(run_checked(["git", "rev-parse", "--git-path", "skill-drift-body.md"], cwd=root).stdout.strip())
    if not body_path.is_absolute():
        body_path = root / body_path
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(publication.body, encoding="utf-8")
    try:
        run_checked(["gh", "auth", "setup-git"], cwd=root, env=publication.env)
        initial_pr = lookup_open_pr(publication.repository, cwd=root, env=publication.env)
        initial_tip = remote_ref(root, f"refs/heads/{BOT_BRANCH}")
        if initial_pr is not None and initial_tip != initial_pr.head_sha:
            fail(f"existing PR head does not match bot branch: PR {initial_pr.head_sha}, remote {initial_tip}")
        expected_sha = advance_bot_branch(root, publication.source_sha, initial_tip, publication.env)
        require_remote_main(root, publication.source_sha)
        observed_tip = remote_ref(root, f"refs/heads/{BOT_BRANCH}")
        if observed_tip != expected_sha:
            fail(f"bot branch changed before PR mutation: expected {expected_sha}, observed {observed_tip}")
        verified = mutate_and_verify_pr(publication, initial_pr, expected_sha, body_path, cwd=root)
    finally:
        body_path.unlink(missing_ok=True)

    with publication.summary_path.open("a", encoding="utf-8") as summary:
        summary.write(f"## Upstream Skill Drift\n\nVerified PR: {verified.url}\n")
    print(f"Verified upstream skill drift PR: {verified.url}")
    return verified.url


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover_parser = commands.add_parser("discover", help="refresh upstream skills and write a scoped patch")
    discover_parser.add_argument("--patch-output", type=Path, required=True)
    prepare_parser = commands.add_parser("prepare-publication", help="validate and stage a discovery patch")
    prepare_parser.add_argument("--patch", type=Path, required=True)
    commands.add_parser("publish", help="publish a validated drift patch to the stable PR branch")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "discover":
            discover(root, args.patch_output)
        elif args.command == "prepare-publication":
            paths = prepare_publication(root, args.patch)
            print(f"Validated drift patch paths: {', '.join(paths)}")
        elif args.command == "publish":
            publish(root)
        else:
            fail(f"unsupported command: {args.command}")
    except (DriftError, OSError, subprocess.SubprocessError) as error:
        print(f"skill drift failed: {error}", file=sys.stderr)
        print(f"Recovery: {RECOVERY[args.command]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
