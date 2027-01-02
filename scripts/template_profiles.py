"""Apply profile-specific file selection to the staged Copier template."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PROFILE_CONDITIONS = {
    "DEMO": "profile != 'minimal'",
    "INTEGRATION": "profile in ['external', 'ory']",
    "MINIMAL": "profile == 'minimal'",
    "ORY": "profile == 'ory'",
    "SOURCE": "profile == 'source'",
    "STANDALONE": "profile == 'standalone'",
}
DATABASE_QUERY_PANEL_ID = 13
COMPOSE_APPLICATION_PACKAGE_REFERENCE_COUNT = 3
MARKER = re.compile(
    r"^\s*(?:#|<!--|\.\.)\s*COPIER:(?:PROFILE-(?P<group>[A-Z]+)|(?P<public>PUBLIC)(?:-IMPORT)?)"
    r"-(?P<edge>BEGIN|END)(?:\s*-->)?\s*$"
)


def _conditional_name(path: Path, condition: str) -> None:
    """Give one staged file a Copier-rendered filename condition."""
    destination = path.with_name(f"{{% if {condition} %}}{path.name}{{% endif %}}")
    if destination.exists():
        msg = f"Conditional template path already exists: {destination}"
        raise ValueError(msg)
    path.rename(destination)


def _extend_directory_paths(package: Path, paths: list[str], directories: list[str]) -> None:
    """Add directory contents to one profile's explicit file paths."""
    for directory in directories:
        found = [str(path.relative_to(package)) for path in (package / directory).rglob("*") if path.is_file()]
        if not found:
            msg = f"Expected profile directory is missing or empty: {package / directory}"
            raise ValueError(msg)
        paths.extend(found)


def _conditionalize_files(root: Path, selections: dict[str, tuple[str, str]]) -> None:
    """Apply conditions after checking every expected template path exists."""
    for relative_path, (condition, description) in selections.items():
        path = root / relative_path
        if not path.is_file():
            msg = f"Expected {description} is missing: {path}"
            raise ValueError(msg)
        _conditional_name(path, condition)


def _conditionalize_migrations(root: Path) -> None:
    """Keep demo migrations and a minimal-profile versions placeholder."""
    versions = root / "alembic" / "versions"
    revisions = list(versions.glob("*.py"))
    if not revisions:
        msg = f"Expected migration revisions in alembic/versions are missing: {versions}"
        raise ValueError(msg)
    for path in revisions:
        _conditional_name(path, PROFILE_CONDITIONS["DEMO"])
    placeholder = versions / ".keep"
    placeholder.write_text("", encoding="utf-8")
    _conditional_name(placeholder, PROFILE_CONDITIONS["MINIMAL"])


def _conditionalize_grafana_dashboard(root: Path) -> None:
    """Keep the database panel only for profiles that register its histogram."""
    path = root / "k8s" / "grafana-dashboard.json"
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(dashboard, dict):
        msg = f"Expected a Grafana dashboard object in {path}"
        raise TypeError(msg)
    panels = dashboard.get("panels")
    if not isinstance(panels, list):
        msg = f"Expected a Grafana panel list in {path}"
        raise TypeError(msg)
    if not all(isinstance(panel, dict) for panel in panels):
        msg = f"Expected every Grafana panel to be an object in {path}"
        raise ValueError(msg)
    database_panels = [
        panel for panel in panels if isinstance(panel, dict) and panel.get("id") == DATABASE_QUERY_PANEL_ID
    ]
    if len(database_panels) != 1:
        msg = (
            f"Expected exactly one database query panel (id {DATABASE_QUERY_PANEL_ID}) "
            f"in {path}, found {len(database_panels)}"
        )
        raise ValueError(msg)

    minimal_dashboard = {
        **dashboard,
        "panels": [panel for panel in panels if panel.get("id") != DATABASE_QUERY_PANEL_ID],
    }
    # Tags stay inline: Copier keeps their newlines, so own-line tags would render extra blank lines.
    content = (
        "{% if "
        + PROFILE_CONDITIONS["DEMO"]
        + " %}"
        + json.dumps(dashboard, indent=2)
        + "{% else %}"
        + json.dumps(minimal_dashboard, indent=2)
        + "{% endif %}\n"
    )
    path.write_text(content, encoding="utf-8")


def _conditionalize_paths(root: Path) -> None:
    """Select modules, tests, migrations and infrastructure by profile."""
    package = root / "{{ project_slug }}"
    demo_paths = [
        "models/activity_log.py",
        "models/document.py",
        "models/membership.py",
        "models/organization.py",
        "models/shared.py",
        "models/user.py",
        "api/documents.py",
        "api/memberships.py",
        "api/organizations.py",
        "core/activity_logging.py",
        "core/permissions.py",
        "core/storage.py",
        "core/storage_providers.py",
        "core/tenants.py",
        "core/exemptions.py",
        "tests/integration/test_activity_logging.py",
        "tests/integration/test_migrations.py",
        "tests/integration/test_membership_service.py",
        "tests/integration/test_organization_service.py",
        "tests/integration/test_user_service.py",
        "tests/integration/test_tenants_unit.py",
        "tests/integration/test_tenant_isolation.py",
        "tests/integration/test_security_xss.py",
        "tests/integration/test_security_sql_injection.py",
        "tests/integration/test_rbac_permissions.py",
        "tests/integration/test_race_conditions.py",
        "tests/integration/test_organizations.py",
        "tests/integration/test_memberships.py",
        "tests/integration/test_documents.py",
        "tests/integration/test_timestamp_triggers.py",
        "tests/unit/test_metrics.py",
        "tests/unit/test_membership_model.py",
        "tests/unit/test_storage_optional_deps.py",
        "tests/unit/test_storage_providers.py",
        "tests/integration/test_cache_e2e.py",
        "tests/integration/test_cache_lifespan_integration.py",
        "tests/mocks/storage_providers.py",
    ]
    minimal_paths = ["tests/integration/test_migration_scaffold.py"]
    integration_paths = [
        "api/realtime_schemas.py",
        "api/users.py",
        "operator_api.py",
        "core/background_tasks.py",
        "core/operator_auth.py",
        "tests/unit/test_background_tasks.py",
        "core/auth.py",
        "core/http_client.py",
        "tests/mocks/auth_providers.py",
        "tests/integration/test_auth_security.py",
        "tests/integration/test_realtime_e2e.py",
        "tests/integration/test_users.py",
        "tests/integration/test_private_entrypoints.py",
        "tests/unit/test_auth_unit.py",
        "tests/unit/test_exemptions.py",
        "tests/unit/test_http_client.py",
        "tests/unit/test_main_middleware_order.py",
        "tests/unit/test_realtime.py",
    ]
    ory_paths = [
        "api/admin.py",
        "machine_api.py",
        "tests/integration/test_admin_webhook.py",
    ]
    standalone_paths = [
        "services/single_tenant.py",
        "tests/integration/test_public_single_tenant.py",
    ]
    _extend_directory_paths(package, demo_paths, ["cache", "services", "tests/unit/cache"])
    _extend_directory_paths(package, integration_paths, ["realtime"])
    ory_service_paths = {
        "services/gateway_policy.py",
        "services/kratos_admin.py",
        "services/gateway_provisioning.py",
    }
    demo_paths = [path for path in demo_paths if path not in ory_service_paths]
    # The policy models travel with the shared migration chain, not with the Ory runtime.
    demo_paths.append("models/gateway_policy.py")
    ory_paths.extend(
        [
            "gateway_operator.py",
            *sorted(ory_service_paths),
            "tests/fixtures/kratos_identity.json",
            "tests/integration/test_gateway_invariant.py",
            "tests/integration/test_gateway_lifecycle.py",
            "tests/integration/test_gateway_operator.py",
            "tests/integration/test_gateway_tenant_isolation.py",
            "tests/integration/test_gateway_policy.py",
            "tests/unit/test_gateway_kratos_admin.py",
            "tests/integration/test_gateway_operator_flows.py",
            "tests/unit/test_gateway_policy.py",
            "tests/unit/test_gateway_revocation.py",
        ]
    )

    selected: dict[str, tuple[str, str]] = {
        **{str(package / path): (PROFILE_CONDITIONS["DEMO"], "profile-specific template file") for path in demo_paths},
        **{
            str(package / path): (PROFILE_CONDITIONS["MINIMAL"], "profile-specific template file")
            for path in minimal_paths
        },
        **{
            str(package / path): (PROFILE_CONDITIONS["INTEGRATION"], "profile-specific template file")
            for path in integration_paths
        },
        **{str(package / path): (PROFILE_CONDITIONS["ORY"], "profile-specific template file") for path in ory_paths},
        **{
            str(package / path): (PROFILE_CONDITIONS["STANDALONE"], "profile-specific template file")
            for path in standalone_paths
        },
    }
    _conditionalize_files(root, selected)
    _conditionalize_migrations(root)
    _conditionalize_files(
        root,
        {
            "scripts/export-operator-openapi.sh": (
                PROFILE_CONDITIONS["INTEGRATION"],
                "private operator OpenAPI exporter",
            )
        },
    )

    ory_files = [
        "compose.kratos.yaml",
        "scripts/ory_flows.py",
        "scripts/ory_policy_flows.py",
        "scripts/ory_gateway_flows.py",
        "scripts/ory-edge.cfg",
        "scripts/prepare-kratos.sh",
        "scripts/test-kratos.sh",
        "k8s/kratos-config.yaml",
        "k8s/kratos-identity-schema.yaml",
        "k8s/oathkeeper-config.yaml",
        "k8s/oathkeeper-rules.yaml",
        "k8s/postgres-init-configmap.yaml",
    ]
    _conditionalize_files(
        root,
        {relative_path: (PROFILE_CONDITIONS["ORY"], "Ory template file") for relative_path in ory_files},
    )

    demo_docs = [
        "docs/TENANT_ISOLATION.md",
        "docs/activity_logging.md",
        "docs/deployment_variants.md",
        "docs/testing_external_services.md",
        "docs/caching.md",
    ]
    integration_docs = [
        "docs/background_jobs.md",
        "docs/copier_auth_configuration.md",
        "docs/implementing_email_service.md",
        "docs/implementing_log_archival.md",
        "docs/implementing_reports.md",
        "docs/service_integration_patterns.md",
    ]
    _conditionalize_files(
        root,
        {relative_path: (PROFILE_CONDITIONS["DEMO"], "demo guide") for relative_path in demo_docs},
    )
    integration_selections = {
        relative_path: (PROFILE_CONDITIONS["INTEGRATION"], "integration guide") for relative_path in integration_docs
    }
    _conditionalize_files(root, integration_selections)


def _import_section(line: str) -> str | None:
    """Name the isort section of a one-line or opening import statement."""
    match = re.match(r"(?:from|import) +([A-Za-z_{][\w{} ]*)", line)
    if match is None:
        return None
    root = match.group(1).split(" import")[0].strip()
    if root.startswith("{{"):
        return "first-party"
    return "standard-library" if root in sys.stdlib_module_names else "third-party"


def _statement_section(lines: list[str], index: int) -> str | None:
    """Name the section of the import statement that ends at one line."""
    if lines[index].strip() == ")":
        while index > 0 and lines[index].startswith((" ", "\t", ")", "#")):
            index -= 1
    return _import_section(lines[index])


def _marker_run(lines: list[str], start: int) -> int:
    """Return the end of a run of blank lines and markers."""
    while start < len(lines) and (not lines[start].strip() or MARKER.fullmatch(lines[start].rstrip("\r\n"))):
        start += 1
    return start


def _ends_import_region(lines: list[str], start: int) -> bool:
    """Whether the block beginning at one import is the last of the imports."""
    for index in range(start, len(lines)):
        if MARKER.fullmatch(lines[index].rstrip("\r\n")):
            after = _marker_run(lines, index)
            return "END" in lines[index] and (after == len(lines) or not lines[after].startswith(("from ", "import ")))
    return False


def _import_boundary(lines: list[str], above: int, run: list[str], below: int) -> list[str] | None:
    """Rebuild the markers between two imports with at most one blank line.

    The one blank that a new section or a comment needs goes between the closing
    and opening markers, so that omitting either block keeps it. Returns None
    when the run does not sit between imports.
    """
    section = _statement_section(lines, above)
    following = next((line for line in lines[below:] if line.strip() and not line.startswith("#")), "")
    if section is None or _import_section(following) is None:
        return None
    needs_blank = lines[below].startswith("#") or section != _import_section(following)
    markers = [line for line in run if line.strip()]
    split = next((number for number, line in enumerate(markers) if "BEGIN" in line), len(markers))
    # A block that ends the import region keeps its own separator.
    if split < len(markers) and _ends_import_region(lines, below):
        split = len(markers)
    return markers[:split] + (["\n"] if needs_blank else []) + markers[split:]


def _separator(run: list[str]) -> list[str]:
    """Move the blank lines around markers to just before the following code.

    They then sit inside the last block opened before that code, so omitting
    a block also omits its separator and never doubles the one around it.
    """
    longest = current = 0
    for line in run:
        current = 0 if line.strip() else current + 1
        longest = max(longest, current)
    return [line for line in run if line.strip()] + ["\n"] * longest


def _normalize_marker_blanks(lines: list[str], suffix: str) -> list[str]:
    """Keep spacing correct whichever profile blocks are selected."""
    output: list[str] = []
    index = 0
    while index < len(lines):
        output.append(lines[index])
        end = _marker_run(lines, index + 1)
        run = lines[index + 1 : end]
        if not any(line.strip() for line in run):
            index += 1
            continue
        if end == len(lines):
            output.extend(line for line in run if line.strip())
            break
        rebuilt = None
        if suffix == ".py":
            rebuilt = _import_boundary(lines, index, run, end)
        output.extend(_separator(run) if rebuilt is None else rebuilt)
        index = end
    return output


def _block_spans(path: Path, lines: list[str]) -> list[tuple[int, int, str]]:
    """Pair BEGIN and END marker lines, rejecting malformed markers."""
    open_blocks: list[tuple[int, str]] = []
    spans: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        match = MARKER.fullmatch(line.rstrip("\r\n"))
        if match is None:
            if "COPIER:PROFILE-" in line or "COPIER:PUBLIC-" in line:
                msg = f"{path}:{index + 1}: malformed profile marker"
                raise ValueError(msg)
            continue
        group = "STANDALONE" if match.group("public") else match.group("group")
        if group not in PROFILE_CONDITIONS:
            msg = f"{path}:{index + 1}: unknown profile marker group {group!r}"
            raise ValueError(msg)
        if match.group("edge") == "BEGIN":
            open_blocks.append((index, group))
            continue
        if not open_blocks or open_blocks[-1][1] != group:
            msg = f"{path}:{index + 1}: unmatched or crossed profile marker for {group}"
            raise ValueError(msg)
        begin, _ = open_blocks.pop()
        spans.append((begin, index, group))
    if open_blocks:
        msg = f"{path}: unclosed profile markers: {[group for _, group in open_blocks]!r}"
        raise ValueError(msg)
    return spans


def _render_markers(path: Path, suffix: str) -> None:
    """Replace source-safe comment markers with balanced Jinja blocks.

    Marker lines are removed and each tag is prefixed to the following line, so
    a selected block renders exactly as the source without its marker lines.
    """
    source = path.read_text(encoding="utf-8")
    if "COPIER:PROFILE-" not in source and "COPIER:PUBLIC-" not in source:
        return
    lines = source.splitlines(keepends=True)
    lines = _normalize_marker_blanks(lines, suffix)
    before_line: dict[int, list[str]] = {}
    markers: set[int] = set()
    for begin, end, group in _block_spans(path, lines):
        markers.update((begin, end))
        before_line.setdefault(begin, []).append(f"{{% if {PROFILE_CONDITIONS[group]} %}}")
        before_line.setdefault(end + 1, []).append("{% endif %}")

    output: list[str] = []
    pending: list[str] = []
    for index, line in enumerate(lines):
        pending.extend(before_line.get(index, []))
        if index not in markers:
            output.append("".join(pending) + line)
            pending.clear()
    pending.extend(before_line.get(len(lines), []))
    path.write_text("".join(output + pending), encoding="utf-8")


def _quoted(answer: str) -> str:
    """Return Jinja rendering one answer as a double-quoted string literal.

    ``tojson`` writes characters beyond U+FFFF as surrogate pair escapes, which
    TOML rejects, so those are emitted literally.
    """
    return (
        f'"{{% for character in {answer} %}}'
        "{% if character > '\\uffff' %}{{ character }}"
        '{% else %}{{ (character | tojson)[1:-1] }}{% endif %}{% endfor %}"'
    )


def _escape_metadata(root: Path) -> None:
    """Render free-text answers as quoted literals that Python and TOML accept."""
    replacements = {
        "docs/conf.py": ('project = "FastAPI Template"', f"project = {_quoted('project_name')}"),
        "pyproject.toml": ('description = "{{ description }}"', f"description = {_quoted('description')}"),
    }
    for relative_path, (old, new) in replacements.items():
        path = root / relative_path
        content = path.read_text(encoding="utf-8") if path.is_file() else ""
        if content.count(old) != 1:
            msg = f"Expected one metadata line {old!r} in {path}"
            raise ValueError(msg)
        path.write_text(content.replace(old, new), encoding="utf-8")


def _render_ory_defaults(root: Path) -> None:
    """Stage Copier expressions for the runnable Ory defaults."""
    path = root / "k8s" / "kratos-config.yaml"
    source = path.read_text(encoding="utf-8")
    raw_open = "{% raw %}"
    raw_close = "{% endraw %}"
    if source.startswith(raw_open) and source.endswith(raw_close):
        source = source[len(raw_open) : -len(raw_close)]
    elif raw_open in source or raw_close in source:
        msg = f"Expected balanced Kubernetes raw wrapper in staged Kratos ConfigMap: {path}"
        raise ValueError(msg)
    # An unchanged default origin means the bundled HTTPS edge serves the UI.
    edge_default = "cors_origins == 'http://localhost:5173'"
    edge_origin = "'https://ory-gateway.test:8443'"
    origin_list = "cors_origins.split(',') | map('trim') | list"
    first_origin = "cors_origins.split(',')[0] | trim"
    replacements = {
        "http://localhost:4433/": (1, "https://ory-gateway.test:8444/"),
        '["http://localhost:5173"]': (
            2,
            f"{{{{ ([{edge_origin}] if {edge_default} else ({origin_list})) | tojson }}}}",
        ),
        "http://localhost:5173/": (
            8,
            f"{{{{ ({edge_origin} if {edge_default} else {first_origin}) }}}}/",
        ),
    }
    for anchor, (expected_count, replacement) in replacements.items():
        count = source.count(anchor)
        if count != expected_count:
            msg = f"Expected {expected_count} {anchor} defaults in {path}, found {count}"
            raise ValueError(msg)
        source = source.replace(anchor, replacement)
    if (
        '["http://localhost:5173"]' in source
        or "http://localhost:5173/" in source
        or "base_url: http://localhost:4433/" in source
    ):
        msg = f"Unrendered Ory origin default remains in {path}"
        raise ValueError(msg)
    path.write_text(source, encoding="utf-8")

    compose = root / "compose.kratos.yaml"
    content = compose.read_text(encoding="utf-8")
    old = "PROJECT_SLUG: fastapi_template"
    if content.count(old) != COMPOSE_APPLICATION_PACKAGE_REFERENCE_COUNT:
        msg = (
            f"Expected {COMPOSE_APPLICATION_PACKAGE_REFERENCE_COUNT} application package names in {compose}, "
            f"found {content.count(old)}"
        )
        raise ValueError(msg)
    compose.write_text(content.replace(old, 'PROJECT_SLUG: "{{ project_slug }}"'), encoding="utf-8")

    content = compose.read_text(encoding="utf-8")
    old = "fastapi_template.gateway_operator"
    if content.count(old) != 1:
        msg = f"Expected one gateway operator module name in {compose}, found {content.count(old)}"
        raise ValueError(msg)
    compose.write_text(content.replace(old, "{{ project_slug }}.gateway_operator"), encoding="utf-8")

    dotenv = root / "dotenv.example"
    content = dotenv.read_text(encoding="utf-8")
    old = "CORS_ALLOWED_ORIGINS={{ cors_origins }}"
    new = (
        "CORS_ALLOWED_ORIGINS={{ ((['https://ory-gateway.test:8443'] | join(',')) "
        "if cors_origins == 'http://localhost:5173' else "
        "(cors_origins.split(',') | map('trim') | join(','))) if profile == 'ory' else cors_origins }}"
    )
    if content.count(old) != 1:
        msg = f"Expected one CORS origin substitution in {dotenv}, found {content.count(old)}"
        raise ValueError(msg)
    dotenv.write_text(content.replace(old, new), encoding="utf-8")


def apply_profiles(root: Path) -> None:
    """Prepare one staged output tree for the profile selector."""
    if not root.is_dir():
        msg = f"Templatized output directory does not exist: {root}"
        raise ValueError(msg)
    _escape_metadata(root)
    _render_ory_defaults(root)
    _conditionalize_paths(root)
    _conditionalize_grafana_dashboard(root)
    text_suffixes = {".py", ".md", ".rst", ".yaml", ".yml", ".toml", ".example", ".sh"}
    for path in root.rglob("*"):
        rendered_name = re.sub(r"^\{% if .+? %\}(.*)\{% endif %\}$", r"\1", path.name)
        relative_path = path.relative_to(root)
        if (
            path.is_file()
            and relative_path not in {Path("scripts/template_profiles.py"), Path("tests/test_profiles.py")}
            and Path(rendered_name).suffix in text_suffixes
        ):
            _render_markers(path, Path(rendered_name).suffix)


def main() -> int:
    """Run the profile staging pass on the requested output directory."""
    argument_count = 2
    if len(sys.argv) != argument_count:
        print("usage: template_profiles.py TEMPLATIZED_ROOT", file=sys.stderr)
        return 2
    try:
        apply_profiles(Path(sys.argv[1]).resolve())
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print("Applied profile-specific Copier file selection.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
