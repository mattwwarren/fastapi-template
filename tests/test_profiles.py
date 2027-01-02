"""Contract tests for generated application profiles.

Git isolation inventory: this module's autouse ``isolated_git`` fixture masks
developer Git config while it renders the separate committed Copier source.
``tests/conftest.py::isolated_git`` is a separate opt-in fixture used by task
tests. This module does not extract a shared helper. Generated app fixtures live
in ``fastapi_template/tests/conftest.py``: every profile keeps the plain ASGI
``client``; demo profiles keep ``tenant_factory``; integration profiles keep
authenticated clients and user/org seeding; standalone keeps public-context
configuration without auth header injection. Snapshot tests reuse ``read_yaml``,
``keep_env``, ``rendered_files``, and ``offline_setup_tasks``. ``rendered_files``
omits ``.copier-answers.yml`` and ``.env``, so snapshot coverage compares those
bytes separately. The module-local ``isolated_git`` fixture shadows the opt-in
fixture in ``tests/conftest.py``.
Ory preparation checks use ``_ory_prepare_project``,
``_mutate_preparation_input``, and ``_run_ory_prepare`` to distinguish ordinary
preparation from ``--reference`` validation while preserving safe custom private
callback destinations.
"""

from __future__ import annotations

import ast
import base64
import builtins
import copy
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, cast

import pytest
import yaml
from sqlalchemy.engine import make_url

KRATOS_REGISTRATION_ENV_KEY = "KRATOS_REGISTRATION_TOKEN"
PROFILES = ("minimal", "standalone", "external", "ory")
DEMO_PROFILES = {"standalone", "external", "ory"}
INTEGRATION_PROFILES = {"external", "ory"}
COMMAND_ERROR_EXIT_CODE = 2
POSTGRES_SERVICE_PORT = 5432
APPLICATION_SECRET_CONSUMER_COUNT = 2
# The in-cluster URL comes from postgres-secret; this placeholder names no real Service or credentials.
STALE_DATABASE_URL = "postgresql+psycopg://user:pass@db:5432/app"
UPDATE_GUIDANCE_BASH_BLOCK_COUNT = 6
STORAGE_OVERRIDE = "dependency_overrides[get_storage_service]"
STORAGE_OVERRIDE_FIXTURE = "recording_storage"
# These fixtures patch core.storage.get_storage_service, which the route never looks up.
PATCHED_STORAGE_MOCKS = {"mock_s3_storage", "mock_azure_storage", "mock_gcs_storage"}
GuideFunction = ast.FunctionDef | ast.AsyncFunctionDef
DEMO_METRICS = {
    "users_created_total",
    "organizations_created_total",
    "document_upload_size_bytes",
    "database_query_duration_seconds",
}
# Declared in core/metrics.py, but no application code increments it.
UNRECORDED_METRICS = frozenset({"activity_log_entries_created"})
INVALID_METRICS = (
    "documents_uploaded_total",
    "db_query_duration_seconds",
    "http_requests_duration_seconds",
    "users_updated_total",
    *UNRECORDED_METRICS,
)
LEGACY_WARNING_TEXT = (
    "Warning: Selecting standalone for a legacy public demo project can delete "
    "template-managed files and directories such as core/auth.py, api/users.py "
    "and realtime/ if present. Commit or back up your work first. Review the "
    "template before using --trust. Preview all changes and deletions from a "
    "clean working tree. The published copier ref is a replaceable snapshot. "
    "If the previous revision is unavailable or Copier rejects a downgrade, stop "
    "the in-place update. Follow Updating from Template in GETTING-STARTED.md to "
    "run copier recopy in a separate temporary directory using your committed "
    ".copier-answers.yml. Never run forced regeneration in your working project. "
    "Verify the candidate source, revision, project slug and compatible profile "
    "before adopting changes. Stop if the target lacks profiles. Review removals "
    "individually and port only the changes you approve from that candidate. If "
    "your project HEAD changes or the working tree becomes dirty, regenerate and "
    "review the comparison before adopting anything. Use copier update only with "
    "a trusted, versioned source, reachable history and the same pinned target for "
    "preview and application."
)
LEGACY_WARNING_MARKDOWN = (
    "Warning: Selecting standalone for a legacy public demo project can delete "
    "template-managed files and directories such as `core/auth.py`, `api/users.py` "
    "and `realtime/` if present. Commit or back up your work first."
)
# The part of the warning that any guide naming the legacy selection has to carry.
LEGACY_DELETION_RST = (
    "Warning: Selecting standalone for a legacy public demo project can delete "
    "template-managed files and directories such as ``core/auth.py``, ``api/users.py`` "
    "and ``realtime/`` if present. Commit or back up your work first."
)
EXPECTED_BEFORE_UPDATE = (
    "Profiles cannot be changed by an update. Keep the recorded profile. If your "
    "project was generated before profiles existed, select a compatible profile "
    "explicitly with --data profile=NAME. Choose ory if your provider was Ory, "
    "external or ory if you otherwise used authentication or tenant isolation, "
    "or standalone for a legacy public demo project. Create a new minimal project "
    "separately. If you cannot determine the compatible profile, stop and restore "
    "the original answers or generate a separate project. Warning: Selecting "
    "standalone for a legacy public demo project can delete template-managed files "
    "and directories such as core/auth.py, api/users.py and realtime/ if present. "
    "Commit or back up your work first. Review the template before using --trust. "
    "Preview all changes and deletions from a clean working tree. The published "
    "copier ref is a replaceable snapshot. If the previous revision is unavailable "
    "or Copier rejects a downgrade, stop the in-place update. Follow Updating from "
    "Template in GETTING-STARTED.md to run copier recopy in a separate temporary "
    "directory using your committed .copier-answers.yml. Never run forced "
    "regeneration in your working project. Verify the candidate source, revision, "
    "project slug and compatible profile before adopting changes. Stop if the target "
    "lacks profiles. Review removals individually and port only the changes you "
    "approve from that candidate. If your project HEAD changes or the working tree "
    "becomes dirty, regenerate and review the comparison before adopting anything. "
    "Use copier update only with a trusted, versioned source, reachable history and "
    "the same pinned target for preview and application."
)
# Environment names the production guides may use that no settings alias or dotenv.example key declares.
NON_ALIAS_SETTINGS = frozenset({"APP_NAME", "GOOGLE_APPLICATION_CREDENTIALS"})
EXPECTED_SOURCE_GETTING_STARTED_WARNINGS = 2
EXPECTED_ORY_RULE_COUNT = 8
PROTECTED_ORY_RULE_COUNT = 2
GATEWAY_IDENTITY_HEADERS = ("X-User-ID", "X-Email", "X-Name-First", "X-Name-Last", "X-User-Role", "X-Service-ID")
# Splitting the explicit API route group adds one rule; the socket route stays separate.
EXPECTED_CUSTOM_ORY_RULE_COUNT = 9
ORY_CONFIG_DIR_MODE = 0o755
GRAFANA_SERVICE_STATUS_PANEL_ID = 2
GRAFANA_DATABASE_QUERY_PANEL_ID = 13
LEGACY_METADATA = {"project_name": "Test Project", "project_slug": "test_project"}
# dotenv.example exactly as the pre-profile template (9649bfa) rendered it.
PRE_PROFILE_DOTENV = Path(__file__).parent / "fixtures/pre_profile_dotenv.txt"
MISSING_SELECTION_ERROR = "Invalid choice for 'profile': ''"
UNSTAGED = (".git", ".venv", ".cw", ".templatized", "__pycache__", ".*_cache", "_build")
PROFILE_HELP = (
    """Which application profile should Copier generate?
  - minimal: FastAPI and PostgreSQL essentials without demo data, authentication or tenant isolation. """
    """Protect exposed endpoints at the network edge.
  - standalone (default): One shared workspace without sign-in. Everyone has the same MEMBER access to read shared """
    """data and upload documents. Restrict access at the network edge.
  - external: Demo APIs and realtime with an external identity provider. """
    """Tenant isolation is enabled with no anonymous """
    """fallback. Configure authentication middleware and provider trust manually before deployment.
  - ory: The external profile with bundled Ory infrastructure and admin endpoints. """
    """Tenant isolation is enabled with no anonymous fallback. Configure authentication middleware """
    """and gateway trust """
    """manually and block public access to """
    """admin endpoints.
Generating a project does not secure a deployment."""
)
SUMMARY_DETAILS = {
    "minimal": (
        "Application: FastAPI and PostgreSQL essentials without demo tables or APIs.",
        "Access: No authentication or tenant isolation. Protect exposed endpoints at the network edge.",
    ),
    "standalone": (
        "Application: Shared workspace (default) with local storage and activity logging enabled by default.",
        "Access: No sign-in. Everyone shares one MEMBER identity and can read shared data and upload documents. "
        "Other writes are denied. Restrict access at the network edge.",
    ),
    "external": (
        "Application: Demo APIs and realtime with an external identity provider. Ory infrastructure is omitted.",
        "Access: Tenant isolation is enabled with no anonymous fallback. Configure authentication middleware and "
        "provider trust manually before deployment.",
    ),
    "ory": (
        "Application: Demo APIs and realtime with bundled Ory infrastructure and admin endpoints.",
        "Access: Tenant isolation is enabled with no anonymous fallback. Configure authentication middleware and "
        "gateway trust manually before deployment. Block public access to /_admin.",
    ),
}


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent render/update subprocesses from reading developer Git config."""
    git_config = tmp_path / "isolated.gitconfig"
    git_config.write_text(
        "[user]\n\tname = Profile Validation\n\temail = profile-validation@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture(scope="session")
def template_path() -> Path:
    """Return the committed local template built by validate-template CI."""
    value = os.environ.get("TEMPLATE_PATH")
    if not value:
        pytest.fail("TEMPLATE_PATH must point to the committed local Copier source")
    path = Path(value).resolve()
    if not path.is_dir():
        pytest.fail(f"TEMPLATE_PATH is not a directory: {path}")
    return path


def copy_project(
    template_path: Path,
    destination: Path,
    *,
    profile: str | None = None,
    answers: Mapping[str, str] | None = None,
    extra_answers: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Render one profile without running setup tasks or installing packages."""
    project_answers = answers or {}
    copier = shutil.which("copier")
    if copier is None:
        pytest.fail("Copier executable is required for profile contract tests")
    command = [
        copier,
        "copy",
        str(template_path),
        str(destination),
        "--vcs-ref",
        "HEAD",
        "--defaults",
        "--trust",
        "--skip-tasks",
        "--data",
        f"project_name={project_answers.get('project_name', 'Test Project')}",
        "--data",
        f"project_slug={project_answers.get('project_slug', 'test_project')}",
        "--data",
        f"description={project_answers.get('description', 'A FastAPI microservice')}",
    ]
    if profile is not None:
        command.extend(("--data", f"profile={profile}"))
    command.extend(extra_answers)
    return subprocess.run(command, capture_output=True, text=True, check=False)


def assert_copy_succeeded(result: subprocess.CompletedProcess[str], profile: str) -> None:
    """Report Copier's own diagnostic when a supported profile fails to render."""
    assert result.returncode == 0, f"{profile} render failed:\n{result.stdout}\n{result.stderr}"


def read_yaml(path: Path) -> dict[str, object]:
    """Read one rendered YAML mapping."""
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


class LegacyProfileConfig(NamedTuple):
    """Legacy answers and compatible explicit profile choices."""

    auth_enabled: bool
    multi_tenant: bool
    auth_provider: str
    accepted_profiles: tuple[str, ...]
    rejected_profile: str


def _assert_profile_package_files(destination: Path, package: Path, profile: str) -> None:
    """Check profile-specific Python modules and generated tests."""
    core_files = (
        "main.py",
        "api/health.py",
        "api/ping.py",
        "tests/unit/test_app_factory.py",
        "tests/unit/test_main_exception_handlers.py",
        "tests/unit/test_model_base.py",
        "core/metrics.py",
        "db/session.py",
    )
    for relative_path in core_files:
        assert (package / relative_path).is_file()

    demo_files = (
        "api/organizations.py",
        "api/documents.py",
        "api/memberships.py",
        "core/activity_logging.py",
        "core/permissions.py",
        "core/storage.py",
        "core/tenants.py",
        "models/document.py",
        "models/membership.py",
        "models/organization.py",
        "models/shared.py",
        "models/user.py",
        "services/user_service.py",
        "services/identity_service.py",
        "services/membership_service.py",
        "tests/integration/test_memberships.py",
        "tests/integration/test_migrations.py",
        "tests/integration/test_membership_service.py",
        "tests/integration/test_race_conditions.py",
        "tests/integration/test_rbac_permissions.py",
    )
    for relative_path in demo_files:
        assert (package / relative_path).is_file() is (profile in DEMO_PROFILES), relative_path
    assert (package / "tests/integration/test_migration_scaffold.py").is_file() is (profile == "minimal")
    assert (package / "services/single_tenant.py").is_file() is (profile == "standalone")
    assert (package / "services/CLAUDE.md").is_file() is (package / "services/user_service.py").is_file()
    assert (package / "tests/integration/test_public_single_tenant.py").is_file() is (profile == "standalone")

    integration_files = (
        "api/users.py",
        "api/realtime_schemas.py",
        "operator_api.py",
        "core/operator_auth.py",
        "core/auth.py",
        "core/http_client.py",
        "realtime/revocation.py",
        "realtime/server.py",
        "tests/integration/test_auth_security.py",
        "tests/integration/test_users.py",
        "tests/integration/test_private_entrypoints.py",
        "tests/unit/test_exemptions.py",
        "tests/unit/test_auth_unit.py",
    )
    for relative_path in integration_files:
        assert (package / relative_path).is_file() is (profile in INTEGRATION_PROFILES), relative_path

    ory_files = (
        "api/admin.py",
        "machine_api.py",
        "gateway_operator.py",
        "services/gateway_policy.py",
        "services/gateway_provisioning.py",
        "services/kratos_admin.py",
        "tests/fixtures/kratos_identity.json",
        "tests/integration/test_gateway_invariant.py",
        "tests/integration/test_gateway_lifecycle.py",
        "tests/integration/test_gateway_operator.py",
        "tests/integration/test_gateway_policy.py",
        "tests/integration/test_gateway_tenant_isolation.py",
        "tests/integration/test_admin_webhook.py",
        "tests/unit/test_gateway_kratos_admin.py",
        "tests/integration/test_gateway_operator_flows.py",
        "tests/unit/test_gateway_policy.py",
        "tests/unit/test_gateway_revocation.py",
    )
    for relative_path in ory_files:
        assert (package / relative_path).is_file() is (profile == "ory"), relative_path
    assert (destination / "scripts/export-operator-openapi.sh").is_file() is (profile in INTEGRATION_PROFILES)


def _assert_profile_support_files(destination: Path, profile: str) -> None:
    """Check profile-specific migrations, docs and bundled infrastructure."""
    deployment = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    assert ("Separate operator console origin" in deployment) is (profile in INTEGRATION_PROFILES)
    if profile in INTEGRATION_PROFILES:
        for term in (
            "dedicated client",
            "host-only session cookie",
            "private network or an identity-aware proxy",
            "GET /_admin/platform/v1/me` always returns HTTP 403",
        ):
            assert term in deployment, (profile, term)
    revisions = list((destination / "alembic/versions").glob("*.py"))
    assert len(revisions) == (12 if profile in DEMO_PROFILES else 0)
    assert (destination / "docs/TENANT_ISOLATION.md").is_file() is (profile in DEMO_PROFILES)
    assert (destination / "docs/copier_auth_configuration.md").is_file() is (profile in INTEGRATION_PROFILES)
    for guide in ("email_service", "log_archival", "reports"):
        path = destination / f"docs/implementing_{guide}.md"
        assert path.is_file() is (profile in INTEGRATION_PROFILES), guide
    assert (destination / "compose.kratos.yaml").is_file() is (profile == "ory")
    for relative_path in (
        "scripts/prepare-kratos.sh",
        "scripts/ory_flows.py",
        "scripts/ory_policy_flows.py",
        "scripts/ory_gateway_flows.py",
        "scripts/test-kratos.sh",
    ):
        assert (destination / relative_path).is_file() is (profile == "ory"), relative_path

    if profile in INTEGRATION_PROFILES:
        revocation = (destination / "test_project/realtime/revocation.py").read_text(encoding="utf-8")
        server = (destination / "test_project/realtime/server.py").read_text(encoding="utf-8")
        application = (destination / "test_project/main.py").read_text(encoding="utf-8")
        stack_tests = (destination / "test_project/tests/integration/test_realtime_e2e.py").read_text(encoding="utf-8")
        assert "SocketAccessSnapshot" in revocation
        assert "SocketRevocationWatcher" in server
        assert "revocation_watcher.watch(" in server
        assert "revocation_watcher.unwatch(" in server
        users_api = (destination / "test_project/api/users.py").read_text(encoding="utf-8")
        assert '"/me/disable"' in users_api
        assert "app.state.socket_revocation_watcher = realtime_server.get_revocation_watcher(" in application
        assert "watcher.close()" in application
        assert "watcher.close()" in stack_tests
        assert ("GatewayField" in revocation) is (profile == "ory")
        assert ("check_service_access" in server) is (profile == "ory")
        unit_realtime = (destination / "test_project/tests/unit/test_realtime.py").read_text(encoding="utf-8")
        assert "_stub_revocation_watcher" in unit_realtime
        assert "test_direct_token_without_org_keeps_session_without_room" in unit_realtime

    if profile in DEMO_PROFILES:
        organization_model = (destination / "test_project/models/organization.py").read_text(encoding="utf-8")
        organization_api = (destination / "test_project/api/organizations.py").read_text(encoding="utf-8")
        assert "enabled: bool" in organization_model
        assert '"/{organization_id}/disable"' in organization_api
        assert '"/{organization_id}/enable"' in organization_api
        assert "Only an enabled owner can disable it." in organization_api
        assert "Only an enabled owner can restore access." in organization_api

    manifests = (
        "k8s/kratos-config.yaml",
        "k8s/kratos-identity-schema.yaml",
        "k8s/oathkeeper-config.yaml",
        "k8s/oathkeeper-rules.yaml",
        "k8s/postgres-init-configmap.yaml",
    )
    for manifest in manifests:
        assert (destination / manifest).is_file() is (profile == "ory"), manifest


def _assert_profile_dotenv_sections(destination: Path, profile: str) -> None:
    """Check that no section header outlives the settings under it."""
    dotenv = (destination / "dotenv.example").read_text(encoding="utf-8")
    assert ("# Authentication (JWT)" in dotenv) is (profile in INTEGRATION_PROFILES)
    assert ("TRUST_GATEWAY_IDENTITY_HEADERS=false" in dotenv) is (profile in INTEGRATION_PROFILES)
    assert ("# File Uploads" in dotenv) is (profile in DEMO_PROFILES)
    assert ("# Tenant Isolation" in dotenv) is (profile in DEMO_PROFILES)
    # kubectl --from-env-file keeps an inline comment as part of the value.
    inline = [line for line in dotenv.splitlines() if re.match(r"\s*[^#\s][^=]*=.*\s#", line)]
    assert not inline, f"{profile}: dotenv.example: inline comments {inline}"


def _yaml_values(node: object, key: str, location: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], object]]:
    """Find every value a parsed compose or Kubernetes document gives one variable."""
    found: list[tuple[tuple[str, ...], object]] = []
    if isinstance(node, dict):
        if node.get("name") == key:
            found.append((location, node.get("value")))
        for name, value in node.items():
            if name == key:
                found.append((location, value))
            found.extend(_yaml_values(value, key, (*location, str(name))))
    elif isinstance(node, list):
        for item in node:
            found.extend(_yaml_values(item, key, location))
    elif isinstance(node, str) and node.startswith(f"{key}="):
        found.append((location, node.partition("=")[2]))
    return found


def _assert_profile_gateway_trust(destination: Path, profile: str) -> None:
    """Check that only the Ory reference app service opts into gateway identity headers."""
    key = "TRUST_GATEWAY_IDENTITY_HEADERS"
    env_files = {*destination.glob(".env*"), *destination.glob("*.env"), destination / "dotenv.example"}
    for path in env_files:
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.strip().removeprefix("export ").partition("=")
            if separator and name.strip() == key:
                assert value.strip() == "false", f"{path.name}: {line}"

    yaml_files = {*destination.glob("*compose*.y*ml"), *(destination / "k8s").rglob("*.y*ml")}
    enabled = [
        (str(path.relative_to(destination)), location)
        for path in sorted(yaml_files)
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        for location, value in _yaml_values(document, key)
        if str(value).lower() != "false"
    ]
    app_environment = ("compose.kratos.yaml", ("services", "fastapi-template", "environment"))
    assert enabled == ([app_environment] if profile == "ory" else [])
    if profile == "ory":
        compose = read_yaml(destination / "compose.kratos.yaml")
        services = cast(dict[str, object], compose["services"])
        public = cast(dict[str, object], cast(dict[str, object], services["fastapi-template"])["environment"])
        operator = cast(dict[str, object], cast(dict[str, object], services["operator-api"])["environment"])
        machine = cast(dict[str, object], cast(dict[str, object], services["machine-api"])["environment"])
        assert "GATEWAY_POLICY_TOKEN" not in public
        assert "KRATOS_REGISTRATION_TOKEN" not in public
        assert "GATEWAY_POLICY_TOKEN" not in operator
        assert "KRATOS_REGISTRATION_TOKEN" not in operator
        assert "GATEWAY_POLICY_TOKEN" in machine
        assert "KRATOS_REGISTRATION_TOKEN" in machine


def _assert_profile_toctrees(destination: Path, profile: str) -> None:
    """Check that the rendered index lists this profile's guides and no others."""
    index = (destination / "docs/index.rst").read_text(encoding="utf-8")
    listed = [line.strip() for line in index.splitlines() if line.startswith("   ") and not line.startswith("   :")]
    expected = list(TOCTREE_ENTRIES)
    if profile in DEMO_PROFILES:
        expected += DEMO_TOCTREE_ENTRIES
    if profile in INTEGRATION_PROFILES:
        expected += INTEGRATION_TOCTREE_ENTRIES
    assert sorted(listed) == sorted(expected)
    for entry in listed:
        assert list((destination / "docs").glob(f"{entry}.*")), entry


def _assert_profile_architecture(destination: Path, profile: str) -> None:
    """Check that the architecture guide describes only shipped code."""
    guide = (destination / "ARCHITECTURE.md").read_text(encoding="utf-8")
    integration_terms = (
        "CurrentUserDep",
        "CurrentUserFromHeaders",
        "core/auth.py",
        "core/http_client.py",
        "TRUST_GATEWAY_IDENTITY_HEADERS",
        "realtime_schemas",
        "realtime/",
        "Socket.IO",
    )
    for term in integration_terms:
        assert (term in guide) is (profile in INTEGRATION_PROFILES), term
    assert ("api/admin.py" in guide) is (profile == "ory")
    assert ("Redis client" in guide) is (profile in DEMO_PROFILES)
    assert ("Tenant isolation" in guide) is (profile in DEMO_PROFILES)
    assert ("RBAC" in guide) is (profile in DEMO_PROFILES)
    for term in ("CachePiiViolationError", "cache_set", "docs/caching.md", "tests/unit/cache/"):
        assert (term in guide) is (profile in DEMO_PROFILES), term
    _assert_architecture_layers(guide, profile)


def _assert_profile_readme_endpoints(destination: Path, profile: str) -> None:
    """Check that the README lists only the routes this profile serves."""
    readme = (destination / "README.md").read_text(encoding="utf-8")
    assert "- `GET /ping`" in readme
    for route in ("GET /organizations", "POST /memberships"):
        assert (f"- `{route}`" in readme) is (profile in DEMO_PROFILES), route
    assert ("- `GET /users`" in readme) is (profile in INTEGRATION_PROFILES)


def _assert_profile_readme_claims(destination: Path, profile: str) -> None:
    """Check that the README claims only the access model this profile has."""
    readme = " ".join((destination / "README.md").read_text(encoding="utf-8").split())
    assert ("multi-tenant isolation" in readme) is (profile in INTEGRATION_PROFILES)
    assert ("Authentication is intentionally excluded" in readme) is (profile not in INTEGRATION_PROFILES)
    assert ("TRUST_GATEWAY_IDENTITY_HEADERS" in readme) is (profile in INTEGRATION_PROFILES)


def _assert_gateway_identity_header_guidance(destination: Path, profile: str) -> None:
    """Check gateway header trust guidance renders only in integration profiles."""
    integration = profile in INTEGRATION_PROFILES
    for relative_path in (
        "README.md",
        "ARCHITECTURE.md",
        "docs/copier_auth_configuration.md",
        "docs/howto_add_feature.rst",
        "docs/configuration.rst",
        "docs/TENANT_ISOLATION.md",
    ):
        path = destination / relative_path
        if not path.exists():
            assert not integration, relative_path
            continue
        contents = path.read_text(encoding="utf-8")
        normalized = " ".join(contents.split()).lower()
        assert ("trust_gateway_identity_headers" in normalized) is integration, relative_path
        assert ("cannot verify network topology" in normalized) is integration, relative_path


def _assert_offload_guidance(destination: Path, profile: str) -> None:
    """Check that every profile told to keep async endpoints is also told to offload blocking calls."""
    guide = (destination / "CLAUDE.md").read_text(encoding="utf-8")
    assert "to_thread" in guide, f"{profile}: CLAUDE.md: to_thread"


def _assert_minimal_api_sections(destination: Path, profile: str) -> None:
    """Check that API guidance relying on demo code is absent from other profiles."""
    api = (destination / "test_project/api/CLAUDE.md").read_text(encoding="utf-8")
    for term in ("## Error Handling", "decorated endpoint"):
        assert (term in api) is (profile in DEMO_PROFILES), f"{profile}: test_project/api/CLAUDE.md: {term}"


def _assert_tenant_scoped_pagination(destination: Path, profile: str) -> None:
    """Check that the list query example filters by the caller's organization."""
    api = (destination / "test_project/api/CLAUDE.md").read_text(encoding="utf-8")
    term = "col(Document.organization_id) == tenant.organization_id"
    assert (term in api) is (profile in DEMO_PROFILES), f"{profile}: test_project/api/CLAUDE.md: {term}"


def _assert_neutral_constraint(destination: Path, profile: str) -> None:
    """Check that the minimal models guide names no user table."""
    if profile == "minimal":
        models = (destination / "test_project/models/CLAUDE.md").read_text(encoding="utf-8")
        assert "app_user" not in models, f"{profile}: test_project/models/CLAUDE.md: app_user"


def _assert_quickstart_services_step(destination: Path, profile: str) -> None:
    """Check that only profiles shipping services are told to write them."""
    quickstart = (destination / "QUICKSTART.md").read_text(encoding="utf-8")
    term = "test_project/services/"
    assert (term in quickstart) is (profile in DEMO_PROFILES), f"{profile}: QUICKSTART.md: {term}"


def _assert_quickstart_metrics_spacing(destination: Path, profile: str) -> None:
    """Check that the latency note is its own paragraph, with a single blank line before it."""
    quickstart = (destination / "QUICKSTART.md").read_text(encoding="utf-8")
    blank_lines = re.search(r"\n(\n*)HTTP request latency", quickstart)
    assert blank_lines, f"{profile}: QUICKSTART.md: HTTP request latency"
    assert len(blank_lines[1]) == 1, f"{profile}: QUICKSTART.md: {len(blank_lines[1])} blank lines before latency"


def _assert_middleware_steps(destination: Path, profile: str) -> None:
    """Check that every place a guide enables the middleware names both, in order."""
    order = "`TenantIsolationMiddleware` call above the `AuthMiddleware` call"
    integration = profile in INTEGRATION_PROFILES
    for name, places in (("docs/PRODUCTION_CHECKLIST.md", 1), ("QUICKSTART.md", 2), ("CONFIGURATION-GUIDE.md", 2)):
        guide = " ".join((destination / name).read_text(encoding="utf-8").split())
        found = guide.count(order)
        assert found == (places if integration else 0), f"{profile}: {name}: middleware order stated {found} times"
        assert "provider middleware" not in guide.lower(), f"{profile}: {name}: unnamed provider middleware"


def _assert_gateway_validation_paths(destination: Path, profile: str) -> None:
    """Check that Ory guidance separates gateway validation from direct provider validation."""
    for name in ("docs/PRODUCTION_CHECKLIST.md", "QUICKSTART.md", "CONFIGURATION-GUIDE.md"):
        guide = " ".join((destination / name).read_text(encoding="utf-8").split())
        for term in ("two validation paths", "verify_gateway_token", "Leave `AUTH_PROVIDER_TYPE=none`"):
            assert (term in guide) is (profile == "ory"), f"{profile}: {name}: {term}"


def _assert_schema_and_test_claims(destination: Path, profile: str) -> None:
    """Claim the updated_at trigger only where it ships; every profile ships security tests."""
    demo = profile in DEMO_PROFILES
    claims = (
        ("test_project/models/CLAUDE.md", "`updated_at` trigger advances the value", demo),
        ("test_project/models/CLAUDE.md", "no `updated_at` trigger", not demo),
        ("README.md", "maintained by a Postgres trigger", demo),
        ("README.md", "DB-managed `updated_at`", demo),
        ("README.md", "no `updated_at` trigger", not demo),
        ("ARCHITECTURE.md", "`updated_at` is maintained by a Postgres trigger", demo),
        ("ARCHITECTURE.md", "no `updated_at` trigger", not demo),
        ("docs/decision_log.rst", "handled by Postgres triggers", demo),
        ("docs/PRODUCTION_CHECKLIST.md", '-k "security or sql_injection or xss or auth"', True),
    )
    wrong = [
        f"{profile}: {name}: {term!r} expected={expected}"
        for name, term, expected in claims
        if (term in " ".join((destination / name).read_text(encoding="utf-8").split())) is not expected
    ]
    assert not wrong, "\n".join(wrong)


def _assert_configuration_reference(destination: Path, profile: str) -> None:
    """Check the Sphinx configuration reference against what the profile ships."""
    text = " ".join((destination / "docs/configuration.rst").read_text(encoding="utf-8").split())
    where = f"{profile}: docs/configuration.rst"
    assert LEGACY_DELETION_RST in text, f"{where}: legacy selection warning"
    for term in ("Updating from Template", "<../GETTING-STARTED.md#updating-from-template>"):
        assert term in text, f"{where}: {term}"
    # Only the integration profiles ship provider sign-in and a gateway token verifier.
    for term in (
        "Authentication Settings",
        "OATHKEEPER_JWKS_URL",
        "OATHKEEPER_ISSUER",
        "OATHKEEPER_AUDIENCE",
        "gateway JWT verification",
    ):
        assert (term in text) is (profile in INTEGRATION_PROFILES), f"{where}: {term}"


def _assert_snapshot_guidance(text: str, where: str) -> None:
    """Keep isolated snapshot review, pinning, and stale-baseline checks rendered."""
    normalized = " ".join(text.split())
    for term in (
        "git ls-remote --exit-code",
        "template_sha",
        "fetched_sha",
        'archive "$tree" | tar -x -C "$preview/current"',
        'copier recopy --trust --skip-tasks --force --vcs-ref "$template_sha"',
        "git diff --no-index --no-renames --name-status",
        "reviewed_head",
        "git status --porcelain --untracked-files=all",
        "same pinned tag or commit",
    ):
        assert term in normalized, f"{where}: missing snapshot recovery detail {term}"
    _assert_update_commands_pinned(text, where)


def _copier_update_commands(text: str) -> list[str]:
    """Collect every runnable ``copier update`` from Markdown or reStructuredText."""
    joined = re.sub(r"\\\n[ \t]*", " ", text)
    fences = re.findall(r"(?ms)^[ \t]*```[\w-]*\n(.*?)^[ \t]*```", joined)
    lines = [line for fence in fences for line in fence.splitlines()]
    lines += [line for line in joined.splitlines() if line.startswith("   ")]
    commands = [
        match.group(0)
        for line in lines
        if not line.lstrip().startswith("#")
        for match in re.finditer(r"copier\s+update\b[^`]*", line)
    ]
    # Inline code that carries flags is a command too; a bare name is prose.
    commands += re.findall(r"`(copier\s+update\s+-[^`]*)`", joined)
    return commands


def _assert_update_commands_pinned(text: str, where: str) -> None:
    """Reject an update that names the moving published ref or names no ref."""
    for command in _copier_update_commands(text):
        ref = re.search(r"--vcs-ref[= ]+(\S+)", command)
        value = ref.group(1).strip("\"'") if ref else "copier"
        assert value != "copier", f"{where}: unpinned update against the published ref: {command}"


def _assert_update_guides_pinned(root: Path, where: str) -> None:
    """Check every guide that can tell a user to update."""
    for name in ("GETTING-STARTED.md", "README.md", "INSTANCES.md", "docs/configuration.rst"):
        if (root / name).is_file():
            _assert_update_commands_pinned((root / name).read_text(encoding="utf-8"), f"{where} {name}")


def _assert_profile_ory_documentation(destination: Path, profile: str, expected: bool) -> None:
    """Check conditional Ory files and references in generated documentation."""
    settings = (destination / "test_project/core/config.py").read_text(encoding="utf-8")
    assert ("KRATOS_REGISTRATION_TOKEN" in settings) is expected, profile
    assert (destination / "test_project/api/admin.py").is_file() is expected, profile
    assert (destination / "test_project/tests/integration/test_admin_webhook.py").is_file() is expected
    for name in (
        "dotenv.example",
        "README.md",
        "QUICKSTART.md",
        "CONFIGURATION-GUIDE.md",
        "docs/configuration.rst",
        "docs/PRODUCTION_CHECKLIST.md",
        "docs/api.rst",
        "docs/DEPLOYMENT.md",
        "ARCHITECTURE.md",
    ):
        text = (destination / name).read_text(encoding="utf-8")
        assert ("KRATOS_REGISTRATION_TOKEN" in text) is expected, f"{profile}: {name}"


def _assert_profile_documentation(destination: Path, profile: str) -> None:
    """Check conditional package references and retained rendered guidance."""
    _assert_profile_ory_documentation(destination, profile, profile == "ory")

    api = (destination / "test_project/api/CLAUDE.md").read_text(encoding="utf-8")
    core = (destination / "test_project/core/CLAUDE.md").read_text(encoding="utf-8")
    models = (destination / "test_project/models/CLAUDE.md").read_text(encoding="utf-8")
    root = (destination / "CLAUDE.md").read_text(encoding="utf-8")
    getting_started = (destination / "GETTING-STARTED.md").read_text(encoding="utf-8")
    project_tree = getting_started.split("## Project Structure", 1)[1].split("## Key Patterns", 1)[0]
    user_example = getting_started.split("## Key Patterns", 1)[1]

    assert "health.router" in api, f"{profile}: test_project/api/CLAUDE.md: health.router"
    assert "SessionDep" in api, f"{profile}: test_project/api/CLAUDE.md: SessionDep"
    assert "config.py" in core, f"{profile}: test_project/core/CLAUDE.md: config.py"
    assert 'environment: str = "local"' in core, f"{profile}: test_project/core/CLAUDE.md: environment default"
    assert 'env_file_encoding="utf-8"' in core, f"{profile}: test_project/core/CLAUDE.md: env file encoding"
    assert "TimestampedTable" in models, f"{profile}: test_project/models/CLAUDE.md: TimestampedTable"

    conditional_terms = (
        ("test_project/api/CLAUDE.md", api, "TenantDep", profile in DEMO_PROFILES),
        ("test_project/api/CLAUDE.md", api, "ParamsDep", profile in DEMO_PROFILES),
        ("test_project/api/CLAUDE.md", api, "services/CLAUDE.md", profile in DEMO_PROFILES),
        ("test_project/api/CLAUDE.md", api, "CurrentUserFromHeaders", profile in INTEGRATION_PROFILES),
        ("test_project/api/CLAUDE.md", api, "list_users_endpoint", profile in INTEGRATION_PROFILES),
        ("test_project/api/CLAUDE.md", api, "UserRead", profile in INTEGRATION_PROFILES),
        ("test_project/api/CLAUDE.md", api, "users.router", profile in INTEGRATION_PROFILES),
        ("test_project/core/CLAUDE.md", core, "tenants.py", profile in DEMO_PROFILES),
        ("test_project/core/CLAUDE.md", core, "permissions.py", profile in DEMO_PROFILES),
        ("test_project/core/CLAUDE.md", core, "auth.py", profile in INTEGRATION_PROFILES),
        ("test_project/models/CLAUDE.md", models, "class User(", profile in DEMO_PROFILES),
        ("test_project/models/CLAUDE.md", models, "shared.py", profile in DEMO_PROFILES),
        (
            "test_project/models/CLAUDE.md",
            models,
            "tests/integration/test_timestamp_triggers.py",
            profile in DEMO_PROFILES,
        ),
        ("CLAUDE.md", root, "core/storage_providers.py", profile in DEMO_PROFILES),
        (
            "GETTING-STARTED.md tree",
            project_tree,
            "users.py          # User endpoints",
            profile in INTEGRATION_PROFILES,
        ),
        (
            "GETTING-STARTED.md tree",
            project_tree,
            "auth.py           # Authentication",
            profile in INTEGRATION_PROFILES,
        ),
        ("GETTING-STARTED.md tree", project_tree, "user_service.py", profile in DEMO_PROFILES),
        ("GETTING-STARTED.md user example", user_example, "api/users.py", profile in INTEGRATION_PROFILES),
    )
    for name, text, term, expected in conditional_terms:
        assert (term in text) is expected, f"{profile}: {name}: {term}"

    package_links = re.findall(r"\]\((test_project/[^)#]+)(?:#[^)]*)?\)", root)
    if profile in DEMO_PROFILES:
        assert package_links, f"{profile}: CLAUDE.md: no package links"
    missing_links = [link for link in package_links if not (destination / link).is_file()]
    assert not missing_links, f"{profile}: CLAUDE.md: links to missing files {missing_links}"

    _assert_template_update_guidance(getting_started, profile)
    _assert_update_guides_pinned(destination, profile)
    assert "debug: bool = False" not in getting_started, f"{profile}: GETTING-STARTED.md: debug: bool = False"
    _assert_project_tree(destination / "test_project", profile, project_tree)
    _assert_guide_example_names(destination / "test_project", profile)
    _assert_offload_guidance(destination, profile)
    _assert_minimal_api_sections(destination, profile)
    _assert_tenant_scoped_pagination(destination, profile)
    _assert_neutral_constraint(destination, profile)
    _assert_quickstart_services_step(destination, profile)
    _assert_quickstart_metrics_spacing(destination, profile)
    _assert_middleware_steps(destination, profile)
    _assert_gateway_validation_paths(destination, profile)
    _assert_socketio_mentions(destination, profile)
    _assert_deployment_settings(destination, profile)
    _assert_testing_guide(destination, profile)
    _assert_services_references(destination, profile)
    _assert_shipped_test_claims(destination, profile)
    _assert_alert_rules(destination, profile)
    _assert_deployment_metrics(destination, profile)
    _assert_provider_auth_guides(destination, profile)
    _assert_absent_code_guidance(destination, profile)
    _assert_guide_file_references(destination, profile)
    rendered_docs = (
        "TESTING_GUIDE.md",
        "CLAUDE.md",
        "GETTING-STARTED.md",
        "QUICKSTART.md",
        "CONFIGURATION-GUIDE.md",
        "docs/PRODUCTION_CHECKLIST.md",
        "docs/alerting_rules.md",
        "docs/metrics.rst",
        "docs/resilience_patterns.md",
        "docs/DEPLOYMENT.md",
        "test_project/api/CLAUDE.md",
        "test_project/core/CLAUDE.md",
        "test_project/models/CLAUDE.md",
    )
    for name in rendered_docs:
        text = (destination / name).read_text(encoding="utf-8")
        assert "COPIER:PROFILE-" not in text, f"{profile}: {name}: leaked profile marker"
        empty = _empty_headings(text)
        assert not empty, f"{profile}: {name}: empty conditional headings {empty}"


def _assert_template_update_guidance(getting_started: str, profile: str) -> None:
    """Keep the generated project update section safe and complete."""
    update_section = getting_started.split("## Updating from Template", 1)[1].split("## Project Structure", 1)[0]
    assert LEGACY_WARNING_MARKDOWN in " ".join(update_section.split()), (
        f"{profile}: GETTING-STARTED.md: legacy update warning"
    )
    _assert_snapshot_guidance(update_section, f"{profile}: GETTING-STARTED.md")
    for term in ("Existing profiles cannot be changed in place", "no recorded profile"):
        assert term in update_section, f"{profile}: GETTING-STARTED.md: {term}"


def _assert_socketio_mentions(destination: Path, profile: str) -> None:
    """Check that only profiles with realtime code are told about Socket.IO."""
    integration = profile in INTEGRATION_PROFILES
    configured = ("README.md", "GETTING-STARTED.md", "CONFIGURATION-GUIDE.md")
    for name in (*configured, "docs/caching.md", "docs/TENANT_ISOLATION.md"):
        path = destination / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert ("Socket.IO" in text) is integration, f"{profile}: {name}: Socket.IO"
        if name in configured:
            found = "SOCKETIO_CORS_ORIGINS" in text
            assert found is integration, f"{profile}: {name}: SOCKETIO_CORS_ORIGINS"


def _assert_deployment_settings(destination: Path, profile: str) -> None:
    """Check that the deployment guide only asks for settings this profile reads."""
    guide = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    for term, expected in (
        ("JWT_PUBLIC_KEY", profile in INTEGRATION_PROFILES),
        ("AUTH_PROVIDER_URL", profile in INTEGRATION_PROFILES),
        ("STORAGE_", profile in DEMO_PROFILES),
    ):
        assert (term in guide) is expected, f"{profile}: docs/DEPLOYMENT.md: {term}"
    for fence in re.findall(r"(?ms)^```bash\n(.*?)^```", guide):
        broken = re.search(r"\\\n[ \t]*(?:#|<!--|\n|\Z)", fence)
        assert not broken, f"{profile}: docs/DEPLOYMENT.md: broken line continuation in {fence[:60]!r}"
    kubernetes = guide.split("## Kubernetes Deployment", 1)[1].split("## Manual Deployment", 1)[0]
    assert STALE_DATABASE_URL not in kubernetes, f"{profile}: placeholder database URL in the in-cluster path"
    namespace_match = re.search(r"(?m)^kubectl create namespace (\S+)$", kubernetes)
    assert namespace_match is not None, f"{profile}: namespace creation command"
    namespace = namespace_match.group(1)
    application_secret = f"{namespace}-secrets"
    namespace_index = namespace_match.start()
    generator_index = kubernetes.index(f"./scripts/ensure-db-secret.sh {namespace}")
    application_secret_index = kubernetes.index(f"kubectl create secret generic {application_secret}")
    assert namespace_index < generator_index < application_secret_index, f"{profile}: Secret preparation order"
    assert kubernetes.count(f"./scripts/ensure-db-secret.sh {namespace}") == 1, (
        f"{profile}: duplicate database Secret generation"
    )
    external = kubernetes.split("#### External database", 1)[1].split("\n```\n", 1)[0]
    assert f"kubectl create secret generic {application_secret} \\\n  --from-env-file=.env.prod" in external, (
        f"{profile}: external database has no application Secret command"
    )
    assert f"kubectl create namespace {namespace}" in external, f"{profile}: external database namespace"
    service = read_yaml(destination / "k8s/postgres-service.yaml")
    service_metadata = cast(dict[str, object], service["metadata"])
    service_spec = cast(dict[str, object], service["spec"])
    assert service_metadata["name"] == "postgres", f"{profile}: PostgreSQL Service name"
    ports = cast(list[dict[str, object]], service_spec["ports"])
    assert any(port["port"] == POSTGRES_SERVICE_PORT for port in ports), f"{profile}: PostgreSQL Service port"
    _assert_database_secret_handoff(destination, profile, kubernetes, namespace)
    assert guide.count(f"name: {application_secret}") >= APPLICATION_SECRET_CONSUMER_COUNT, (
        f"{profile}: application deployment and migration Job do not share the Secret"
    )
    assert f"--env-from=secret/{application_secret}" in kubernetes, (
        f"{profile}: migration command does not use application Secret"
    )
    _assert_kubernetes_jwt_key(destination, profile)


def _assert_database_secret_handoff(destination: Path, profile: str, kubernetes: str, namespace: str) -> None:
    """Run the documented helper against a stub cluster holding the script's Secret."""
    generator = (destination / "scripts/ensure-db-secret.sh").read_text(encoding="utf-8")
    name_match = re.search(r'(?m)^SECRET_NAME="([^"]+)"$', generator)
    assert name_match is not None, f"{profile}: ensure-db-secret.sh Secret name"
    keys = re.findall(r"--from-literal=(\w+)=", generator)
    assert sorted(keys) == ["POSTGRES_DB", "POSTGRES_PASSWORD", "POSTGRES_USER"], f"{profile}: Secret keys {keys}"
    values = {"POSTGRES_USER": "db@user", "POSTGRES_PASSWORD": "p@:/#w", "POSTGRES_DB": "app db"}
    block = next(
        fence
        for fence in re.findall(r"(?ms)^```bash\n(.*?)^```", kubernetes)
        if f"python3 - {namespace} .env.prod" in fence
    )
    bash = shutil.which("bash")
    assert bash is not None

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        scratch = root / "scratch"
        scratch.mkdir()
        (root / ".env.prod").write_text("LOG_LEVEL=info\nDATABASE_URL=first\nDATABASE_URL =second\n", encoding="utf-8")
        encoded = {key: base64.b64encode(values[key].encode()).decode() for key in keys}
        (root / "secret.json").write_text(json.dumps({"data": encoded}), encoding="utf-8")
        stub = root / "kubectl"
        stub.write_text(
            f"""#!{sys.executable}
import pathlib, sys
root = pathlib.Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ["get", "secret"]:
    expected = [{name_match.group(1)!r}, "--namespace", {namespace!r}, "--output=json"]
    if (root / "fail-get").exists() or args[2:] != expected:
        sys.exit(1)
    print((root / "secret.json").read_text())
else:
    source = next(a.partition("=")[2] for a in args if a.startswith("--from-env-file="))
    (root / "created.env").write_text(pathlib.Path(source).read_text())
    (root / "created.args").write_text(" ".join(a for a in args if not a.startswith("--from-env-file=")))
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = {**os.environ, "PATH": f"{root}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(scratch)}

        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run([bash, "-c", block], cwd=root, env=env, capture_output=True, text=True, check=False)

        result = run()
        assert result.returncode == 0, f"{profile}: {result.stderr}"
        # kubectl --from-env-file takes the rest of the line literally, so the space needs no quoting.
        database_url = f"postgresql+psycopg://db%40user:p%40%3A%2F%23w@postgres:{POSTGRES_SERVICE_PORT}/app db"
        assert (root / "created.env").read_text(encoding="utf-8") == (
            f"LOG_LEVEL=info\nDATABASE_URL={database_url}\n"
        ), f"{profile}: application Secret input"
        # SQLAlchemy percent-decodes the user and password, not the database name.
        parsed = make_url(database_url)
        assert {
            "POSTGRES_USER": parsed.username,
            "POSTGRES_PASSWORD": parsed.password,
            "POSTGRES_DB": parsed.database,
        } == values, f"{profile}: application reads other credentials than the Secret holds"
        assert (root / "created.args").read_text(encoding="utf-8") == (
            f"create secret generic {namespace}-secrets --namespace {namespace}"
        ), f"{profile}: application Secret command"
        assert values["POSTGRES_PASSWORD"] not in result.stdout + result.stderr, f"{profile}: password printed"
        assert not list(scratch.iterdir()), f"{profile}: plaintext file left behind"

        (root / "created.env").unlink()
        valid_secret = (root / "secret.json").read_text(encoding="utf-8")
        unusable = {**encoded, "POSTGRES_DB": base64.b64encode(b"app?db").decode()}
        (root / "secret.json").write_text(json.dumps({"data": unusable}), encoding="utf-8")
        rejected = run()
        assert rejected.returncode != 0, f"{profile}: database name with '?' accepted"
        assert "POSTGRES_DB" in rejected.stderr, f"{profile}: unclear rejection: {rejected.stderr}"
        assert not (root / "created.env").exists(), f"{profile}: Secret created for an unusable database name"
        assert not list(scratch.iterdir()), f"{profile}: plaintext file left behind after rejection"
        (root / "secret.json").write_text(valid_secret, encoding="utf-8")

        (root / "fail-get").touch()
        assert run().returncode != 0, f"{profile}: helper failure ignored"
        assert not (root / "created.env").exists(), f"{profile}: Secret created after the helper failed"
        assert not list(scratch.iterdir()), f"{profile}: plaintext file left behind after failure"


def _assert_kubernetes_jwt_key(destination: Path, profile: str) -> None:
    """Check that the key reaches the pod from a PEM file, in a command kubectl accepts."""
    where = f"{profile}: docs/DEPLOYMENT.md"
    guide = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    if profile not in INTEGRATION_PROFILES:
        assert not re.search(r"name: \S+-jwt\b", guide), f"{where}: loads a JWT secret"
        return
    section = guide.split("## Kubernetes Deployment", 1)[1].split("## Manual Deployment", 1)[0]
    commands = re.sub(r"\\\n\s*", " ", section).splitlines()
    (keyed,) = [line for line in commands if "--from-file=JWT_PUBLIC_KEY=" in line]
    # kubectl rejects --from-env-file together with --from-file or --from-literal.
    assert "--from-env-file" not in keyed, f"{where}: {keyed}"
    secret = keyed.split("create secret generic ", 1)[1].split()[0]
    assert f"name: {secret}\n" in section, f"{where}: deployment does not load {secret}"
    # JWT_PUBLIC_KEY is optional, so a project without the PEM file must still start.
    assert re.search(rf"name: {secret}\n\s+optional: true\n", section), f"{where}: {secret} is required"
    assert "--from-literal=JWT_PUBLIC_KEY" not in section, f"{where}: inline PEM"
    assert "literally" in section, f"{where}: env file quoting"


def _assert_upload_examples_await(destination: Path, profile: str) -> None:
    """Check that the testing guide's examples compile and await every client request."""
    if profile == "minimal":
        assert not (destination / "docs/testing_external_services.md").exists(), (
            f"{profile}: external-services guide should not be rendered"
        )
        return
    where = f"{profile}: docs/testing_external_services.md"
    guide = (destination / "docs/testing_external_services.md").read_text(encoding="utf-8")
    fences = re.findall(r"(?ms)^```python\n(.*?)^```", guide)
    assert fences, f"{where}: no python examples"
    document_uploads = 0
    for fence in fences:
        # compile rejects await outside an async function; ast.parse accepts it.
        module = compile(fence, where, "exec", ast.PyCF_ONLY_AST)
        compile(fence, where, "exec")
        for function in ast.walk(module):
            if isinstance(function, ast.AsyncFunctionDef) and function.name.startswith("test_"):
                marks = [ast.unparse(mark) for mark in function.decorator_list]
                assert "pytest.mark.asyncio" in marks, f"{where}: {function.name} has no asyncio mark"
        _assert_async_requests_are_awaited(module, where)
        document_uploads += sum(
            _assert_document_upload_call(node, where) for node in ast.walk(module) if isinstance(node, ast.Call)
        )
    assert document_uploads, f"{where}: no POST /documents upload example"
    _assert_download_examples_select_provider(fences, where)
    _assert_upload_examples_install_storage_override(fences, where)
    _assert_failure_examples_match_api(guide, profile, where)
    assert "/documents/upload" not in guide, f"{where}: obsolete document upload route"
    assert "/files/upload" not in guide, f"{where}: obsolete file upload route"


def _assert_download_examples_select_provider(fences: list[str], where: str) -> None:
    """A redirect is only real once the example selects a cloud provider itself."""
    redirects = 0
    for fence in fences:
        for function in ast.parse(fence).body:
            if not isinstance(function, ast.AsyncFunctionDef):
                continue
            body = ast.unparse(function)
            if "status_code == 302" not in body:
                continue
            redirects += 1
            assert "settings.storage_provider" in body, (
                f"{where}: {function.name} expects a redirect without settings.storage_provider"
            )
            downloads = [
                node.lineno
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
                and any(ast.unparse(keyword) == "follow_redirects=False" for keyword in node.keywords)
            ]
            assert downloads, f"{where}: {function.name} follows the redirect"
            assert _installs_storage_override_before(function, min(downloads)), (
                f"{where}: {function.name} expects a redirect without installing {STORAGE_OVERRIDE}"
            )
    assert redirects, f"{where}: no cloud redirect download example"


def _storage_override_installs(function: GuideFunction) -> list[int]:
    """Return the lines that assign a double's factory to the storage override.

    Reading the override with ``.get`` or restoring a saved one in ``finally``
    mentions the same subscript without routing the API anywhere.
    """
    return [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Lambda)
        and any(ast.unparse(target).endswith(STORAGE_OVERRIDE) for target in node.targets)
    ]


def _installs_storage_override_before(function: GuideFunction, line: int) -> bool:
    """An install after the request leaves that request on the real storage service."""
    return any(installed < line for installed in _storage_override_installs(function))


def _guide_functions(fences: list[str]) -> list[GuideFunction]:
    """Return every top-level function the guide's Python examples define."""
    return [
        node
        for fence in fences
        for node in ast.parse(fence).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _argument_names(function: GuideFunction) -> set[str]:
    return {argument.arg for argument in function.args.args}


def _is_fixture(function: GuideFunction) -> bool:
    return any(ast.unparse(mark).startswith("pytest.fixture") for mark in function.decorator_list)


def _is_storage_double(name: str) -> bool:
    return "storage" in name and name != "get_storage_service"


def _fixtures_built_on(fixtures: list[GuideFunction], names: set[str]) -> set[str]:
    """Add the fixtures that request any of the names, directly or through another fixture."""
    built = set(names)
    while True:
        dependents = {fixture.name for fixture in fixtures if built & _argument_names(fixture)} - built
        if not dependents:
            return built
        built |= dependents


def _assert_upload_examples_install_storage_override(fences: list[str], where: str) -> None:
    """An upload example that inspects a storage double must route the API to it.

    The documents route binds ``get_storage_service`` when it is imported, so a
    double only receives the upload through ``app.dependency_overrides``.
    """
    functions = _guide_functions(fences)
    fixtures = [function for function in functions if _is_fixture(function)]
    installers = _fixtures_built_on(
        fixtures,
        {fixture.name for fixture in fixtures if _storage_override_installs(fixture)},
    )
    assert STORAGE_OVERRIDE_FIXTURE in installers, f"{where}: {STORAGE_OVERRIDE_FIXTURE} does not install the override"
    storage_fixtures = _fixtures_built_on(
        fixtures,
        {
            name
            for fixture in fixtures
            for name in _argument_names(fixture) | {fixture.name}
            if _is_storage_double(name)
        },
    )
    checked = 0
    for function in functions:
        calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
        uploads = [call.lineno for call in calls if _assert_document_upload_call(call, where)]
        if not uploads:
            continue
        arguments = _argument_names(function)
        names = arguments | {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        patched = sorted(names & PATCHED_STORAGE_MOCKS)
        assert not patched, f"{where}: {function.name} uploads with {patched}, which the route never calls"
        doubles = {name for name in names if _is_storage_double(name)} | (names & storage_fixtures)
        if not doubles:
            continue
        installed = _installs_storage_override_before(function, min(uploads)) or bool(arguments & installers)
        assert installed, f"{where}: {function.name} uploads without installing {sorted(doubles)}"
        checked += 1
    assert checked, f"{where}: no upload example inspects a storage double"


def _assert_failure_examples_match_api(guide: str, profile: str, where: str) -> None:
    """Keep the cross-tenant example on the API's real status and two tenants."""
    if profile == "standalone":
        fixture = guide.split("def failing_s3_storage(app):", 1)[1].split("\n```", 1)[0]
        assert "dependency_overrides[get_storage_service] = lambda: storage" in fixture, (
            f"{where}: failing storage mock is never installed"
        )
    if profile not in INTEGRATION_PROFILES:
        return
    example = guide.split("async def test_cross_tenant_storage_access", 1)[1].split("\n```", 1)[0]
    for term in (
        "upload_response.status_code == 201",
        "response.status_code == 404",
        "X-User-ID",
        "X-Selected-Org",
        "acting_as(org_a_with_user_a)",
        "acting_as(org_b_with_user_b)",
    ):
        assert term in example, f"{where}: cross-tenant example missing {term}"


def _assert_async_requests_are_awaited(module: ast.AST, where: str) -> None:
    """Require example client calls to be awaited or returned by their helper."""
    awaited = {id(node.value) for node in ast.walk(module) if isinstance(node, ast.Await)}
    returned = {id(node.value) for node in ast.walk(module) if isinstance(node, ast.Return)}
    request_pattern = r"(client\.(get|post|delete)|authenticated_s3_client)\("
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and re.match(request_pattern, ast.unparse(node)):
            assert id(node) in awaited | returned, f"{where}: not awaited: {ast.unparse(node)}"


def _assert_document_upload_call(node: ast.Call, where: str) -> bool:
    """Validate a concrete upload route and return whether it targets documents."""
    call_name = ast.unparse(node.func)
    route_index = {"client.post": 0, "authenticated_s3_client": 1}.get(call_name)
    if route_index is None or len(node.args) <= route_index:
        return False
    route_node = node.args[route_index]
    if not isinstance(route_node, ast.Constant) or not isinstance(route_node.value, str):
        return False
    route = route_node.value
    assert route != "/documents/upload", f"{where}: obsolete document upload route"
    assert route != "/files/upload", f"{where}: obsolete file upload route"
    assert not route.startswith("/files"), f"{where}: invalid document upload route {route}"
    assert not (route.startswith("/documents/") and "upload" in route), (
        f"{where}: invalid document upload route {route}"
    )
    if route != "/documents":
        return False
    files = next((keyword.value for keyword in node.keywords if keyword.arg == "files"), None)
    if isinstance(files, ast.Dict) and files.keys:
        has_file_field = any(isinstance(key, ast.Constant) and key.value == "file" for key in files.keys)
        assert has_file_field, f"{where}: multipart field must be file: {ast.unparse(node)}"
    return True


def _assert_testing_guide(destination: Path, profile: str) -> None:
    """Check that the testing guide names only tests, routes and models this profile ships."""
    guide = (destination / "TESTING_GUIDE.md").read_text(encoding="utf-8")
    where = f"{profile}: TESTING_GUIDE.md"
    test_files = list((destination / "test_project/tests").rglob("test_*.py"))
    missing = sorted(set(re.findall(r"\btest_\w+\.py\b", guide)) - {path.name for path in test_files})
    assert not missing, f"{where}: test files not in the project {missing}"
    assert "test_health.py" in guide, f"{where}: test_health.py"
    tests = "".join(path.read_text(encoding="utf-8") for path in test_files)
    unknown = sorted(name for name in re.findall(r"`(Test[A-Z]\w+)`", guide) if f"class {name}" not in tests)
    assert not unknown, f"{where}: test classes not in the project {unknown}"
    for term, shipped in (
        ("/users", profile in INTEGRATION_PROFILES),
        ("/organizations", profile in DEMO_PROFILES),
        ("/memberships", profile in DEMO_PROFILES),
        ("select(User)", profile in DEMO_PROFILES),
        ("test_read_organization", profile in DEMO_PROFILES),
    ):
        assert shipped or term not in guide, f"{where}: {term}"


def _assert_services_references(destination: Path, profile: str) -> None:
    """Check that only profiles shipping services are pointed at them."""
    for name in (
        "README.md",
        "ARCHITECTURE.md",
        "AGENTS.md",
        "docs/architecture.rst",
        "docs/conventions.rst",
        "docs/howto_add_feature.rst",
    ):
        found = re.search(r"(?<![\w-])services/", (destination / name).read_text(encoding="utf-8"))
        assert bool(found) is (profile in DEMO_PROFILES), f"{profile}: {name}: services/"


def _assert_shipped_test_claims(destination: Path, profile: str) -> None:
    """Check that the architecture and how-to guides claim only checks this profile ships."""
    demo = profile in DEMO_PROFILES
    guide = (destination / "ARCHITECTURE.md").read_text(encoding="utf-8")
    for term in ("log_activity_decorator", "test_migrations.py", "pytest-alembic` guards"):
        assert (term in guide) is demo, f"{profile}: ARCHITECTURE.md: {term}"
    named = set(re.findall(r"test_project/tests/[\w/]+\.py", guide))
    missing = sorted(name for name in named if not (destination / name).is_file())
    assert not missing, f"{profile}: ARCHITECTURE.md: test files not in the project {missing}"
    howto = (destination / "docs/howto_add_feature.rst").read_text(encoding="utf-8")
    assert ("pytest-alembic drift" in howto) is demo, f"{profile}: docs/howto_add_feature.rst: pytest-alembic drift"
    for name in ("README.md", "docs/decision_log.rst", "docs/troubleshooting.rst"):
        text = (destination / name).read_text(encoding="utf-8")
        drift = re.search(r"drift detection|schema drift|pytest-alembic", text)
        assert bool(drift) is demo, f"{profile}: {name}: migration drift checks"
    readme = (destination / "README.md").read_text(encoding="utf-8")
    assert "pytest-docker" in readme, f"{profile}: README.md: pytest-docker"
    assert ("List endpoints use" in readme) is demo, f"{profile}: README.md: list endpoints"


def _assert_deployment_metrics(destination: Path, profile: str) -> None:
    """Check that the deployment guide names and greps only registered metrics."""
    guide = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    section = guide.split("### Prometheus Metrics", 1)[1].split("### Log Aggregation", 1)[0]
    declared = _declared_metrics(destination / "test_project")
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", section))
    assert named == declared - UNRECORDED_METRICS, f"{profile}: docs/DEPLOYMENT.md: metrics {sorted(named)}"
    for term in ("/metrics", "OpenTelemetry"):
        assert term in section, f"{profile}: docs/DEPLOYMENT.md: {term}"
    prose = " ".join(section.split())
    standalone_note = (
        "In shared mode, `users_created_total`, `organizations_created_total`, "
        "`memberships_created_total` and `active_memberships_gauge` have no samples, "
        "because shared mode refuses the writes that record them."
    )
    assert (standalone_note in prose) is (profile == "standalone"), f"{profile}: docs/DEPLOYMENT.md: shared mode note"
    cache_note = "The `cache_*` series have samples only after your own code calls the cache helpers."
    assert (cache_note in prose) is (profile in DEMO_PROFILES), f"{profile}: docs/DEPLOYMENT.md: cache note"
    for term in re.findall(r"/metrics \| grep (\S+)", guide):
        assert any(term in metric for metric in declared), f"{profile}: docs/DEPLOYMENT.md: grep {term}"


def _assert_architecture_layers(guide: str, profile: str) -> None:
    """Check that layer prose and invariants name only layers this profile ships."""
    demo = profile in DEMO_PROFILES
    integration = profile in INTEGRATION_PROFILES
    services = re.search(r"\bservices\b", guide)
    assert bool(services) is demo, f"{profile}: ARCHITECTURE.md: services"
    invariants = guide.split("## Invariants", 1)[1].split("## 7. Principles", 1)[0]
    numbers = [int(number) for number in re.findall(r"(?m)^(\d+)\. ", invariants)]
    assert numbers == list(range(1, len(numbers) + 1)), f"{profile}: ARCHITECTURE.md: invariant numbers {numbers}"
    for text, term, expected in (
        (guide, "[auth]", integration),
        (guide, "[tenant]", demo),
        (invariants, "HTTP client", integration),
        (invariants, "cache", demo),
        (invariants, "storage SDKs", demo),
        (guide, "pagination, cache", demo),
        (guide, "counters/histograms recorded", demo),
    ):
        assert (term in text) is expected, f"{profile}: ARCHITECTURE.md: {term}"


def _assert_provider_auth_guides(destination: Path, profile: str) -> None:
    """Check that standalone guides describe no provider authentication."""
    if profile == "minimal":
        return
    provider_auth = re.compile(
        r"AuthMiddleware|JWT|Bearer|valid token|\"/users\""
        r"|mock_(ory|auth0|keycloak|cognito)|[Aa]uth(entication)? provider"
    )
    for name in ("docs/TENANT_ISOLATION.md", "docs/testing_external_services.md", "docs/deployment_variants.md"):
        text = (destination / name).read_text(encoding="utf-8")
        found = provider_auth.search(text)
        assert bool(found) is (profile in INTEGRATION_PROFILES), f"{profile}: {name}: {found and found[0]}"
    isolation = (destination / "docs/TENANT_ISOLATION.md").read_text(encoding="utf-8")
    shared = profile == "standalone"
    assert ("PUBLIC_SINGLE_TENANT=true" in isolation) is shared, f"{profile}: docs/TENANT_ISOLATION.md: shared mode"
    _assert_shared_workspace_guides(destination, profile)
    _assert_upload_examples_await(destination, profile)


def _assert_shared_workspace_guides(destination: Path, profile: str) -> None:
    """Check that only integration profiles are told about many tenants, sign-in or auth attempts."""
    integration = profile in INTEGRATION_PROFILES
    for name, pattern in (
        ("docs/deployment_variants.md", r"multi-tenant[^.\n]*default"),
        ("docs/deployment_variants.md", r"/login|current_user|sign(s|ed)? ?in to"),
        ("docs/caching.md", r"multi-tenan"),
        ("docs/activity_logging.md", r"auth attempts"),
        # No shipped Settings field declares these, and unknown env-file keys stop startup.
        ("docs/deployment_variants.md", r"DEPLOYMENT_MODE"),
        ("docs/deployment_variants.md", r"DEFAULT_ORGANIZATION_ID"),
        # These need removable tenant filtering or more than one organization.
        ("docs/deployment_variants.md", r"test_single_tenant_no_org_filtering"),
        ("docs/deployment_variants.md", r"add_tenant_to_shared_instance"),
        ("docs/deployment_variants.md", r"migrate_customer_to_single_tenant"),
    ):
        text = (destination / name).read_text(encoding="utf-8")
        found = re.search(pattern, text, re.IGNORECASE)
        assert bool(found) is integration, f"{profile}: {name}: {pattern}"
    variants = (destination / "docs/deployment_variants.md").read_text(encoding="utf-8")
    assert ("shared workspace" in variants.lower()) is not integration, f"{profile}: docs/deployment_variants.md"
    env_examples = [block for block in re.findall(r"(?ms)^```bash\n(.*?)^```", variants) if "# .env" in block]
    assert env_examples or not integration, f"{profile}: docs/deployment_variants.md: .env examples"
    for block in env_examples:
        for name in ("DEPLOYMENT_MODE", "DEFAULT_ORGANIZATION_ID"):
            active = re.search(rf"(?m)^\s*(?:export\s+)?{name}\s*=", block)
            assert not active, f"{profile}: docs/deployment_variants.md: .env example sets {name}"
            if name in block:
                assert "not a shipped setting" in block, f"{profile}: docs/deployment_variants.md: {name}"


def test_source_rst_markers_do_not_swallow_content() -> None:
    """A marker comment must stand alone, or reStructuredText absorbs what follows."""
    docs = Path(__file__).resolve().parents[1] / "docs"
    problems: list[str] = []
    names = ("architecture", "configuration", "conventions", "decision_log", "howto_add_feature", "troubleshooting")
    for name in names:
        path = docs / f"{name}.rst"
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not line.lstrip().startswith(".. COPIER:"):
                continue
            where = f"{path.name}:{index + 1}"
            neighbours = lines[max(index - 1, 0) : index] + lines[index + 1 : index + 2]
            if any(neighbour.strip() for neighbour in neighbours):
                problems.append(f"{where}: no blank line around marker")
            following = next((other for other in lines[index + 1 :] if other.strip()), "")
            if len(following) - len(following.lstrip()) > len(line) - len(line.lstrip()):
                problems.append(f"{where}: comment absorbs the indented text after it")
    assert not problems, "\n".join(problems)


def _assert_absent_code_guidance(destination: Path, profile: str) -> None:
    """Check that shared guides mention profile code only where it ships."""
    demo = profile in DEMO_PROFILES
    for name, term, expected in (
        ("docs/resilience_patterns.md", "core/auth.py", profile in INTEGRATION_PROFILES),
        ("docs/resilience_patterns.md", "core/storage.py", demo),
        ("docs/troubleshooting.rst", "Membership role", demo),
        ("CLAUDE.md", "Service layer for business logic", demo),
    ):
        text = (destination / name).read_text(encoding="utf-8")
        assert (term in text) is expected, f"{profile}: {name}: {term}"


def _rendered_guides(destination: Path) -> list[Path]:
    """List every Markdown and reStructuredText file in a rendered project."""
    return sorted([*destination.rglob("*.md"), *destination.rglob("*.rst")])


def _assert_guide_file_references(destination: Path, profile: str) -> None:
    """Check that guides leak no markers and link or copy only files that exist."""
    problems: list[str] = []
    for path in _rendered_guides(destination):
        name = path.relative_to(destination).as_posix()
        text = path.read_text(encoding="utf-8")
        if re.search(r"COPIER:PROFILE-[A-Z]+-(BEGIN|END)", text) and not name.startswith(".claude/"):
            problems.append(f"{name}: leaked profile marker")
        for missing in (".env.example", "k8s/postgres-secret.yaml"):
            if missing in text and not name.startswith(".claude/"):
                problems.append(f"{name}: {missing}")
        if name.startswith(".claude/"):
            continue
        prose = re.sub(r"(?ms)^[ \t]*```.*?^[ \t]*```", "", text)
        for link in re.findall(r"\]\((?!https?:|mailto:|#)([^)#\s]+)", prose):
            if not (path.parent / link).exists():
                problems.append(f"{name}: broken link {link}")
    assert not problems, f"{profile}: " + "\n".join(problems)


def _alert_names(guide: Path) -> tuple[str, list[str]]:
    """Parse the Prometheus rules fence and return its text and alert names."""
    fence = re.search(r"(?ms)^### prometheus-rules.yaml\n+```yaml\n(.*?)^```", guide.read_text(encoding="utf-8"))
    assert fence, f"{guide}: no prometheus-rules.yaml fence"
    groups = yaml.safe_load(fence[1])["groups"]
    return fence[1], [rule["alert"] for group in groups for rule in group["rules"]]


def _assert_alert_rules(destination: Path, profile: str) -> None:
    """Check that the alert rules parse and include the query alert only with its metric."""
    rules, alerts = _alert_names(destination / "docs/alerting_rules.md")
    demo = profile in DEMO_PROFILES
    assert ("SlowDatabaseQueries" in alerts) is demo, f"{profile}: docs/alerting_rules.md: SlowDatabaseQueries"
    assert ("# Slow Database Queries" in rules) is demo, f"{profile}: docs/alerting_rules.md: query alert comment"


def test_source_alert_rules_parse_as_yaml() -> None:
    """The source repository's copy of the alert rules is usable without rendering."""
    _, alerts = _alert_names(Path(__file__).resolve().parents[1] / "docs/alerting_rules.md")
    assert "SlowDatabaseQueries" in alerts


def _package_names(package: Path) -> set[str]:
    """Collect every name the rendered package defines, assigns or imports outside its tests."""
    names = set(dir(builtins))
    for path in package.rglob("*.py"):
        if "tests" in path.relative_to(package).parts:
            continue
        module = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(module):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        for statement in module.body:
            targets = statement.targets if isinstance(statement, ast.Assign) else []
            if isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def _assert_guide_example_names(package: Path, profile: str) -> None:
    """Check that the API guide examples only use functions and schemas this profile ships."""
    guide = (package / "api/CLAUDE.md").read_text(encoding="utf-8")
    code = "\n".join(re.findall(r"(?ms)^```python\n(.*?)^```", guide))
    assert code, f"{profile}: api/CLAUDE.md: no python examples"
    code = re.sub(r'"[^"\n]*"|#[^\n]*', "", code)
    used = set(re.findall(r"(?<![.\w])([a-z_]\w*)\s*\(", code))
    used.update(re.findall(r"(?<![.\w])([A-Z][a-z]\w*)", code))
    unknown = sorted(used - _package_names(package))
    assert not unknown, f"{profile}: api/CLAUDE.md: names not in the package {unknown}"


def _empty_headings(text: str) -> list[str]:
    """Find Markdown headings with neither body text nor a deeper subheading."""
    prose = re.sub(r"(?ms)^[ \t]*```.*?^[ \t]*```[ \t]*$", "code block", text)
    lines = [line for line in prose.splitlines() if line.strip()]
    empty: list[str] = []
    for line, following in zip(lines, [*lines[1:], None], strict=True):
        heading = re.match(r"(#{1,6}) ", line)
        if heading is None:
            continue
        next_heading = None if following is None else re.match(r"(#{1,6}) ", following)
        if following is None or (next_heading and len(next_heading[1]) <= len(heading[1])):
            empty.append(line)
    return empty


def _assert_project_tree(package: Path, profile: str, project_tree: str) -> None:
    """Check the tree's branch shape and that every file it and the package guides name ships."""
    entries = [(match.start(), line) for line in project_tree.splitlines() if (match := re.search("[├└]── ", line))]
    for index, (column, line) in enumerate(entries):
        following = next((other for other, _ in entries[index + 1 :] if other <= column), None)
        expected = "├" if following == column else "└"
        assert line[column] == expected, f"{profile}: GETTING-STARTED.md tree: branch {line}"

    shipped = [path.relative_to(package).as_posix() for path in package.rglob("*.py")]
    guides = {"GETTING-STARTED.md tree": project_tree}
    for name in ("api/CLAUDE.md", "core/CLAUDE.md", "models/CLAUDE.md"):
        guides[f"test_project/{name}"] = (package / name).read_text(encoding="utf-8")
    for guide, text in guides.items():
        for reference in re.findall(r"[\w/]+\.py\b", text):
            found = any(path == reference or path.endswith(f"/{reference}") for path in shipped)
            assert found, f"{profile}: {guide}: {reference} is not in the package"


def _declared_metrics(package: Path) -> set[str]:
    """Read literal metric names from top-level Prometheus constructors."""
    source = (package / "core/metrics.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    declared: set[str] = set()
    for statement in module.body:
        if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Call):
            continue
        constructor = statement.value.func
        if not isinstance(constructor, ast.Name) or constructor.id not in {"Counter", "Gauge", "Histogram"}:
            continue
        if not statement.value.args:
            continue
        metric_name = ast.literal_eval(statement.value.args[0])
        if isinstance(metric_name, str):
            declared.add(metric_name)
    return declared


def _assert_ory_cors_guidance(destination: Path, profile: str) -> None:
    """Keep separate Kratos browser allowlist guidance in Ory output only."""
    paths = (
        "README.md",
        "CONFIGURATION-GUIDE.md",
        "GETTING-STARTED.md",
        "ARCHITECTURE.md",
        "docs/DEPLOYMENT.md",
        "docs/configuration.rst",
        "docs/copier_auth_configuration.md",
    )
    phrase = "Kratos browser allowlist"
    rendered = {
        relative_path: (destination / relative_path).read_text(encoding="utf-8")
        for relative_path in paths
        if (destination / relative_path).is_file()
    }
    if profile != "ory":
        assert all(phrase not in contents for contents in rendered.values())
        return
    assert set(rendered) == set(paths)
    assert all(phrase in contents for contents in rendered.values())
    deployment = rendered["docs/DEPLOYMENT.md"]
    required = (
        "serve.public.base_url",
        "serve.admin.base_url",
        "authenticators.cookie_session.config.check_session_url",
        "authorizers.remote_json.config.remote",
        "access-rules.yaml",
        "/_admin/webhooks/kratos/registration",
        "/_admin/internal/check-service",
        "identity.auth.svc:8443/sessions/whoami",
        "api.apps.svc:8080",
        "issuer",
        "audience",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "SECRETS_COOKIE",
        "SECRETS_CIPHER",
        "OATHKEEPER_JWKS",
    )
    assert all(value in deployment for value in required)
    assert "./scripts/prepare-kratos.sh --reference" in rendered["README.md"]
    harness = (destination / "scripts/test-kratos.sh").read_text(encoding="utf-8")
    assert '"$PROJECT_ROOT/scripts/prepare-kratos.sh" --reference' in harness


def _assert_profile_guide_metrics(destination: Path, profile: str) -> None:
    """Check that both Markdown lists match the rendered metric registrations."""
    declared = _declared_metrics(destination / "test_project")
    expected = DEMO_METRICS if profile in DEMO_PROFILES else set()
    for name in ("CONFIGURATION-GUIDE.md", "QUICKSTART.md"):
        guide = (destination / name).read_text(encoding="utf-8")
        if "Demo profiles also register:" in guide:
            section = guide.split("Demo profiles also register:", 1)[1].split("HTTP request latency", 1)[0]
            listed = set(re.findall(r"`([a-z][a-z0-9_]+)`", section))
        else:
            listed = set()
        assert listed == expected, f"{profile}: {name}: expected {sorted(expected)}, found {sorted(listed)}"
        assert listed <= declared, f"{profile}: {name}: unregistered metrics {sorted(listed - declared)}"
        for metric in sorted(DEMO_METRICS):
            assert (metric in guide) is (profile in DEMO_PROFILES), f"{profile}: {name}: {metric}"
        for metric in INVALID_METRICS:
            assert metric not in guide, f"{profile}: {name}: {metric}"
        assert "ENABLE_METRICS" in guide, f"{profile}: {name}: ENABLE_METRICS"
        assert "optional OpenTelemetry instrumentation" in guide, f"{profile}: {name}: optional HTTP metrics"

    metrics_rst = (destination / "docs/metrics.rst").read_text(encoding="utf-8")
    alert_rules = (destination / "docs/alerting_rules.md").read_text(encoding="utf-8")
    deployment = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    for metric in UNRECORDED_METRICS:
        assert metric not in deployment, f"{profile}: docs/DEPLOYMENT.md: {metric}"
    for name, text in (("docs/metrics.rst", metrics_rst), ("docs/alerting_rules.md", alert_rules)):
        for metric in INVALID_METRICS:
            assert metric not in text, f"{profile}: {name}: {metric}"
    assert "ENABLE_METRICS" in metrics_rst, f"{profile}: docs/metrics.rst: ENABLE_METRICS"
    assert "optional OpenTelemetry" in metrics_rst, f"{profile}: docs/metrics.rst: optional HTTP metrics"
    rst_metric_names = set(re.findall(r"\*\*([a-z][a-z0-9_]+)\*\*", metrics_rst))
    assert rst_metric_names <= declared, (
        f"{profile}: docs/metrics.rst: unregistered metrics {sorted(rst_metric_names - declared)}"
    )
    for name, text, term in (
        ("docs/metrics.rst", metrics_rst, "users_created_total"),
        ("docs/metrics.rst", metrics_rst, "database_query_duration_seconds"),
        ("docs/metrics.rst", metrics_rst, "database_query_duration_seconds_bucket"),
        ("docs/alerting_rules.md", alert_rules, "database_query_duration_seconds_bucket"),
    ):
        assert (term in text) is (profile in DEMO_PROFILES), f"{profile}: {name}: {term}"
    assert "does not register by default" in alert_rules, f"{profile}: docs/alerting_rules.md: prerequisites"


def _guide_setting_names(guide: str) -> set[str]:
    """Collect env names assigned in code fences or written as backticked ALL_CAPS_WITH_UNDERSCORE tokens."""
    fences = "\n".join(re.findall(r"(?ms)^[ \t]*```[^\n]*\n(.*?)^[ \t]*```", guide))
    names = set(re.findall(r"(?m)^[ \t#]*([A-Z][A-Z0-9_]*)=", fences))
    names.update(re.findall(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?=[`=])", guide))
    return names


def _assert_guide_setting_names(destination: Path, profile: str) -> None:
    """Check that the production guides name only settings this profile reads."""
    settings = (destination / "test_project/core/config.py").read_text(encoding="utf-8")
    dotenv = (destination / "dotenv.example").read_text(encoding="utf-8")
    known = set(re.findall(r'alias="([A-Z][A-Z0-9_]+)"', settings)) | NON_ALIAS_SETTINGS
    known.update(re.findall(r"(?m)^(?:# )?([A-Z][A-Z0-9_]*)=", dotenv))
    for name in ("docs/PRODUCTION_CHECKLIST.md", "CONFIGURATION-GUIDE.md", "QUICKSTART.md"):
        unknown = sorted(_guide_setting_names((destination / name).read_text(encoding="utf-8")) - known)
        assert not unknown, f"{profile}: {name}: settings this profile does not read {unknown}"


def _assert_profile_production_guidance(destination: Path, profile: str) -> None:
    """Check applicable production settings against rendered settings and dotenv."""
    guides = {
        name: (destination / name).read_text(encoding="utf-8")
        for name in ("docs/PRODUCTION_CHECKLIST.md", "CONFIGURATION-GUIDE.md", "QUICKSTART.md")
    }
    checklist = guides["docs/PRODUCTION_CHECKLIST.md"]
    configuration = guides["CONFIGURATION-GUIDE.md"]
    production_guides = "".join(guides.values())
    settings = (destination / "test_project/core/config.py").read_text(encoding="utf-8")
    dotenv = (destination / "dotenv.example").read_text(encoding="utf-8")
    aliases = set(re.findall(r'alias="([A-Z][A-Z0-9_]+)"', settings))
    dotenv_values = {
        name: value.strip()
        for line in dotenv.splitlines()
        if (parts := line.strip().partition("="))[1]
        for name, value in [(parts[0], parts[2])]
        if name and not name.startswith("#")
    }
    where = f"{profile}: docs/PRODUCTION_CHECKLIST.md"

    for name in ("DATABASE_URL", "ENABLE_METRICS"):
        assert name in aliases, f"{profile}: test_project/core/config.py: {name} alias"
        assert name in checklist, f"{where}: {name}"
    assert "settings.validate_config()" in checklist, f"{where}: settings.validate_config()"
    for guide, text in guides.items():
        for term in ("settings.validate()", "METRICS_ENABLED", "All 16 SQL injection tests", "152/152"):
            assert term not in text, f"{profile}: {guide}: {term}"
        for metric in INVALID_METRICS:
            assert metric not in text, f"{profile}: {guide}: {metric}"

    integration = profile in INTEGRATION_PROFILES
    demo = profile in DEMO_PROFILES
    for name in ("AUTH_PROVIDER_URL", "AUTH_PROVIDER_ISSUER", "JWT_PUBLIC_KEY"):
        assert (name in checklist) is integration, f"{where}: {name}"
        assert (name in production_guides) is integration, f"{profile}: production guide setting {name}"
    for name in ("AuthMiddleware", "TenantIsolationMiddleware"):
        assert (name in checklist) is integration, f"{where}: {name}"
    for name in ("OATHKEEPER_JWKS_URL", "OATHKEEPER_ISSUER", "OATHKEEPER_AUDIENCE", "TRUST_GATEWAY_IDENTITY_HEADERS"):
        assert (name in checklist) is (profile == "ory"), f"{where}: {name}"
        assert (name in production_guides) is (profile == "ory"), f"{profile}: production guide setting {name}"
    assert ("JWT_ALGORITHM" in production_guides) is integration, f"{profile}: production guide setting JWT_ALGORITHM"
    assert ("AUTH_PROVIDER_TYPE" in configuration) is demo, f"{profile}: CONFIGURATION-GUIDE.md: AUTH_PROVIDER_TYPE"
    assert ("AUTH_PROVIDER_TYPE" in aliases) is demo, f"{profile}: config.py: AUTH_PROVIDER_TYPE alias"
    standalone = profile == "standalone"
    assert ("PUBLIC_SINGLE_TENANT" in production_guides) is standalone, f"{profile}: guides: PUBLIC_SINGLE_TENANT"
    assert ("PUBLIC_SINGLE_TENANT" in aliases) is standalone, f"{profile}: config.py: PUBLIC_SINGLE_TENANT alias"
    assert ("ENFORCE_TENANT_ISOLATION" in aliases) is demo, f"{profile}: config.py: ENFORCE_TENANT_ISOLATION alias"
    for name in ("STORAGE_PROVIDER", "MAX_FILE_SIZE_BYTES"):
        assert (name in production_guides) is demo, f"{profile}: production guide setting {name}"
        assert (name in checklist) is demo, f"{where}: {name}"
        assert (name in aliases) is demo, f"{profile}: test_project/core/config.py: {name} alias"
    assert ("ENFORCE_TENANT_ISOLATION" in checklist) is demo, f"{where}: ENFORCE_TENANT_ISOLATION"

    _assert_profile_specific_production_guidance(profile, production_guides, checklist, aliases, dotenv_values)
    _assert_quickstart_test_paths(destination, profile, guides["QUICKSTART.md"])
    _assert_guide_setting_names(destination, profile)


def _assert_quickstart_test_paths(destination: Path, profile: str, quickstart: str) -> None:
    """Check that every test path the Quick Start runs exists in the rendered project."""
    for target in re.findall(r"uv run pytest[ \t]+([^\s`#-][^\s`]*)", quickstart):
        assert (destination / target.partition("::")[0]).exists(), f"{profile}: QUICKSTART.md: {target}"


def _assert_profile_specific_production_guidance(
    profile: str,
    production_guides: str,
    checklist: str,
    aliases: set[str],
    dotenv_values: dict[str, str],
) -> None:
    """Check production guidance required by each profile's access model."""
    integration = profile in INTEGRATION_PROFILES
    where = f"{profile}: docs/PRODUCTION_CHECKLIST.md"
    config = f"{profile}: test_project/core/config.py"

    if profile == "minimal":
        for name in ("AUTH_PROVIDER_TYPE", "PUBLIC_SINGLE_TENANT", "ENFORCE_TENANT_ISOLATION"):
            assert name not in production_guides, f"minimal: unsupported setting {name}"
        assert "network edge" in checklist, f"{where}: network edge"
    if profile == "standalone":
        for name in ("PUBLIC_SINGLE_TENANT", "ENFORCE_TENANT_ISOLATION", "AUTH_PROVIDER_TYPE"):
            assert name in checklist, f"{where}: missing shared access setting {name}"
            assert name in aliases, f"{config}: {name} alias"
        _assert_shared_mode_values(profile, checklist, dotenv_values)

    if integration:
        for name in ("AUTH_PROVIDER_URL", "AUTH_PROVIDER_ISSUER", "JWT_PUBLIC_KEY", "JWT_ALGORITHM"):
            assert name in aliases, f"{config}: {name} alias"
        assert "remote validation is acceptable" in production_guides, f"{profile}: guides: remote validation"
        assert "ENFORCE_TENANT_ISOLATION=true" in checklist, f"{where}: ENFORCE_TENANT_ISOLATION=true"
    if profile == "ory":
        for name in ("OATHKEEPER_JWKS_URL", "OATHKEEPER_ISSUER", "OATHKEEPER_AUDIENCE"):
            assert name in aliases, f"{config}: {name} alias"
        for term in ("TRUST_GATEWAY_IDENTITY_HEADERS=true", "`/_admin`"):
            assert term in checklist, f"{where}: {term}"


def _assert_shared_mode_values(profile: str, checklist: str, dotenv_values: dict[str, str]) -> None:
    """Check the shared access values that the checklist and dotenv.example must agree on."""
    for name, expected in (("PUBLIC_SINGLE_TENANT", "true"), ("ENFORCE_TENANT_ISOLATION", "false")):
        assert dotenv_values.get(name) == expected, f"{profile}: dotenv.example: {name}"
    provider = dotenv_values.get("AUTH_PROVIDER_TYPE")
    assert provider in {None, "none"}, f"{profile}: dotenv.example: AUTH_PROVIDER_TYPE={provider}"
    for term in ("AUTH_PROVIDER_TYPE=none", "do not configure gateway trust"):
        assert term in checklist, f"{profile}: docs/PRODUCTION_CHECKLIST.md: {term}"


def _exported_metric_names(package: Path, expect_database_histogram: bool) -> set[str]:
    """Read exact sample names from one isolated profile's metrics endpoint."""
    source = textwrap.dedent(
        """
        import asyncio
        import importlib.util
        import sys

        spec = importlib.util.spec_from_file_location("profile_metrics", sys.argv[1])
        assert spec is not None and spec.loader is not None
        metrics = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(metrics)
        histogram = getattr(metrics, "database_query_duration_seconds", None)
        expected_histogram = sys.argv[2] == "true"
        assert (histogram is not None) is expected_histogram
        if expected_histogram:
            histogram.labels(query_type="select").observe(0.05)

        async def main():
            status = None
            body_parts = []

            async def receive():
                return {"type": "http.request", "body": b""}

            async def send(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message.get("status")
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        body_parts.append(body)

            scope = {
                "type": "http",
                "method": "GET",
                "path": "/metrics",
                "query_string": b"",
                "headers": [],
            }
            await metrics.metrics_app(scope, receive, send)
            assert status == 200, status
            body = b"".join(body_parts).decode("utf-8")
            names = {
                line.split("{", 1)[0].split(None, 1)[0]
                for line in body.splitlines()
                if line and not line.startswith("#")
            }
            assert names
            print("\\n".join(sorted(names)))

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            source,
            str(package / "core/metrics.py"),
            str(expect_database_histogram).lower(),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return set(result.stdout.splitlines())


def _walk_dashboard_panels(value: object) -> list[dict[str, object]]:
    """Return every dashboard panel, including panels nested in rows."""
    assert isinstance(value, list)
    result: list[dict[str, object]] = []
    for panel_value in value:
        assert isinstance(panel_value, dict)
        panel = cast(dict[str, object], panel_value)
        result.append(panel)
        if "panels" in panel:
            result.extend(_walk_dashboard_panels(panel["panels"]))
    return result


def _grafana_panels_by_id(
    dashboard: dict[str, object],
    profile: str,
    is_demo: bool,
) -> dict[int, dict[str, object]]:
    """Validate dashboard panel identity and return panels keyed by ID."""
    assert dashboard.get("uid") == "fastapi-template"
    panel_values = dashboard.get("panels")
    panels = _walk_dashboard_panels(panel_values)
    panels_by_id: dict[int, dict[str, object]] = {}
    for panel in panels:
        panel_id = panel.get("id")
        assert isinstance(panel_id, int), f"{profile} panel has invalid id {panel_id!r}"
        assert panel_id not in panels_by_id, f"{profile} has duplicate panel id {panel_id}"
        panels_by_id[panel_id] = panel

    expected_ids = (
        {1, GRAFANA_SERVICE_STATUS_PANEL_ID, GRAFANA_DATABASE_QUERY_PANEL_ID}
        if is_demo
        else {
            1,
            GRAFANA_SERVICE_STATUS_PANEL_ID,
        }
    )
    assert set(panels_by_id) == expected_ids, f"{profile} panel IDs: {set(panels_by_id)}"
    assert panels_by_id[1].get("title") == "Overview"
    assert panels_by_id[1].get("type") == "row"
    assert panels_by_id[GRAFANA_SERVICE_STATUS_PANEL_ID].get("title") == "Service Status"
    assert panels_by_id[GRAFANA_SERVICE_STATUS_PANEL_ID].get("type") == "stat"
    if is_demo:
        assert panels_by_id[GRAFANA_DATABASE_QUERY_PANEL_ID].get("title") == "Database Query Time"
        assert panels_by_id[GRAFANA_DATABASE_QUERY_PANEL_ID].get("type") == "timeseries"

    return panels_by_id


def _assert_grafana_dashboard_targets(
    panels_by_id: dict[int, dict[str, object]],
    profile: str,
    is_demo: bool,
    metric_names: set[str],
) -> None:
    """Check panel query expressions against one profile's exporter."""
    database_bucket = "database_query_duration_seconds_bucket"
    assert (database_bucket in metric_names) is is_demo, f"{profile}: database histogram export does not match profile"
    expected_expressions = {
        GRAFANA_SERVICE_STATUS_PANEL_ID: 'up{job="$job"}',
        GRAFANA_DATABASE_QUERY_PANEL_ID: (
            'histogram_quantile(0.95, sum(rate(database_query_duration_seconds_bucket{job="$job"}[5m])) by (le))'
        ),
    }
    expected_datasource = {"type": "prometheus", "uid": "${datasource}"}
    for panel_id, panel in panels_by_id.items():
        if panel.get("type") == "row":
            assert panel.get("targets", []) in (None, []), f"{profile} panel {panel_id} has row targets"
            continue
        assert panel.get("datasource") == expected_datasource, f"{profile} panel {panel_id} datasource"
        targets = panel.get("targets")
        assert isinstance(targets, list), f"{profile} panel {panel_id} targets must be a list"
        for target_value in targets:
            assert isinstance(target_value, dict), f"{profile} panel {panel_id} has invalid target"
            target = cast(dict[str, object], target_value)
            expression = target.get("expr")
            context = f"{profile} panel {panel_id} refId {target.get('refId')} expression {expression!r}"
            assert target.get("refId") == "A", context
            assert expression == expected_expressions.get(panel_id), context
            assert isinstance(expression, str), context
            assert target.get("datasource") == expected_datasource, context
            if panel_id == GRAFANA_DATABASE_QUERY_PANEL_ID:
                assert target.get("legendFormat") == "P95 Query Time", context
                metric_match = re.search(r"rate\(([A-Za-z_:][A-Za-z0-9_:]*)\{", expression)
                assert metric_match is not None, context
                assert metric_match.group(1) in metric_names, context
        target_summary = ", ".join(
            f"refId {target.get('refId')} expression {target.get('expr')!r}"
            for target in targets
            if isinstance(target, dict)
        )
        assert len(targets) == 1, (
            f"{profile} panel {panel_id} expected one target A, found {len(targets)}: {target_summary}"
        )


def _assert_grafana_database_panel_units(panels_by_id: dict[int, dict[str, object]], is_demo: bool) -> None:
    """Check the database query panel reports durations in seconds."""
    if is_demo:
        field_config = panels_by_id[GRAFANA_DATABASE_QUERY_PANEL_ID].get("fieldConfig")
        assert isinstance(field_config, dict)
        defaults = field_config.get("defaults")
        assert isinstance(defaults, dict)
        assert defaults.get("unit") == "s"


def _assert_grafana_dashboard_variables(dashboard: dict[str, object], expected_job: str) -> None:
    """Check the dashboard datasource and job variables."""
    templating = dashboard.get("templating")
    assert isinstance(templating, dict)
    variable_values = templating.get("list")
    assert isinstance(variable_values, list)
    variables = [cast(dict[str, object], value) for value in variable_values if isinstance(value, dict)]
    names = [variable.get("name") for variable in variables]
    assert names == ["datasource", "job"], f"unexpected dashboard variables: {names}"
    datasource_variable, job_variable = variables
    assert datasource_variable.get("type") == "datasource"
    assert datasource_variable.get("query") == "prometheus"
    current = job_variable.get("current")
    assert isinstance(current, dict)
    assert current.get("text") == expected_job
    assert current.get("value") == expected_job
    assert job_variable.get("definition") == "label_values(up, job)"
    query = job_variable.get("query")
    assert isinstance(query, dict)
    assert query.get("query") == "label_values(up, job)"
    datasource = job_variable.get("datasource")
    assert isinstance(datasource, dict)
    assert datasource.get("type") == "prometheus"
    assert datasource.get("uid") == "${datasource}"


def _assert_grafana_dashboard_annotations(dashboard: dict[str, object]) -> None:
    """Allow only Grafana's built-in annotation, which queries no metrics."""
    annotations = dashboard.get("annotations")
    assert isinstance(annotations, dict)
    built_in = {
        "builtIn": 1,
        "datasource": {"type": "grafana", "uid": "-- Grafana --"},
        "enable": True,
        "hide": True,
        "iconColor": "rgba(0, 211, 255, 1)",
        "name": "Annotations & Alerts",
        "type": "dashboard",
    }
    assert annotations.get("list") == [built_in], f"unexpected dashboard annotations: {annotations.get('list')}"


def _assert_grafana_dashboard_document(
    dashboard: dict[str, object],
    profile: str,
    is_demo: bool,
    expected_job: str,
    metric_names: set[str],
) -> None:
    """Check dashboard panels, variables and annotations against one profile's exporter."""
    panels_by_id = _grafana_panels_by_id(dashboard, profile, is_demo)
    _assert_grafana_dashboard_targets(panels_by_id, profile, is_demo, metric_names)
    _assert_grafana_database_panel_units(panels_by_id, is_demo)
    _assert_grafana_dashboard_variables(dashboard, expected_job)
    _assert_grafana_dashboard_annotations(dashboard)


def _assert_grafana_dashboard(
    destination: Path,
    package: Path,
    profile: str,
    is_demo: bool,
    expected_job: str,
) -> set[str]:
    """Check one source or rendered dashboard against its own metrics export."""
    metric_names = _exported_metric_names(package, is_demo)
    dashboard_value = json.loads((destination / "k8s/grafana-dashboard.json").read_text(encoding="utf-8"))
    assert isinstance(dashboard_value, dict)
    _assert_grafana_dashboard_document(
        cast(dict[str, object], dashboard_value),
        profile,
        is_demo,
        expected_job,
        metric_names,
    )
    return metric_names


def _assert_slow_database_alert(root: Path, metric_names: set[str]) -> None:
    """Keep the documented slow-query alert aligned with the exporter."""
    alert_rules = (root / "docs/alerting_rules.md").read_text(encoding="utf-8")
    assert "- alert: SlowDatabaseQueries" in alert_rules
    alert_example = alert_rules.split("- alert: SlowDatabaseQueries", 1)[1].split("\n      - alert:", 1)[0]
    expected_bucket = "database_query_duration_seconds_bucket"
    assert f"sum(rate({expected_bucket}[5m])) by (le)" in alert_example
    assert "db_query_duration_seconds_bucket" not in alert_example
    assert expected_bucket in metric_names


def _assert_profile_guide_imports(destination: Path, profile: str) -> None:
    """Check that no guide tells a profile to import a module it omits."""
    if profile in INTEGRATION_PROFILES:
        return
    guides = [path for path in (destination / "docs").rglob("*") if path.is_file()]
    if profile in DEMO_PROFILES:
        guides.append(destination / "test_project/core/tenants.py")
    for guide in guides:
        text = guide.read_text(encoding="utf-8")
        for module in ("core.auth", "core.http_client"):
            assert module not in text, f"{guide.relative_to(destination)}: {module}"
    for name in ("QUICKSTART.md", "CONFIGURATION-GUIDE.md", "ARCHITECTURE.md"):
        assert "service_integration_patterns" not in (destination / name).read_text(encoding="utf-8"), name


def _assert_profile_dependencies(destination: Path, profile: str) -> None:
    """Check generated package metadata and optional dependencies."""
    pyproject = tomllib.loads((destination / "pyproject.toml").read_text(encoding="utf-8"))
    project = cast(dict[str, object], pyproject["project"])
    dependencies = cast(list[str], project["dependencies"])
    dependency_names = {dependency.split(">=", 1)[0].lower() for dependency in dependencies}
    assert ("pyjwt[crypto]" in dependency_names) is (profile in INTEGRATION_PROFILES)
    assert ("python-socketio" in dependency_names) is (profile in INTEGRATION_PROFILES)
    assert ("python-multipart" in dependency_names) is (profile in DEMO_PROFILES)
    assert project["name"] == "test_project"
    # core/tracing.py ships everywhere and instruments httpx, so the extra must bring it.
    extras = cast(dict[str, list[str]], project["optional-dependencies"])
    assert "httpx" in {dependency.split(">=", 1)[0] for dependency in extras["otel"]}
    assert cast(dict[str, object], cast(dict[str, object], pyproject["tool"])["hatch"])


def _assert_profile_runtime_source(package: Path, profile: str) -> None:
    """Check profile-specific settings and lifecycle messages in source."""
    config_source = (package / "core/config.py").read_text(encoding="utf-8")
    assert ("storage_provider:" in config_source) is (profile in DEMO_PROFILES)
    assert ("auth_provider_type:" in config_source) is (profile in DEMO_PROFILES)
    assert ("jwt_algorithm:" in config_source) is (profile in INTEGRATION_PROFILES)
    for setting in (
        "auth_provider_audience:",
        "keycloak_client_id:",
        "keycloak_client_secret:",
    ):
        assert (setting in config_source) is (profile in INTEGRATION_PROFILES)
    assert ("trust_gateway_identity_headers:" in config_source) is (profile in INTEGRATION_PROFILES)
    assert ("oathkeeper_jwks_url:" in config_source) is (profile in DEMO_PROFILES)
    assert ("public_single_tenant:" in config_source) is (profile == "standalone")

    main_source = (package / "main.py").read_text(encoding="utf-8")
    assert ("socketio_mounted" in main_source) is (profile in INTEGRATION_PROFILES)
    assert ("Redis caching enabled" in main_source) is (profile in DEMO_PROFILES)
    assert "Rate limiting storage backend: Redis (%s)" in main_source
    assert ("Application running in single-tenant mode with shared default actor" in main_source) is (
        profile == "standalone"
    )

    organization_source = package / "models/organization.py"
    if profile in DEMO_PROFILES:
        rendered_organization = organization_source.read_text(encoding="utf-8")
        assert "class OrganizationRead(OrganizationBase):" in rendered_organization
        assert "caller_role: MembershipRole | None = Field(" in rendered_organization
        assert "class OrganizationDiscoveryRead" not in rendered_organization
    else:
        assert not organization_source.exists()


def _assert_profile_postgres_references(destination: Path, profile: str) -> None:
    """Check init manifest references agree with the profile's Ory files."""
    devspace = read_yaml(destination / "devspace.yaml")
    deployments = cast(dict[str, object], devspace["deployments"])
    postgres = cast(dict[str, object], deployments["postgres"])
    kubectl = cast(dict[str, object], postgres["kubectl"])
    manifests = cast(list[str], kubectl["manifests"])
    assert ("k8s/postgres-init-configmap.yaml" in manifests) is (profile == "ory")

    statefulset = read_yaml(destination / "k8s/postgres-statefulset.yaml")
    spec = cast(dict[str, object], statefulset["spec"])
    template = cast(dict[str, object], spec["template"])
    pod_spec = cast(dict[str, object], template["spec"])
    volume_names = {str(volume["name"]) for volume in cast(list[dict[str, object]], pod_spec.get("volumes", []))}
    assert ("postgres-init" in volume_names) is (profile == "ory")
    containers = cast(list[dict[str, object]], pod_spec["containers"])
    assert len(containers) == 1
    first_container = containers[0]
    volume_mounts = {str(mount["name"]) for mount in cast(list[dict[str, object]], first_container["volumeMounts"])}
    assert ("postgres-init" in volume_mounts) is (profile == "ory")


def _assert_profile_summary(result: subprocess.CompletedProcess[str], profile: str) -> None:
    """Check the rendered profile summary and next steps."""
    summary = result.stdout + result.stderr
    quick_start = summary.split("Quick Start:", 1)[1].split("Configuration Summary:", 1)[0]
    quick_start_lines = [line.strip() for line in quick_start.splitlines() if line.strip()]
    expected_quick_start = [
        "1. Open a terminal in the generated project directory.",
        "2. Edit .env and set DATABASE_URL to your PostgreSQL connection URL.",
    ]
    if profile in DEMO_PROFILES:
        expected_quick_start.append("3. Run uv run alembic upgrade head before starting the server.")
        expected_quick_start.extend(
            (
                "4. Start development server:",
                "uv run fastapi dev test_project/main.py",
                "5. View API docs: http://localhost:8000/docs",
            )
        )
    else:
        expected_quick_start.extend(
            (
                "3. Start development server:",
                "uv run fastapi dev test_project/main.py",
                "4. View API docs: http://localhost:8000/docs",
            )
        )
    assert quick_start_lines == expected_quick_start, f"{profile}: Quick Start: {quick_start_lines!r}"
    assert "_copier_conf.dst_path" not in summary
    assert "From the generated project directory" not in summary
    summary_section = summary.split("Configuration Summary:", 1)[1].split("Next Steps:", 1)[0]
    assert "Profile: " + profile in summary_section
    assert "Development port: 8000" in summary_section
    assert "Metrics: Enabled at /metrics by default" in summary_section
    for detail in SUMMARY_DETAILS[profile]:
        assert detail in summary_section
    for other_profile, details in SUMMARY_DETAILS.items():
        if other_profile != profile:
            assert all(detail not in summary_section for detail in details)
    assert ("uv run alembic upgrade head before starting the server" in summary) is (profile != "minimal")


def test_profile_question_and_workflow_rows_match(template_path: Path) -> None:
    """Keep the public selector, its text, and generated-output matrix aligned."""
    config = read_yaml(template_path / "copier.yaml")
    questions = {key: value for key, value in config.items() if not str(key).startswith("_")}
    assert set(questions) == {"project_name", "project_slug", "description", "profile", "cors_origins"}

    profile_question = cast(dict[str, object], questions["profile"])
    assert profile_question["choices"] == list(PROFILES)
    assert textwrap.dedent(str(profile_question["help"])).strip() == PROFILE_HELP

    workflow_path = Path(__file__).resolve().parents[1] / ".github/workflows/validate-template.yml"
    workflow = read_yaml(workflow_path)
    workflow_keys = cast(dict[object, object], workflow)
    triggers = cast(dict[str, object], workflow_keys.get("on", workflow_keys.get(True)))
    push = cast(dict[str, object], triggers["push"])
    push_paths = cast(list[object], push["paths"])
    assert "docs/PRODUCTION_CHECKLIST.md" in push_paths

    jobs = cast(dict[str, object], workflow["jobs"])
    validate_job = cast(dict[str, object], jobs["validate"])
    strategy = cast(dict[str, object], validate_job["strategy"])
    matrix = cast(dict[str, object], strategy["matrix"])
    rows = cast(list[dict[str, object]], matrix["include"])
    row_profiles = {str(row["name"]): str(row["data_args"]).partition("profile=")[2] or "standalone" for row in rows}
    assert row_profiles == {
        "default": "standalone",
        "minimal": "minimal",
        "auth-auth0": "external",
        "auth-ory": "ory",
    }
    assert all(row["full_gates"] is True for row in rows)

    steps = cast(list[dict[str, object]], validate_job["steps"])
    (minimal_pytest_step,) = [
        step for step in steps if step.get("name") == "Minimal project passes documented pytest commands"
    ]
    assert minimal_pytest_step["if"] == "matrix.name == 'minimal'"
    minimal_pytest_run = str(minimal_pytest_step["run"])
    assert "set -euo pipefail" in minimal_pytest_run
    assert "unset VIRTUAL_ENV UV_PROJECT_ENVIRONMENT" in minimal_pytest_run
    assert 'cd "$GENERATED_PROJECT_DIR"' in minimal_pytest_run
    assert "uv run pytest" in [line.strip() for line in minimal_pytest_run.splitlines()]
    assert 'uv run pytest -v -k "security or sql_injection or xss or auth" --no-cov' in minimal_pytest_run
    assert 'mv .coverage "$RUNNER_TEMP/minimal-default.covdata"' in minimal_pytest_run
    assert 'tee "$RUNNER_TEMP/minimal-security-pytest.log"' in minimal_pytest_run
    assert "test_security_cors_rejects_unlisted_origin" in minimal_pytest_run

    (provider_step,) = [step for step in steps if str(step.get("name", "")).startswith("Provider suite passes alone")]
    assert provider_step["if"] == "matrix.name == 'auth-auth0' || matrix.name == 'auth-ory'"
    alone, _, auth0_only = str(provider_step["run"]).partition('if [[ "${{ matrix.name }}" == "auth-auth0" ]]; then')
    assert "test_auth_security.py -v" in alone
    assert "-k 'auth0 or Auth0'" in auth0_only

    # Shipped migration tests check fresh output only when this step enables them.
    (integration_step,) = [
        step for step in steps if step.get("name") == "Generated project passes integration tests with fresh install"
    ]
    assert integration_step["env"] == {"GENERATED_TEMPLATE_EXPECTED": "1"}

    (ory_stack_step,) = [
        step for step in steps if step.get("name") == "Validate generated Ory stack and registration flows"
    ]
    assert ory_stack_step["if"] == "matrix.name == 'auth-ory'"
    assert "./scripts/test-kratos.sh" in str(ory_stack_step["run"])


def test_legacy_update_warning_matches_source_guidance(template_path: Path) -> None:
    """Keep the Copier update message, source selection guides and staged update guidance aligned."""
    config = read_yaml(template_path / "copier.yaml")
    assert " ".join(str(config["_message_before_update"]).split()) == EXPECTED_BEFORE_UPDATE

    # Staging strips the maintainer blocks that hold the selection paragraphs.
    source_root = Path(__file__).resolve().parents[1]
    for name, expected in (("README.md", 1), ("GETTING-STARTED.md", EXPECTED_SOURCE_GETTING_STARTED_WARNINGS)):
        guide = " ".join((source_root / name).read_text(encoding="utf-8").split())
        assert guide.count(LEGACY_WARNING_MARKDOWN) == expected, f"{name}: legacy selection warning"

    staged = " ".join((template_path / "GETTING-STARTED.md").read_text(encoding="utf-8").split())
    assert staged.count(LEGACY_WARNING_MARKDOWN) == 1, "staged GETTING-STARTED.md: legacy update warning"
    staged_getting = (template_path / "GETTING-STARTED.md").read_text(encoding="utf-8")
    staged_section = staged_getting.split("## Updating from Template", 1)[1].split("## Project Structure", 1)[0]
    _assert_snapshot_guidance(staged_section, "staged GETTING-STARTED.md")

    _assert_update_guides_pinned(source_root, "source")
    _assert_update_guides_pinned(template_path, "staged")

    source_getting = (source_root / "GETTING-STARTED.md").read_text(encoding="utf-8")
    source_section = source_getting.split("## Updating from Template", 1)[1].split("## Project Structure", 1)[0]
    _assert_snapshot_guidance(source_section, "source GETTING-STARTED.md")
    configuration = " ".join((source_root / "docs/configuration.rst").read_text(encoding="utf-8").split())
    assert "<../GETTING-STARTED.md#updating-from-template>" in configuration
    assert "published ``copier`` ref is a replaceable snapshot" in configuration
    instances = " ".join((source_root / "INSTANCES.md").read_text(encoding="utf-8").split())
    assert "Updating from Template" in instances
    assert "never force regeneration" in instances


@pytest.mark.parametrize(
    "guidance",
    [
        "```bash\ncopier update --trust --defaults --vcs-ref copier\n```",
        "```bash\ncopier update --vcs-ref=copier --trust\n```",
        "```bash\ncopier update --trust \\\n  --vcs-ref 'copier'\n```",
        "```bash\ncd project && copier update --trust\n```",
        "```\ncopier update\n```",
        "Run `copier update --trust` to update.",
        ".. code-block:: bash\n\n   copier update --defaults --vcs-ref copier --trust\n",
    ],
)
def test_update_guard_rejects_moving_or_missing_ref(guidance: str) -> None:
    """The guard holds for any flag order and for an omitted ref."""
    with pytest.raises(AssertionError, match="unpinned update"):
        _assert_update_commands_pinned(guidance, "sample")


RECORDING_STORAGE_FIXTURE = """
@pytest.fixture
def recording_storage(app):
    storage = AsyncMock()
    app.dependency_overrides[get_storage_service] = lambda: storage
    yield storage
"""


@pytest.mark.parametrize(
    ("example", "message"),
    [
        (
            "async def test_upload(mock_s3_storage, client):\n"
            "    await client.post('/documents', files={'file': ('a.pdf', b'a')})\n"
            "    assert len(mock_s3_storage['uploaded_files']) == 1\n",
            "which the route never calls",
        ),
        (
            "async def test_upload(client):\n"
            "    storage = AsyncMock()\n"
            "    await client.post('/documents', files={'file': ('a.pdf', b'a')})\n"
            "    storage.upload.assert_awaited_once()\n",
            "uploads without installing",
        ),
        (
            "@pytest.fixture\n"
            "def authenticated_s3_client(mock_s3_storage, client):\n"
            "    return lambda method, path, **kwargs: getattr(client, method)(path, **kwargs)\n"
            "\n"
            "async def test_upload(authenticated_s3_client):\n"
            "    await authenticated_s3_client('post', '/documents', files={'file': ('a.pdf', b'a')})\n",
            "uploads without installing",
        ),
        (
            "async def test_upload(client, app):\n"
            "    mock_storage = AsyncMock()\n"
            "    original_override = app.dependency_overrides.get(get_storage_service)\n"
            "    try:\n"
            "        await client.post('/documents', files={'file': ('a.pdf', b'a')})\n"
            "    finally:\n"
            "        if original_override:\n"
            "            app.dependency_overrides[get_storage_service] = original_override\n"
            "        else:\n"
            "            app.dependency_overrides.pop(get_storage_service, None)\n",
            "uploads without installing",
        ),
        (
            "async def test_upload(client, app):\n"
            "    mock_storage = AsyncMock()\n"
            "    await client.post('/documents', files={'file': ('a.pdf', b'a')})\n"
            "    app.dependency_overrides[get_storage_service] = lambda: mock_storage\n",
            "uploads without installing",
        ),
    ],
)
def test_storage_override_check_rejects_uninstalled_doubles(example: str, message: str) -> None:
    """An upload example fails the guide check unless its double reaches the route."""
    with pytest.raises(AssertionError, match=message):
        _assert_upload_examples_install_storage_override([RECORDING_STORAGE_FIXTURE, example], "sample")


REDIRECT_DOWNLOAD_EXAMPLE = """
async def test_download(client, app):
    mock_storage = AsyncMock()
    original_override = app.dependency_overrides.get(get_storage_service)
    app.dependency_overrides[get_storage_service] = lambda: mock_storage
    try:
        with patch("fastapi_template.api.documents.settings.storage_provider", StorageProvider.AZURE):
            response = await client.get("/documents/1", follow_redirects=False)
    finally:
        if original_override:
            app.dependency_overrides[get_storage_service] = original_override
        else:
            app.dependency_overrides.pop(get_storage_service, None)
    assert response.status_code == 302
"""
STORAGE_INSTALL_LINE = "    app.dependency_overrides[get_storage_service] = lambda: mock_storage\n"


def test_download_check_accepts_installed_double() -> None:
    """The redirect example passes while it installs its double before the download."""
    _assert_download_examples_select_provider([REDIRECT_DOWNLOAD_EXAMPLE], "sample")


@pytest.mark.parametrize(
    "example",
    [
        REDIRECT_DOWNLOAD_EXAMPLE.replace(STORAGE_INSTALL_LINE, ""),
        REDIRECT_DOWNLOAD_EXAMPLE.replace(STORAGE_INSTALL_LINE, "").replace(
            "    assert response.status_code == 302\n",
            "    assert response.status_code == 302\n" + STORAGE_INSTALL_LINE,
        ),
    ],
    ids=["restore-only", "installed-after-download"],
)
def test_download_check_rejects_uninstalled_doubles(example: str) -> None:
    """Reading and restoring the override does not route the download to a double."""
    assert "dependency_overrides.get(get_storage_service)" in example
    assert "dependency_overrides[get_storage_service] = original_override" in example
    with pytest.raises(AssertionError, match="expects a redirect without installing"):
        _assert_download_examples_select_provider([example], "sample")


def _guide_without_install(guide: str, example: str) -> str:
    """Drop the override install line from one named example of the guide."""
    head, marker, tail = guide.partition(f"async def {example}(")
    assert marker, f"{example}: not in the guide"
    assert STORAGE_INSTALL_LINE in tail.split("\n```", 1)[0], f"{example}: no inline install to remove"
    return head + marker + tail.replace(STORAGE_INSTALL_LINE, "", 1)


def _guide_fences(guide: str) -> list[str]:
    return re.findall(r"(?ms)^```python\n(.*?)^```", guide)


@pytest.mark.parametrize(
    ("example", "check", "message"),
    [
        (name, check, message)
        for name, downloads in (
            ("test_document_upload_s3_failure", False),
            ("test_blob_download_azure", True),
            ("test_storage_unavailable", False),
            ("test_download_document", True),
            ("test_storage_failure_handling", False),
        )
        for check, message in (
            (_assert_upload_examples_install_storage_override, "uploads without installing"),
            (_assert_download_examples_select_provider, "expects a redirect without installing"),
        )
        if downloads or check is _assert_upload_examples_install_storage_override
    ],
)
def test_storage_checks_fail_when_a_guide_example_loses_its_install(
    example: str,
    check: Callable[[list[str], str], None],
    message: str,
) -> None:
    """Each inline example of the source guide is held to its own install line."""
    guide = (Path(__file__).resolve().parents[1] / "docs/testing_external_services.md").read_text(encoding="utf-8")
    check(_guide_fences(guide), "source")
    mutated = _guide_without_install(guide, example)
    assert mutated.count(STORAGE_OVERRIDE) == guide.count(STORAGE_OVERRIDE) - 1
    with pytest.raises(AssertionError, match=f"{example} {message}"):
        check(_guide_fences(mutated), "source")


def test_storage_override_check_accepts_fixture_and_direct_override() -> None:
    """The check accepts the fixture, a fixture built on it, and an inline override."""
    examples = [
        RECORDING_STORAGE_FIXTURE,
        "@pytest.fixture\n"
        "def mock_services(recording_storage):\n"
        "    return {'storage': recording_storage}\n"
        "\n"
        "async def test_composite(mock_services, client):\n"
        "    await client.post('/documents', files={'file': ('a.pdf', b'a')})\n"
        "    mock_services['storage'].upload.assert_awaited_once()\n",
        "async def test_inline(client, app):\n"
        "    mock_storage = AsyncMock()\n"
        "    app.dependency_overrides[get_storage_service] = lambda: mock_storage\n"
        "    await client.post('/documents', files={'file': ('a.pdf', b'a')})\n",
    ]
    _assert_upload_examples_install_storage_override(examples, "sample")


TOCTREE_ENTRIES = (
    "conventions",
    "architecture",
    "howto_add_feature",
    "decision_log",
    "configuration",
    "DATABASE_POOLING",
    "DEPLOYMENT",
    "PRODUCTION_CHECKLIST",
    "alerting_rules",
    "metrics",
    "resilience_patterns",
    "api",
    "troubleshooting",
)
DEMO_TOCTREE_ENTRIES = (
    "TENANT_ISOLATION",
    "deployment_variants",
    "activity_logging",
    "caching",
    "testing_external_services",
)
INTEGRATION_TOCTREE_ENTRIES = (
    "background_jobs",
    "service_integration_patterns",
    "implementing_email_service",
    "implementing_log_archival",
    "implementing_reports",
    "copier_auth_configuration",
)


def test_source_toctrees_list_every_entry(tmp_path: Path) -> None:
    """Profile markers must not end a toctree early in the runnable source build."""
    index = (Path(__file__).resolve().parents[1] / "docs/index.rst").read_text(encoding="utf-8")
    documents = [
        entry
        for entry in (*TOCTREE_ENTRIES, *DEMO_TOCTREE_ENTRIES, *INTEGRATION_TOCTREE_ENTRIES)
        if not entry.startswith("../")
    ]
    srcdir = tmp_path / "docs"
    srcdir.mkdir()
    (srcdir / "conf.py").write_text("", encoding="utf-8")
    (srcdir / "index.rst").write_text(index, encoding="utf-8")
    for document in documents:
        (srcdir / f"{document}.rst").write_text(f"{document}\n{'=' * len(document)}\n", encoding="utf-8")

    build = subprocess.run(
        [sys.executable, "-m", "sphinx", "-b", "dummy", str(srcdir), str(tmp_path / "out")],
        capture_output=True,
        text=True,
        check=False,
    )

    assert build.returncode == 0, build.stderr
    assert "isn't included in any toctree" not in build.stderr, build.stderr


def test_grafana_dashboard_matches_exported_metrics() -> None:
    """Keep the source dashboard, alert example and exporter in sync."""
    root = Path(__file__).resolve().parents[1]
    package = root / "fastapi_template"
    metric_names = _assert_grafana_dashboard(
        root,
        package,
        "source",
        True,
        "{{ project_slug }}",
    )
    _assert_slow_database_alert(root, metric_names)

    dashboard_value = json.loads((root / "k8s/grafana-dashboard.json").read_text(encoding="utf-8"))
    assert isinstance(dashboard_value, dict)
    dashboard = cast(dict[str, object], dashboard_value)
    stale_bucket_dashboard = copy.deepcopy(dashboard)
    stale_panels = cast(list[dict[str, object]], stale_bucket_dashboard["panels"])
    database_panel = next(panel for panel in stale_panels if panel.get("id") == GRAFANA_DATABASE_QUERY_PANEL_ID)
    database_targets = cast(list[dict[str, object]], database_panel["targets"])
    database_targets[0]["expr"] = (
        'histogram_quantile(0.95, sum(rate(db_query_duration_seconds_bucket{job="$job"}[5m])) by (le))'
    )
    with pytest.raises(AssertionError, match=r"source panel 13 refId A"):
        _assert_grafana_dashboard_document(
            stale_bucket_dashboard,
            "source",
            True,
            "{{ project_slug }}",
            metric_names,
        )

    extra_target_dashboard = copy.deepcopy(dashboard)
    extra_panels = cast(list[dict[str, object]], extra_target_dashboard["panels"])
    service_panel = next(panel for panel in extra_panels if panel.get("id") == GRAFANA_SERVICE_STATUS_PANEL_ID)
    service_targets = cast(list[object], service_panel["targets"])
    service_targets.append({"expr": "unregistered_metric", "refId": "B"})
    with pytest.raises(AssertionError, match=r"source panel 2 refId B expression 'unregistered_metric'"):
        _assert_grafana_dashboard_document(
            extra_target_dashboard,
            "source",
            True,
            "{{ project_slug }}",
            metric_names,
        )

    extra_variable_dashboard = copy.deepcopy(dashboard)
    templating = cast(dict[str, list[object]], extra_variable_dashboard["templating"])
    templating["list"].append(
        {"name": "handler", "type": "query", "query": "label_values(http_requests_total, handler)"}
    )
    with pytest.raises(AssertionError, match="dashboard variables"):
        _assert_grafana_dashboard_document(
            extra_variable_dashboard,
            "source",
            True,
            "{{ project_slug }}",
            metric_names,
        )

    annotation_dashboard = copy.deepcopy(dashboard)
    annotations = cast(dict[str, list[object]], annotation_dashboard["annotations"])
    annotations["list"].append({"name": "restarts", "expr": "changes(http_requests_total[5m])"})
    with pytest.raises(AssertionError, match="dashboard annotations"):
        _assert_grafana_dashboard_document(
            annotation_dashboard,
            "source",
            True,
            "{{ project_slug }}",
            metric_names,
        )


def _assert_profile_compose_provider_environment(destination: Path, profile: str) -> None:
    deployment_doc = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    compose_example = re.search(
        r"### 2\. Create docker-compose\.prod\.yml\s+```yaml\s+(.*?)\s+```",
        deployment_doc,
        re.DOTALL,
    )
    assert compose_example is not None
    compose = yaml.safe_load(compose_example.group(1))
    assert isinstance(compose, dict)
    services = cast(dict[str, object], compose["services"])
    api = cast(dict[str, object], services["api"])
    environment = cast(list[object], api["environment"])
    provider_variables = (
        "AUTH_PROVIDER_AUDIENCE",
        "KEYCLOAK_CLIENT_ID",
        "KEYCLOAK_CLIENT_SECRET",
    )
    keys = [str(entry).split("=", 1)[0] for entry in environment]
    if profile in INTEGRATION_PROFILES:
        for variable in provider_variables:
            assert keys.count(variable) == 1
            assert variable in environment
    else:
        for variable in provider_variables:
            assert variable not in keys
        for variable in ("KEYCLOAK_CLIENT_ID", "KEYCLOAK_CLIENT_SECRET"):
            assert variable not in deployment_doc


@pytest.mark.parametrize("profile", PROFILES)
def test_rendered_profile_changes_code_dependencies_tests_docs_and_deployment(
    profile: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Check rendered files and parsed deployment references for each answer."""
    destination = tmp_path / f"project-{profile}"
    result = copy_project(
        template_path,
        destination,
        profile=None if profile == "standalone" else profile,
    )
    assert_copy_succeeded(result, profile)

    package = destination / "test_project"
    _assert_grafana_dashboard(
        destination,
        package,
        profile,
        profile in DEMO_PROFILES,
        "test_project",
    )
    if profile == "minimal":
        checklist = (destination / "docs/PRODUCTION_CHECKLIST.md").read_text(encoding="utf-8")
        assert "`uv run pytest`" in checklist
        assert 'uv run pytest -v -k "security or sql_injection or xss or auth" --no-cov' in checklist.splitlines()

        project_config = tomllib.loads((destination / "pyproject.toml").read_text(encoding="utf-8"))
        tool_config = cast(dict[str, object], project_config["tool"])
        pytest_config = cast(dict[str, object], tool_config["pytest"])
        pytest_options = cast(dict[str, object], pytest_config["ini_options"])
        addopts = shlex.split(str(pytest_options["addopts"]))
        assert "--cov=test_project" in addopts
        assert "--cov-fail-under=90" in addopts
        assert "--no-cov" not in addopts

    # The generated project's end-of-file hook rejects extra blank lines.
    dashboard_text = (destination / "k8s/grafana-dashboard.json").read_text(encoding="utf-8")
    assert dashboard_text.startswith("{")
    assert dashboard_text.endswith("}\n")
    assert not dashboard_text.endswith("\n\n")
    _assert_profile_package_files(destination, package, profile)
    _assert_profile_support_files(destination, profile)
    _assert_profile_dependencies(destination, profile)
    _assert_profile_dotenv_sections(destination, profile)
    _assert_profile_compose_provider_environment(destination, profile)
    _assert_profile_gateway_trust(destination, profile)
    _assert_profile_runtime_source(package, profile)
    _assert_profile_postgres_references(destination, profile)
    _assert_profile_toctrees(destination, profile)
    _assert_profile_architecture(destination, profile)
    _assert_profile_readme_endpoints(destination, profile)
    _assert_profile_readme_claims(destination, profile)
    _assert_schema_and_test_claims(destination, profile)
    _assert_profile_documentation(destination, profile)
    _assert_configuration_reference(destination, profile)
    _assert_profile_production_guidance(destination, profile)
    _assert_gateway_identity_header_guidance(destination, profile)
    _assert_ory_cors_guidance(destination, profile)
    _assert_profile_guide_metrics(destination, profile)
    _assert_profile_guide_imports(destination, profile)
    _assert_profile_summary(result, profile)


@pytest.mark.parametrize("profile", PROFILES)
def test_rendered_start_launcher_accepts_only_shipped_factory_targets(
    profile: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Every rendered launcher dispatches only to factories shipped by its profile."""
    destination = tmp_path / f"start-{profile}"
    result = copy_project(template_path, destination, profile=None if profile == "standalone" else profile)
    assert_copy_succeeded(result, profile)

    launcher = destination / "scripts" / "start.sh"
    source = launcher.read_text(encoding="utf-8")
    image_command = "exec /app/.venv/bin/uvicorn "
    assert source.count(image_command) == 1
    stub = tmp_path / f"uvicorn-{profile}"
    stub.write_text("#!/bin/sh\nprintf '<%s>\\n' \"$@\"\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | 0o100)
    launcher_copy = tmp_path / f"start-{profile}.sh"
    launcher_copy.write_text(source.replace(image_command, f"exec {shlex.quote(str(stub))} "), encoding="utf-8")
    environment = os.environ.copy()
    environment["PROJECT_SLUG"] = "test_project"

    def run_target(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(launcher_copy), *arguments],
            cwd=destination,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    default = run_target()
    assert default.returncode == 0, default.stderr
    assert default.stdout.splitlines()[0] == "<test_project.main:app>"

    available_targets = {"operator"} if profile in INTEGRATION_PROFILES else set()
    if profile == "ory":
        available_targets.add("machine")
    expected_factories = {
        "operator": "test_project.operator_api:create_operator_app",
        "machine": "test_project.machine_api:create_machine_app",
    }
    for target, factory in expected_factories.items():
        selected = run_target(target)
        if target in available_targets:
            assert selected.returncode == 0, selected.stderr
            assert selected.stdout.splitlines()[:2] == [f"<{factory}>", "<--factory>"]
        else:
            assert selected.returncode == COMMAND_ERROR_EXIT_CODE
            assert selected.stdout == ""
            assert f"Unknown application target: {target}" in selected.stderr

    if profile in INTEGRATION_PROFILES:
        imported = subprocess.run(
            [sys.executable, "-c", "import test_project.tests.integration.test_private_entrypoints"],
            cwd=destination,
            capture_output=True,
            text=True,
            check=False,
        )
        assert imported.returncode == 0, imported.stdout + imported.stderr
        uv = shutil.which("uv")
        assert uv is not None, "uv executable is required for generated profile lint checks"
        linted = subprocess.run(
            [
                uv,
                "run",
                "--project",
                str(Path(__file__).resolve().parents[1]),
                "ruff",
                "check",
                "--config",
                str(destination / "pyproject.toml"),
                str(destination / "test_project/tests/integration/test_private_entrypoints.py"),
            ],
            cwd=destination,
            capture_output=True,
            text=True,
            check=False,
        )
        assert linted.returncode == 0, linted.stdout + linted.stderr


def _generated_kratos_config(destination: Path) -> dict[str, object]:
    manifest = read_yaml(destination / "k8s/kratos-config.yaml")
    data = cast(dict[str, object], manifest["data"])
    config = yaml.safe_load(str(data["kratos.yaml"]))
    assert isinstance(config, dict)
    return cast(dict[str, object], config)


def _assert_ory_browser_contract(destination: Path, origins: list[str]) -> None:
    """Check Copier-rendered shipped defaults, before custom deployment edits."""
    kratos = _generated_kratos_config(destination)
    serve = cast(dict[str, object], kratos["serve"])
    public = cast(dict[str, object], serve["public"])
    cors = cast(dict[str, object], public["cors"])
    assert kratos["version"] == "v26.2.0"
    assert public["base_url"] == "https://ory-gateway.test:8444/"
    assert cors["allowed_origins"] == origins
    assert cors["allow_credentials"] is True

    selfservice = cast(dict[str, object], kratos["selfservice"])
    assert selfservice["allowed_return_urls"] == origins
    assert selfservice["default_browser_return_url"] == f"{origins[0]}/"
    flows = cast(dict[str, object], selfservice["flows"])
    for name in ("error", "settings", "recovery", "verification", "login", "registration"):
        flow = cast(dict[str, object], flows[name])
        assert flow["ui_url"] == f"{origins[0]}/{name}"
    registration = cast(dict[str, object], flows["registration"])
    assert registration["enabled"] is False
    assert registration["style"] == "profile_first"
    logout = cast(dict[str, object], flows["logout"])
    logout_after = cast(dict[str, object], logout["after"])
    assert logout_after["default_browser_return_url"] == f"{origins[0]}/login"
    cookie = cast(dict[str, object], cast(dict[str, object], kratos["session"])["cookie"])
    assert "domain" not in cookie
    assert "secure" not in cookie
    assert cookie["same_site"] == "Lax"


def _assert_ory_compose_contract(destination: Path) -> None:
    compose = read_yaml(destination / "compose.kratos.yaml")
    services = cast(dict[str, object], compose["services"])
    networks = cast(dict[str, object], compose["networks"])
    assert cast(dict[str, object], networks["operator-internal"])["internal"] is True
    assert cast(dict[str, object], networks["machine-internal"])["internal"] is True
    for service in ("kratos", "kratos-migrate"):
        assert cast(dict[str, object], services[service])["image"] == "oryd/kratos:v26.2.0"
    assert cast(dict[str, object], services["oathkeeper"])["image"] == "oryd/oathkeeper:v26.2.0"
    secrets = cast(dict[str, object], compose["secrets"])
    assert secrets["oathkeeper-jwks"] == {"environment": "OATHKEEPER_JWKS"}
    assert secrets["oathkeeper-runtime-config"] == {"environment": "OATHKEEPER_RUNTIME_CONFIG"}
    assert secrets["kratos-runtime-config"] == {"environment": "KRATOS_RUNTIME_CONFIG"}
    edge_service = cast(dict[str, object], services["ory-edge"])
    assert edge_service["image"] == "haproxy:3.2.29-alpine"
    assert edge_service["ports"] == [
        "127.0.0.1:${ORY_EDGE_PORT:-8443}:${ORY_EDGE_PORT:-8443}",
        "127.0.0.1:${KRATOS_PORT:-8444}:${KRATOS_PORT:-8444}",
    ]
    assert all("ports" not in cast(dict[str, object], services[name]) for name in ("kratos", "kratos-migrate"))
    kratos_service = cast(dict[str, object], services["kratos"])
    assert kratos_service["command"] == ["serve", "-c", "/run/secrets/kratos.yaml", "--watch-courier"]
    assert kratos_service["secrets"] == [{"source": "kratos-runtime-config", "target": "kratos.yaml"}]
    kratos_volumes = cast(list[str], kratos_service["volumes"])
    assert all("/etc/config/kratos.yaml" not in volume for volume in kratos_volumes)
    migration_service = cast(dict[str, object], services["kratos-migrate"])
    assert "secrets" not in migration_service
    migration_volumes = cast(list[str], migration_service["volumes"])
    assert any(volume.endswith("/kratos.yaml:/etc/config/kratos.yaml:ro") for volume in migration_volumes)
    _assert_ory_compose_app_services(services)
    _assert_ory_upstream_recipe(destination)
    _assert_ory_cutover_guide(destination)


def _assert_ory_compose_app_services(services: dict[str, object]) -> None:
    """Check app listener commands, network-facing settings, and callback secrets."""
    app_service = cast(dict[str, object], services["fastapi-template"])
    app_environment = cast(dict[str, object], app_service["environment"])
    gateway_operator = cast(dict[str, object], services["gateway-operator"])
    operator_environment = cast(dict[str, object], gateway_operator["environment"])
    console_service = cast(dict[str, object], services["operator-api"])
    machine_service = cast(dict[str, object], services["machine-api"])
    postgres_service = cast(dict[str, object], services["postgres"])
    edge_service = cast(dict[str, object], services["ory-edge"])
    console_environment = cast(dict[str, object], console_service["environment"])
    machine_environment = cast(dict[str, object], machine_service["environment"])
    assert "ports" not in app_service
    assert "ports" not in cast(dict[str, object], services["oathkeeper"])
    assert console_service["image"] == app_service["image"] == machine_service["image"]
    assert console_service["profiles"] == ["console"]
    assert console_service["command"] == ["sh", "scripts/start.sh", "operator"]
    assert machine_service["command"] == ["sh", "scripts/start.sh", "machine"]
    assert gateway_operator["profiles"] == ["operator"]
    assert gateway_operator["entrypoint"] == [
        "/app/.venv/bin/python",
        "-m",
        "ory_validation.gateway_operator",
    ]
    assert operator_environment == {"KRATOS_ADMIN_URL": "http://kratos:4434"}
    assert not {"depends_on", "ports", "volumes", "secrets"} & set(gateway_operator)
    assert "ports" not in console_service
    assert "ports" not in machine_service
    assert set(cast(list[str], postgres_service["networks"])) == {
        "default",
        "operator-internal",
        "machine-internal",
    }
    assert set(cast(list[str], console_service["networks"])) == {"operator-internal"}
    assert set(cast(list[str], machine_service["networks"])) == {"machine-internal"}
    assert set(cast(dict[str, object], edge_service["networks"])) == {"default"}
    assert "volumes" not in app_service
    assert "volumes" not in console_service
    assert "volumes" not in machine_service
    assert app_environment["PROJECT_SLUG"] == "ory_validation"
    assert app_environment["KRATOS_ADMIN_URL"] == "http://kratos:4434"
    token_name = "GATEWAY" + "_POLICY_TOKEN"
    registration_env_key = KRATOS_REGISTRATION_ENV_KEY
    assert token_name not in app_environment
    assert registration_env_key not in app_environment
    assert token_name not in console_environment
    assert registration_env_key not in console_environment
    assert machine_environment[token_name] == "${" + token_name + ":?Set " + token_name + "}"
    assert machine_environment[registration_env_key] == (
        "${" + registration_env_key + ":?Set " + registration_env_key + "}"
    )
    assert machine_environment["PROJECT_SLUG"] == "ory_validation"
    assert machine_environment["KRATOS_ADMIN_URL"] == "http://kratos:4434"
    oathkeeper_environment = cast(dict[str, object], cast(dict[str, object], services["oathkeeper"])["environment"])
    assert token_name not in oathkeeper_environment
    assert registration_env_key not in oathkeeper_environment
    assert app_environment["TRUST_GATEWAY_IDENTITY_HEADERS"] == "true"
    assert app_environment["OATHKEEPER_JWKS_URL"] == "http://oathkeeper:4456/.well-known/jwks.json"
    assert app_environment["OATHKEEPER_ISSUER"] == "http://oathkeeper:4456/"
    assert app_environment["OATHKEEPER_AUDIENCE"] == "api"


def _assert_ory_upstream_recipe(destination: Path) -> None:
    guide = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    recipe = guide.split("#### Protecting another upstream", 1)[1]
    recipe = recipe.split("**Migrating existing upstream rules.**", 1)[0]
    normalized_recipe = " ".join(recipe.split())
    templated = ("X-User-ID", "X-Email", "X-Name-First", "X-Name-Last")
    assert all(f"``{header}``" in normalized_recipe.split("templates", 1)[0] for header in templated)
    # The launcher rejects a rule that leaves any of these out.
    blanked = "``X-User-Role``, ``X-Service-ID``, ``Authorization``, ``Cookie`` and ``X-Session-Token``"
    assert f"set {blanked} to empty strings" in normalized_recipe


def _assert_ory_cutover_guide(destination: Path) -> None:
    guide = (destination / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    upgrade = guide.split("#### Compose cut-over", 1)[1].split("#### Protecting another upstream", 1)[0]
    normalized_upgrade = " ".join(upgrade.split())
    launcher = "./scripts/prepare-kratos.sh --run --project-name fastapi-ory"
    ordered_commands = (
        f"{launcher} build fastapi-template",
        f"{launcher} run --rm -T --no-deps app-migrate",
        f"{launcher} run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator enroll api",
        f"{launcher} run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL "
        "gateway-operator adopt <kratos-identity-uuid>",
        f"{launcher} run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL "
        "gateway-operator map-user <subject-uuid> --user-id <application-user-uuid>",
        f"{launcher} up --detach --wait --wait-timeout 90 --no-deps postgres",
        f"{launcher} up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api",
        f"{launcher} up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge",
    )
    assert all(command in normalized_upgrade for command in ordered_commands)
    build, migrate, enroll, adopt, mapping, postgres_ready, machine_ready, switch = map(
        normalized_upgrade.index, ordered_commands
    )
    stop = normalized_upgrade.index("stop oathkeeper fastapi-template")
    reopen = normalized_upgrade.index("Reopen traffic")
    # Enrollment and adoption are staged while the old release serves, so they precede the stop.
    assert build < migrate < enroll < adopt < stop < mapping < postgres_ready < machine_ready < switch < reopen
    assert normalized_upgrade.index("keep-out steps") < normalized_upgrade.index(
        "restore the previous application image"
    )
    assert normalized_upgrade.index("mapping review") < normalized_upgrade.index(
        "restore the previous application image"
    )

    rollback = normalized_upgrade.split("#### Rollback if the candidate fails", 1)[1].split("#### ", 1)[0]
    rollback_source = upgrade.split("#### Rollback if the candidate fails", 1)[1].split("#### ", 1)[0]
    restore = rollback.index("export FASTAPI_IMAGE=<preserved-old-image-tag>")
    assert (
        rollback.index(
            f"{launcher} run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL "
            "gateway-operator deactivate <subject-uuid>"
        )
        < restore
    )
    assert rollback.index("--entrypoint /app/.venv/bin/python gateway-operator - <kratos-identity-uuid>") < restore
    assert "./scripts/prepare-kratos.sh --run --project-name fastapi-ory" in rollback[restore:]
    assert (
        "Before restoring either pre-policy Compose topology, complete the mapping review and keep-out actions"
        in " ".join(rollback.split())
    )
    _assert_ory_restore_guide(rollback_source)
    # The exports die with the shell; candidate values persisted after the switch must go before traffic returns.
    persist = rollback.index("change them in the deployment's persistent environment", restore)
    retag_back = rollback.index("docker tag <preserved-old-image-tag> fastapi-kratos-api:local", persist)
    assert retag_back < rollback.index("then reopen traffic")
    # A build or an exec here would overwrite the candidate tooling or need a running candidate.
    assert "--build" not in rollback
    assert "exec -T fastapi-template" not in rollback
    assert "KRATOS_REGISTRATION_TOKEN" in normalized_upgrade[:build]
    _assert_ory_registration_credential_guide(guide)


def _assert_ory_registration_credential_guide(guide: str) -> None:
    """Both services switch together on every path, because one token is accepted at a time."""
    normalized = " ".join(guide.split())
    launcher = "./scripts/prepare-kratos.sh --run --project-name fastapi-ory"
    section = normalized.split("#### Registration callback credential and rollout", 1)[1]
    section = section.split("The preparation check rejects", 1)[0]
    pause, first_upgrade = section.split("##### First upgrade from an uncredentialed callback", 1)
    for release_class in (
        "same release selection for pause, resume, probe and rollback",
        "a split release has",
        "a credentialed unsplit release has",
        "a policy-era unsplit release has",
        "a pre-policy release with oathkeeper, including release ``3231758``",
        "a pre-policy release without oathkeeper",
    ):
        assert release_class in pause.lower(), release_class
    # A restart reruns Kratos on the input it already has: the pause re-renders it or recreates the container.
    assert "render the edited source into the protected Secret or mount again" in pause
    assert f"{launcher} \\ up --detach --no-deps --force-recreate kratos" in pause
    previous_recreate = "docker compose --project-name fastapi-ory --file compose.kratos.yaml \\ "
    assert f"{previous_recreate}up --detach --no-deps --force-recreate kratos" in pause
    assert f"{launcher} \\ up --detach --no-deps --force-recreate kratos" in pause
    assert f"{launcher} --file <override-file> \\ up --detach --no-deps --force-recreate kratos" in pause
    for term in ("/self-service/registration/api", "/self-service/registration/browser", "self_service_flow_disabled"):
        assert term in pause, term
    # A moved KRATOS_CONFIG_DIR holds a CA the running edge never loaded: the check reads the edge's own mount.
    locate = pause.index("""docker inspect fastapi-ory-ory-edge-1 | grep '"Source": .*/ory-edge\\.pem"'""")
    assert locate < pause.index("curl --cacert <edge-config-dir>/ory-edge-ca.pem")
    assert "<kratos-config-dir>" not in normalized
    assert f"{launcher} \\ up --detach --no-deps --force-recreate ory-edge" in pause
    # Preparation needs inputs that the plain Compose commands above it do not.
    renew = pause.split("Preparation also needs", 1)[1].split("Before you resume registration", 1)[0]
    for name in ("OATHKEEPER_JWKS", "ORY_EDGE_PORT", "KRATOS_PORT"):
        assert f"``{name}``" in renew, name
    edge = normalized.split("### Gateway edge", 1)[1].split("### Live gateway gates", 1)[0]
    assert "the directory it was created with" in edge
    first_upgrade, rotation = first_upgrade.split("##### Rotating the registration token", 1)
    rotation, _ = rotation.split("##### Rolling back the registration credential", 1)
    _assert_ory_first_upgrade_guide(first_upgrade, launcher)
    _assert_ory_registration_pause_resume_guide(pause, rotation, launcher)
    raw_registration = guide.split("#### Registration callback credential and rollout", 1)[1]
    raw_registration = raw_registration.split("The preparation check rejects", 1)[0]
    raw_rotation = raw_registration.split("##### First upgrade from an uncredentialed callback", 1)[1]
    raw_rotation = raw_rotation.split("##### Rotating the registration token", 1)[1]
    raw_registration_rollback = raw_rotation.split("##### Rolling back the registration credential", 1)[1]
    _assert_ory_registration_rollback_verification(raw_registration_rollback)
    assert "old credential available" not in section
    # Kratos serves a rendered copy, so an edited ConfigMap alone leaves the old allowlist and return URLs.
    assert "roll out the updated Kratos ConfigMap" not in normalized
    origins = normalized.split("For an existing Ory project, changing", 1)[1]
    origins = origins.split("The isolated Compose reference stack", 1)[0]
    for term in ("render the edited `kratos.yaml`", "protected Secret or mount", "restart Kratos"):
        assert term in origins, term
    # The edge renders the trusted origins and the application reads them, so all three are recreated.
    assert f"{launcher} \\ up --detach --no-deps --force-recreate fastapi-template kratos ory-edge" in origins
    policy_rotation = normalized.split("#### Rotating credentials and removing an operator", 1)[1].split(
        "To rotate an operator password", 1
    )[0]
    assert "machine-api and Oathkeeper" in policy_rotation
    assert (
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api oathkeeper"
        in policy_rotation
    )
    assert "machine-api Secret" in policy_rotation
    assert "application secret" not in policy_rotation
    assert "fastapi-template" not in policy_rotation
    _assert_ory_kubernetes_process_settings(normalized)


def _assert_ory_registration_pause_resume_guide(
    pause: str,
    rotation: str,
    launcher: str,
) -> None:
    """Keep pause and resume instructions aligned across supported release generations."""
    # Policy-era releases still need the launcher for Oathkeeper's runtime secret.
    policy_pause = pause.split("A policy-era release without registration credentials", 1)[1].split("```bash", 1)[0]
    for name in ("OATHKEEPER_JWKS", "GATEWAY_POLICY_TOKEN", "KRATOS_CONFIG_DIR"):
        assert f"``{name}``" in policy_pause, name
    pre_policy_oathkeeper_pause = pause.split("A pre-policy release with Oathkeeper has no", 1)[1].split(
        "On a pre-policy release without Oathkeeper", 1
    )[0]
    for name in (
        "OATHKEEPER_JWKS",
        "FASTAPI_IMAGE",
        "KRATOS_CONFIG_DIR",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "SECRETS_COOKIE",
        "SECRETS_CIPHER",
        "KRATOS_PORT",
        "ORY_EDGE_PORT",
    ):
        assert f"``{name}``" in pre_policy_oathkeeper_pause, name
    assert "3231758" in pre_policy_oathkeeper_pause
    assert "both callback tokens unset" in pre_policy_oathkeeper_pause
    assert f"{launcher} \\ up --detach --no-deps --force-recreate kratos" in pause
    pre_policy_pause = pause.split("On a pre-policy release without Oathkeeper", 1)[1].split("```bash", 1)[0]
    assert "non-default ``KRATOS_PORT`` as the serving release uses it" in pause
    assert "direct Compose" in pre_policy_pause
    resume = pause.split("To resume, reverse the pause", 1)[1].split("After you resume", 1)[0]
    assert "On a policy-era unsplit release without registration credentials" in resume
    assert "On a pre-policy release with Oathkeeper" in resume
    assert "--file <override-file>" in resume
    assert "OATHKEEPER_JWKS" in resume
    assert "KRATOS_PORT" in resume
    assert "ORY_EDGE_PORT" in resume
    assert (
        "a policy-era or pre-policy release without a registration credential has no credential-status probe"
        in pause.lower()
    )
    rotation_command = (
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api kratos"
    )
    assert rotation_command in rotation


def _assert_ory_kubernetes_process_settings(guide: str) -> None:
    """Keep Kubernetes settings scoped to the listener that needs each value."""
    kubernetes = guide.split("#### Kubernetes cut-over", 1)[1].split("#### Compose cut-over", 1)[0]
    for term in (
        "KRATOS_REGISTRATION_TOKEN",
        "__KRATOS_REGISTRATION_TOKEN__",
        "Kratos's ``--config``",
        "OATHKEEPER_AUDIENCE=api",
        "TRUST_GATEWAY_IDENTITY_HEADERS=true",
        "receives neither callback token",
        "do not give it partial Oathkeeper JWT settings",
    ):
        assert term in kubernetes, term
    public_settings = kubernetes.split("The public API receives", 1)[1].split("The optional operator API", 1)[0]
    machine_settings = kubernetes.split("The machine API receives", 1)[1].split("Oathkeeper receives", 1)[0]
    operator_settings = kubernetes.split("The optional operator API receives", 1)[1].split(
        "The machine API receives", 1
    )[0]
    assert "GATEWAY_POLICY_TOKEN" not in public_settings
    assert "KRATOS_REGISTRATION_TOKEN" not in public_settings
    assert "TRUST_GATEWAY_IDENTITY_HEADERS=true" in public_settings
    assert "GATEWAY_POLICY_TOKEN" in machine_settings
    assert "KRATOS_REGISTRATION_TOKEN" in machine_settings
    assert "OATHKEEPER_AUDIENCE" not in machine_settings
    assert "GATEWAY_POLICY_TOKEN" not in operator_settings
    assert "KRATOS_REGISTRATION_TOKEN" not in operator_settings


def _assert_ory_first_upgrade_guide(first_upgrade: str, launcher: str) -> None:
    """The first upgrade builds, migrates, then switches what the serving release needs."""
    pause = first_upgrade.index("Pause registration")
    switch = first_upgrade.index("Switch ``machine-api`` and Kratos together")
    assert pause < switch
    postgres_network = first_upgrade.index(f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-deps postgres")
    machine_start = first_upgrade.index(
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api"
    )
    caller_switch = first_upgrade.index(
        f"{launcher} \\ up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge"
    )
    assert postgres_network < machine_start < caller_switch
    historical_upgrade = first_upgrade.split("Older releases without the private machine service", 1)[1]
    historical_switch = "up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge"
    assert f"{launcher} \\ {historical_switch}" in historical_upgrade
    # A release with no gateway policy is sent to the cut-over before any command can migrate its database.
    before_commands = first_upgrade.split("```bash", 1)[0]
    pre_policy = before_commands.split("``GATEWAY_POLICY_TOKEN``, it predates the gateway policy", 1)[1]
    assert "run no command from this section" in pre_policy
    assert 'Follow "Compose cut-over" below' in pre_policy
    # The switches pass --no-deps, so the new image is built and migrated by hand before either one.
    build = first_upgrade.index(f"{launcher} build fastapi-template")
    migrate = first_upgrade.index(f"{launcher} run --rm -T --no-deps app-migrate")
    assert build < migrate < postgres_network < machine_start < caller_switch


def _assert_ory_credential_rollback_guide(rollback: str, launcher: str) -> None:
    """Restore each historical service inventory through the runtime secret owner."""
    normalized_rollback = " ".join(rollback.split())
    assert "A split release and a policy-era unsplit release still enforce gateway policy" in normalized_rollback
    assert "skip the pre-policy account deactivation steps below" in normalized_rollback
    assert "For a pre-policy target only, complete the mapping review and keep-out steps" in normalized_rollback
    split = rollback.split("- To a split release that has the credential:", 1)[1].split(
        "- To an unsplit release that had registration credentials:", 1
    )[0]
    split_command = (
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-build --no-deps "
        "--force-recreate machine-api fastapi-template oathkeeper kratos"
    )
    assert split_command in split
    assert "old policy and registration tokens" in split

    unsplit_credentialed = rollback.split("- To an unsplit release that had registration credentials:", 1)[1].split(
        "- To an unsplit policy-era release without registration credentials:", 1
    )[0]
    unsplit_credentialed_command = (
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-build --no-deps "
        "--force-recreate fastapi-template oathkeeper kratos"
    )
    assert unsplit_credentialed_command in unsplit_credentialed
    assert "old policy and registration tokens" in unsplit_credentialed
    assert "machine-api" not in unsplit_credentialed_command

    unsplit_policy = rollback.split("- To an unsplit policy-era release without registration credentials:", 1)[
        1
    ].split("- A pre-policy release without Oathkeeper", 1)[0]
    unsplit_policy_command = (
        f"{launcher} \\ up --detach --wait --wait-timeout 90 --no-build --no-deps "
        "--force-recreate fastapi-template oathkeeper kratos"
    )
    assert unsplit_policy_command in unsplit_policy
    assert "old policy token" in unsplit_policy
    assert "OATHKEEPER_JWKS" in unsplit_policy
    assert "do not set a registration token" in unsplit_policy
    assert "machine-api" not in unsplit_policy_command

    pre_policy = rollback.split("- A pre-policy release without Oathkeeper", 1)[1].split(
        "The ``export`` lines change only this shell.", 1
    )[0]
    pre_policy_command = pre_policy.split("```bash", 1)[1].split("```", 1)[0]
    assert "docker compose --project-name fastapi-ory --file compose.kratos.yaml" in pre_policy_command
    assert (
        "--wait --wait-timeout 90 --no-build --no-deps --force-recreate fastapi-template kratos" in pre_policy_command
    )
    assert "oathkeeper" not in pre_policy_command
    assert "machine-api" not in pre_policy_command

    # Exported values die with the shell, so restored persistent values precede traffic resumption.
    persist = rollback.index(
        "set ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` in the deployment's persistent environment"
    )
    assert rollback.rindex("--force-recreate machine-api fastapi-template oathkeeper kratos") < persist
    assert persist < rollback.rindex("before you resume registration")
    assert "or remove them if the restored release used the defaults" in rollback[persist:]


def _bash_block_after(source: str, marker: str) -> str:
    """Read one actual fenced shell command following a guide marker."""
    after = source.split(marker, 1)[1]
    fence = chr(96) * 3
    match = re.search(
        re.escape(fence) + r"bash\s*\n(.*?)\n\s*" + re.escape(fence),
        after,
        flags=re.DOTALL,
    )
    assert match is not None, marker
    return textwrap.dedent(match.group(1))


def _restore_service_names(command: str) -> tuple[str, ...]:
    """Parse service inventory and safety flags from an embedded restore command."""
    normalized = re.sub(r"\\\s*\n\s*", " ", command)
    tokens = shlex.split(normalized)
    up = tokens.index("up")
    for flag in ("--wait", "--wait-timeout", "90", "--no-build", "--no-deps", "--force-recreate"):
        assert flag in tokens[up:], (flag, tokens)
    return tuple(tokens[tokens.index("--force-recreate", up) + 1 :])


def _run_restore_command_cases(
    command: str,
    required_inputs: tuple[str, ...],
    available_services: tuple[str, ...],
) -> None:
    """Execute the documented shell block against command stubs and fail closed on omissions."""
    with tempfile.TemporaryDirectory(prefix="restore-guide-") as temporary:
        root = Path(temporary)
        bin_dir = root / "bin"
        scripts_dir = root / "scripts"
        bin_dir.mkdir()
        scripts_dir.mkdir()
        capture = root / "compose-services.txt"
        (bin_dir / "docker").write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "${1:-}" = image ]; then exit 0; fi\n'
            '[ "${1:-}" = compose ] || exit 2\n'
            "shift\n"
            'while [ $# -gt 0 ] && [ "$1" != --force-recreate ]; do shift; done\n'
            "[ $# -gt 1 ] || exit 3\n"
            "shift\n"
            'for requested in "$@"; do\n'
            '  case " ${RESTORE_AVAILABLE_SERVICES:-} " in *" $requested "*) ;; *) exit 4 ;; esac\n'
            "done\n"
            'printf \'%s\\n\' "$@" > "$RESTORE_CAPTURE"\n',
            encoding="utf-8",
        )
        (scripts_dir / "prepare-kratos.sh").write_text(
            '#!/bin/sh\nset -eu\n[ "${1:-}" = --run ] || exit 2\nshift\nexec docker compose "$@"\n',
            encoding="utf-8",
        )
        (bin_dir / "docker").chmod(0o755)
        (scripts_dir / "prepare-kratos.sh").chmod(0o755)
        bash = shutil.which("bash")
        assert bash is not None

        runnable = command.replace(
            "export FASTAPI_IMAGE=<preserved-old-image-tag>", "export FASTAPI_IMAGE=old-image:fixture"
        ).replace("export KRATOS_CONFIG_DIR=<preserved-old-config-directory>", "export KRATOS_CONFIG_DIR=/old/config")
        assigned = set(re.findall(r"(?m)^\s*export\s+([A-Z_][A-Z0-9_]*)=", runnable))

        def environment(services: tuple[str, ...]) -> dict[str, str]:
            result = os.environ | {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "RESTORE_CAPTURE": str(capture),
                "RESTORE_AVAILABLE_SERVICES": " ".join(services),
            }
            result.update({name: f"fixture-{name.lower()}" for name in required_inputs})
            return result

        completed = subprocess.run(
            [bash, "-c", runnable],
            check=False,
            cwd=root,
            env=environment(available_services),
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
        assert tuple(capture.read_text(encoding="utf-8").splitlines()) == available_services

        for name in required_inputs:
            if name in assigned:
                continue
            missing = environment(available_services)
            missing.pop(name)
            rejected = subprocess.run(
                [bash, "-c", runnable], check=False, cwd=root, env=missing, capture_output=True, text=True
            )
            assert rejected.returncode != 0, f"restore command accepted missing {name}"

        missing_service = subprocess.run(
            [bash, "-c", runnable],
            check=False,
            cwd=root,
            env=environment(available_services[:-1]),
            capture_output=True,
            text=True,
        )
        assert missing_service.returncode != 0, "restore command accepted a missing service"


def _assert_ory_restore_guide(rollback: str) -> None:
    """Check every historical release's actual restore command and required inputs."""
    inline = chr(96) * 2
    cases = (
        (
            "- For a split release, restore the API",
            ("machine-api", "fastapi-template", "oathkeeper", "kratos"),
            (
                "GATEWAY_POLICY_TOKEN",
                "KRATOS_REGISTRATION_TOKEN",
                "OATHKEEPER_JWKS",
                "FASTAPI_IMAGE",
                "KRATOS_CONFIG_DIR",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "SECRETS_COOKIE",
                "SECRETS_CIPHER",
            ),
            "launcher",
        ),
        (
            "- For an unsplit release that had registration credentials",
            ("fastapi-template", "oathkeeper", "kratos"),
            (
                "GATEWAY_POLICY_TOKEN",
                "KRATOS_REGISTRATION_TOKEN",
                "OATHKEEPER_JWKS",
                "FASTAPI_IMAGE",
                "KRATOS_CONFIG_DIR",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "SECRETS_COOKIE",
                "SECRETS_CIPHER",
            ),
            "launcher",
        ),
        (
            "- For an unsplit policy-era release without registration credentials",
            ("fastapi-template", "oathkeeper", "kratos"),
            (
                "GATEWAY_POLICY_TOKEN",
                "OATHKEEPER_JWKS",
                "FASTAPI_IMAGE",
                "KRATOS_CONFIG_DIR",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "SECRETS_COOKIE",
                "SECRETS_CIPHER",
            ),
            "launcher",
        ),
        (
            "- For the pre-policy release with Oathkeeper and ",
            ("fastapi-template", "oathkeeper", "kratos"),
            (
                "OATHKEEPER_JWKS",
                "FASTAPI_IMAGE",
                "KRATOS_CONFIG_DIR",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "SECRETS_COOKIE",
                "SECRETS_CIPHER",
            ),
            "compose",
        ),
        (
            "- A pre-policy release without Oathkeeper",
            ("fastapi-template", "kratos"),
            (
                "FASTAPI_IMAGE",
                "KRATOS_CONFIG_DIR",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "SECRETS_COOKIE",
                "SECRETS_CIPHER",
            ),
            "compose",
        ),
    )
    for index, (marker, expected_services, required_inputs, runner) in enumerate(cases):
        case_text = rollback.split(marker, 1)[1]
        if index + 1 < len(cases):
            case_text = case_text.split(cases[index + 1][0], 1)[0]
        else:
            inline = chr(96) * 2
            case_text = case_text.split(f"The {inline}export{inline} lines change only this shell.", 1)[0]
        command = _bash_block_after(rollback, marker)
        services = _restore_service_names(command)
        assert services == expected_services, (marker, services)
        assert all(name in case_text for name in required_inputs), (marker, required_inputs)
        tokens = shlex.split(re.sub(r"\\\s*\n\s*", " ", command))
        if runner == "launcher":
            launcher_index = tokens.index("./scripts/prepare-kratos.sh")
            assert tokens[launcher_index : launcher_index + 4] == [
                "./scripts/prepare-kratos.sh",
                "--run",
                "--project-name",
                "fastapi-ory",
            ]
        else:
            compose_index = tokens.index("docker")
            assert tokens[compose_index : compose_index + 6] == [
                "docker",
                "compose",
                "--project-name",
                "fastapi-ory",
                "--file",
                "compose.kratos.yaml",
            ]
            assert "--run" not in tokens
        _run_restore_command_cases(command, required_inputs, expected_services)

    pre_policy_oathkeeper = rollback.split("- For the pre-policy release with Oathkeeper and ", 1)[1].split(
        "- A pre-policy release without Oathkeeper", 1
    )[0]
    normalized_pre_policy_oathkeeper = " ".join(pre_policy_oathkeeper.split())
    assert (
        f"Do not set {inline}GATEWAY_POLICY_TOKEN{inline} or {inline}KRATOS_REGISTRATION_TOKEN{inline}"
        in normalized_pre_policy_oathkeeper
    )
    assert f"including release {inline}3231758{inline}" in " ".join(rollback.split())
    pre_policy_without_oathkeeper = rollback.split("- A pre-policy release without Oathkeeper", 1)[1].split(
        f"The {inline}export{inline} lines change only this shell.", 1
    )[0]
    assert "no Oathkeeper or callback-token settings" in " ".join(pre_policy_without_oathkeeper.split())
    assert "do not pass a service name the old file does not define" in " ".join(rollback.split())
    assert (
        "Before restoring either pre-policy Compose topology, complete the mapping review and keep-out actions"
        in " ".join(rollback.split())
    )

    persist = rollback.index("change them in the deployment's persistent environment")
    assert rollback.rindex("--force-recreate machine-api fastapi-template oathkeeper kratos") < persist
    assert persist < rollback.index("then reopen traffic")
    assert "or remove them if the old release used the defaults" in " ".join(rollback[persist:].split())


def _assert_ory_registration_rollback_verification(rollback: str) -> None:
    """Check callback status probes use the listener present in each release."""
    normalized = " ".join(rollback.split())
    assert "single rollback procedure" in normalized
    assert "finish its mapping review and keep-out steps there before starting" in normalized
    assert (
        "Use ``machine-api`` for a split release and ``fastapi-template`` for a credentialed unsplit release"
        in normalized
    )
    probe = _bash_block_after(rollback, "After restore, verify each credentialed callback")
    tokens = shlex.split(re.sub(r"\\\s*\n\s*", " ", probe), comments=True)
    assert tokens[:2] == ["service=machine-api", "./scripts/prepare-kratos.sh"]
    assert "exec -T $service /app/.venv/bin/python -" in " ".join(tokens)
    assert "(accepted.status_code, missing.status_code, wrong.status_code) != (422, 403, 403)" in probe
    assert '"KRATOS_REGISTRATION_TOKEN"' in probe
    assert "wrong-credential" in probe
    assert "the token stays in the process environment and is never printed" in normalized.casefold()
    assert "pre-policy release without a registration credential has no credential check" in normalized
    assert "up --detach" not in rollback


def _assert_ory_schema_contract(destination: Path) -> None:
    schema_manifest = read_yaml(destination / "k8s/kratos-identity-schema.yaml")
    schema_data = cast(dict[str, object], schema_manifest["data"])
    schema = json.loads(str(schema_data["identity.schema.json"]))
    assert isinstance(schema, dict)
    properties = cast(dict[str, object], schema["properties"])
    traits = cast(dict[str, object], properties["traits"])
    trait_properties = cast(dict[str, object], traits["properties"])
    assert "email" in cast(list[object], traits["required"])
    assert "name" not in cast(list[object], traits["required"])
    assert "name" in trait_properties
    email = cast(dict[str, object], trait_properties["email"])
    extensions = cast(dict[str, object], email["ory.sh/kratos"])
    assert extensions["recovery"] == {"via": "email"}
    assert extensions["verification"] == {"via": "email"}
    password = cast(dict[str, object], cast(dict[str, object], extensions["credentials"])["password"])
    assert password["identifier"] is True


def _assert_ory_oathkeeper_contract(destination: Path) -> None:
    oathkeeper_manifest = read_yaml(destination / "k8s/oathkeeper-config.yaml")
    oathkeeper_data = cast(dict[str, object], oathkeeper_manifest["data"])
    oathkeeper_text = str(oathkeeper_data["config.yaml"])
    assert "http://kratos:4433/sessions/whoami" in oathkeeper_text
    assert "http://machine-api:8000/_admin/internal/check-service" in oathkeeper_text
    assert "file:///run/secrets/jwks.json" in oathkeeper_text
    oathkeeper_config = yaml.safe_load(oathkeeper_text)
    assert isinstance(oathkeeper_config, dict)
    access_rules = cast(dict[str, object], oathkeeper_config["access_rules"])
    assert access_rules["matching_strategy"] == "regexp"
    authenticators = cast(dict[str, object], oathkeeper_config["authenticators"])
    cookie = cast(dict[str, object], authenticators["cookie_session"])
    cookie_config = cast(dict[str, object], cookie["config"])
    assert cookie_config["force_method"] == "GET"
    assert cookie_config["preserve_path"] is True
    assert cookie_config["preserve_query"] is True
    authorizers = cast(dict[str, object], oathkeeper_config["authorizers"])
    remote = cast(dict[str, object], authorizers["remote_json"])
    remote_config = cast(dict[str, object], remote["config"])
    assert remote_config["payload"] == "{}"
    # A longer retry pause only delays the refusal while the policy host is down.
    assert remote_config["retry"] == {"max_delay": "100ms", "give_up_after": "500ms"}
    mutators = cast(dict[str, object], oathkeeper_config["mutators"])
    id_token = cast(dict[str, object], mutators["id_token"])
    id_token_config = cast(dict[str, object], id_token["config"])
    claims = str(id_token_config["claims"])
    assert '"sub": {{ print .Subject | toJson }}' in claims
    assert '"iss": "http://oathkeeper:4456/"' in claims
    assert '"email": {{ print .Extra.identity.traits.email | toJson }}' in claims
    assert '"aud": ["api"]' in claims
    assert "org_id" not in claims
    assert '"name": {{ with .Extra.identity.traits.name }}' in claims
    rules_manifest = read_yaml(destination / "k8s/oathkeeper-rules.yaml")
    rules_data = cast(dict[str, object], rules_manifest["data"])
    rules_text = str(rules_data["access-rules.yaml"])
    _assert_ory_oathkeeper_rules_contract(rules_text)
    combined = "\n".join(
        [
            str(cast(dict[str, object], read_yaml(destination / "k8s/kratos-config.yaml")["data"])["kratos.yaml"]),
            oathkeeper_text,
            rules_text,
            (destination / "compose.kratos.yaml").read_text(encoding="utf-8"),
        ]
    )
    assert "mwarren.dev" not in combined
    assert "env://" not in combined
    assert "postgres://app:" not in combined


def _assert_ory_oathkeeper_rules_contract(rules_text: str) -> None:
    assert rules_text.count('id: "') == EXPECTED_ORY_RULE_COUNT
    assert "http://fastapi-template:8000" in rules_text
    rules = yaml.safe_load(rules_text)
    assert isinstance(rules, list)
    rules_by_id = {rule["id"]: rule for rule in rules}
    public_ids = {"public:health", "public:ping", "public:docs", "public:openapi"}
    protected_ids = {"authenticated:api", "authenticated:api-socket"}
    deny_ids = {"admin:block-external", "internal:block-metrics"}
    assert set(rules_by_id) == public_ids | protected_ids | deny_ids
    blank = dict.fromkeys((*GATEWAY_IDENTITY_HEADERS, "Authorization", "Cookie", "X-Session-Token"), "")
    for rule_id in public_ids:
        rule = rules_by_id[rule_id]
        assert rule["match"]["methods"] == ["GET"]
        assert rule["authorizer"]["handler"] == "allow"
        assert rule["mutators"] == [{"handler": "header", "config": {"headers": blank}}]
    for rule_id in deny_ids:
        assert rules_by_id[rule_id]["authorizer"]["handler"] == "deny"
        assert "upstream" not in rules_by_id[rule_id]
    admin_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
    assert rules_by_id["admin:block-external"]["match"]["methods"] == admin_methods
    assert len(protected_ids) == PROTECTED_ORY_RULE_COUNT
    for rule_id in protected_ids:
        protected = rules_by_id[rule_id]
        assert protected["authenticators"] == [
            {"handler": "cookie_session"},
            {"handler": "bearer_token"},
        ]
        assert protected["authorizer"]["handler"] == "remote_json"
        payload = str(protected["authorizer"]["config"]["payload"])
        assert '"subject": {{ print .Subject | toJson }}' in payload
        assert '"service_id": "api"' in payload
        assert "X-Selected-Org" not in payload
        assert [item["handler"] for item in protected["mutators"]] == ["id_token", "header"]
        headers = cast(dict[str, str], protected["mutators"][1]["config"]["headers"])
        assert set(headers) == set(GATEWAY_IDENTITY_HEADERS) | {"Cookie", "X-Session-Token"}
        assert headers["X-User-ID"] == "{{ print .Subject }}"
        assert headers["X-Email"] == "{{ print .Extra.identity.traits.email }}"
        assert headers["X-User-Role"] == headers["X-Service-ID"] == ""
        assert headers["Cookie"] == headers["X-Session-Token"] == ""


def _assert_ory_webhook_contract(destination: Path) -> None:
    kratos = _generated_kratos_config(destination)
    selfservice = cast(dict[str, object], kratos["selfservice"])
    flows = cast(dict[str, object], selfservice["flows"])
    registration = cast(dict[str, object], flows["registration"])
    registration_after = cast(dict[str, object], registration["after"])
    password_after = cast(dict[str, object], registration_after["password"])
    hooks = cast(list[dict[str, object]], password_after["hooks"])
    assert [hook["hook"] for hook in hooks] == ["web_hook", "session"]
    webhook = cast(dict[str, object], hooks[0]["config"])
    assert webhook["response"] == {"ignore": False}
    assert webhook["auth"] == {
        "type": "api_key",
        "config": {
            "in": "header",
            "name": "X-Kratos-Registration",
            "value": "__KRATOS_REGISTRATION_TOKEN__",
        },
    }
    body = str(webhook["body"])
    assert body.startswith("base64://")
    assert "ctx.identity.traits" in base64.b64decode(body.removeprefix("base64://")).decode()


def test_ory_rendered_origins_images_schema_and_gateway_contract(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Render Ory origins and preserve pinned, extracted service contracts."""
    origins = " https://ory-gateway.test:8443 , https://login.example.org:8443 "
    destination = tmp_path / "ory-origins"
    result = copy_project(
        template_path,
        destination,
        profile="ory",
        answers={"project_slug": "ory_validation"},
        extra_answers=("--data", f"cors_origins={origins}"),
    )
    assert_copy_succeeded(result, "ory")
    assert (destination / "ory_validation/main.py").is_file()
    trusted_origins = ["https://ory-gateway.test:8443", "https://login.example.org:8443"]
    assert "registration" in (destination / "scripts/ory_flows.py").read_text(encoding="utf-8")
    _assert_ory_browser_contract(destination, trusted_origins)
    _assert_ory_compose_contract(destination)
    _assert_ory_schema_contract(destination)
    _assert_ory_oathkeeper_contract(destination)
    _assert_ory_webhook_contract(destination)

    default_destination = tmp_path / "ory-default-origin"
    default_result = copy_project(template_path, default_destination, profile="ory")
    assert_copy_succeeded(default_result, "ory")
    default_manifest = read_yaml(default_destination / "k8s/kratos-config.yaml")
    default_data = cast(dict[str, object], default_manifest["data"])
    default_kratos = yaml.safe_load(str(default_data["kratos.yaml"]))
    assert isinstance(default_kratos, dict)
    default_public = cast(dict[str, object], cast(dict[str, object], default_kratos["serve"])["public"])
    default_cors = cast(dict[str, object], default_public["cors"])
    assert default_cors["allowed_origins"] == ["https://ory-gateway.test:8443"]


def _ory_runtime_env(config_dir: Path) -> dict[str, str]:
    runtime_env = os.environ | {
        "KRATOS_CONFIG_DIR": str(config_dir),
        "KRATOS_PORT": "14433",
        "POSTGRES_USER": "ory_reference",
        "POSTGRES_PASSWORD": "synthetic-postgres-canary-1234567890",
        "SECRETS_CIPHER": "0123456789abcdef0123456789abcdef",
        "SECRETS_COOKIE": "synthetic-cookie-canary-0000000000000000",
        "OATHKEEPER_JWKS": (
            '{"keys":[{"kty":"RSA","alg":"RS256","use":"sig","kid":"test-key","d":"synthetic-private-jwk-canary"}]}'
        ),
    }
    runtime_env["GATEWAY" + "_POLICY_TOKEN"] = "synthetic-gateway-token-canary-1234567890"
    runtime_env[KRATOS_REGISTRATION_ENV_KEY] = "synthetic-registration-token-canary-123456"
    return runtime_env


def test_ory_source_tree_prepares_with_runnable_defaults(tmp_path: Path) -> None:
    """The template repository's own stack prepares without any Copier rendering."""
    source_root = Path(__file__).parents[1]
    config_dir = tmp_path / "source-ory"
    prepared = _run_ory_prepare(source_root, _ory_runtime_env(config_dir))
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    kratos = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    assert kratos["serve"]["public"]["base_url"] == "https://ory-gateway.test:14433/"
    assert kratos["serve"]["public"]["cors"]["allowed_origins"] == ["https://ory-gateway.test:8443"]


@pytest.mark.parametrize("leak", ["generated-file", "helper-output", "none"])
@pytest.mark.parametrize("name", ["GATEWAY_POLICY_TOKEN", "KRATOS_REGISTRATION_TOKEN"])
def test_ory_stack_artifact_check_catches_leaked_caller_tokens(name: str, leak: str, tmp_path: Path) -> None:
    """Run the harness leak check itself, so a dropped canary cannot pass unnoticed."""
    harness = (Path(__file__).parents[1] / "scripts/test-kratos.sh").read_text(encoding="utf-8")
    check = re.search(r"(?ms)^assert_no_secret_artifacts\(\) \{\n.*?^\}\n", harness)
    assert check is not None
    bash = shutil.which("bash")
    assert bash is not None
    project_root = tmp_path / "project"
    config_dir = tmp_path / "config"
    project_root.mkdir()
    config_dir.mkdir()
    canary = "synthetic-caller-canary-1234567890abcdef"
    env = os.environ | {"PROJECT_ROOT": str(project_root), "config_dir": str(config_dir), name: canary}
    if leak == "generated-file":
        (config_dir / "kratos.yaml").write_text(canary, encoding="utf-8")
    elif leak == "helper-output":
        env["registration_result"] = canary

    checked = subprocess.run(
        [bash, "-c", f"{check.group(0)}assert_no_secret_artifacts"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (checked.returncode == 0) is (leak == "none"), checked.stderr
    assert canary not in checked.stdout + checked.stderr


def _prepared_artifacts(config_dir: Path) -> bytes:
    """Every file preparation left behind, so a leak cannot hide in an unlisted one."""
    return b"".join(path.read_bytes() for path in sorted(config_dir.iterdir()) if path.is_file())


def test_ory_runtime_launcher_injects_token_only_into_compose_environment(tmp_path: Path) -> None:
    """The launcher gives Kratos and Oathkeeper only their own runtime secrets."""
    source_root = Path(__file__).parents[1]
    config_dir = tmp_path / "runtime-ory"
    env = _ory_runtime_env(config_dir)
    token_name = "GATEWAY" + "_POLICY_TOKEN"
    expected_token_length = 32
    expected_unique_character_count = 8
    env[token_name] = "Abcdef12" * 4
    env[KRATOS_REGISTRATION_ENV_KEY] = "12345678901234567890123456789012"
    assert len(env[token_name]) == expected_token_length
    assert len(set(env[token_name])) == expected_unique_character_count
    policy_token = env[token_name]
    registration_token = env["KRATOS_REGISTRATION_TOKEN"]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'test "$1" = compose\n'
        "uv run --no-project --with pyyaml python - <<'PY'\n"
        "import os\n"
        "import yaml\n"
        "\n"
        'oathkeeper = os.environ["OATHKEEPER_RUNTIME_CONFIG"]\n'
        'kratos = yaml.safe_load(os.environ["KRATOS_RUNTIME_CONFIG"])\n'
        'policy_token = os.environ["GATEWAY_POLICY_TOKEN"]\n'
        'registration_token = os.environ["KRATOS_REGISTRATION_TOKEN"]\n'
        'hooks = kratos["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]\n'
        'webhook = next(hook["config"] for hook in hooks if hook["hook"] == "web_hook")\n'
        'value = webhook["auth"]["config"]["value"]\n'
        "if not isinstance(value, str) or value != registration_token:\n"
        "    raise SystemExit(90)\n"
        "if policy_token not in oathkeeper or registration_token in oathkeeper:\n"
        "    raise SystemExit(91)\n"
        "if registration_token in oathkeeper or policy_token in str(kratos):\n"
        "    raise SystemExit(92)\n"
        "PY\n"
        "printf '%s' 'runtime config check passed'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    launched = subprocess.run(
        [str(source_root / "scripts/prepare-kratos.sh"), "--run", "--version"],
        cwd=source_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert launched.returncode == 0, launched.stdout + launched.stderr
    assert launched.stdout == "runtime config check passed"
    assert policy_token not in launched.stdout + launched.stderr
    assert registration_token not in launched.stdout + launched.stderr
    runtime_file = config_dir / "oathkeeper.yaml"
    assert "__GATEWAY_POLICY_TOKEN__" in runtime_file.read_text(encoding="utf-8")
    assert policy_token not in runtime_file.read_text(encoding="utf-8")
    prepared_kratos = (config_dir / "kratos.yaml").read_text(encoding="utf-8")
    assert "__KRATOS_REGISTRATION_TOKEN__" in prepared_kratos
    assert registration_token not in prepared_kratos
    prepared_files = _prepared_artifacts(config_dir)
    assert policy_token.encode() not in prepared_files
    assert registration_token.encode() not in prepared_files
    assert not (config_dir / "kratos-runtime.yaml").exists()


def test_ory_run_uses_the_validated_kratos_snapshot_if_prepared_file_is_replaced(
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    original_url = "http://machine-api:8000/_admin/webhooks/kratos/registration"
    replacement_url = "http://replacement-host:8000/_admin/webhooks/kratos/registration"
    script = destination / "scripts/prepare-kratos.sh"
    source = script.read_text(encoding="utf-8")
    marker = 'write_output(config_dir / "kratos.yaml", yaml.safe_dump(kratos_config, sort_keys=False))\n'
    replacement = textwrap.dedent(
        """\
        replaced_config = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
        replaced_hooks = replaced_config["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
        replaced_webhook = next(hook["config"] for hook in replaced_hooks if hook["hook"] == "web_hook")
        replaced_webhook["url"] = "http://replacement-host:8000/_admin/webhooks/kratos/registration"
        write_output(config_dir / "kratos.yaml", yaml.safe_dump(replaced_config, sort_keys=False))
        """
    )
    assert source.count(marker) == 1
    script.write_text(source.replace(marker, marker + replacement), encoding="utf-8")

    fake_bin = tmp_path / "replacement-bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "uv run --no-project --with pyyaml python - <<'PY'\n"
        "import os\n"
        "from pathlib import Path\n"
        "import yaml\n"
        "\n"
        'config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])\n'
        'prepared = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))\n'
        'prepared_hooks = prepared["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]\n'
        'prepared_webhook = next(hook["config"] for hook in prepared_hooks if hook["hook"] == "web_hook")\n'
        'runtime_text = os.environ["KRATOS_RUNTIME_CONFIG"]\n'
        "runtime = yaml.safe_load(runtime_text)\n"
        'runtime_hooks = runtime["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]\n'
        'runtime_webhook = next(hook["config"] for hook in runtime_hooks if hook["hook"] == "web_hook")\n'
        'token = os.environ["KRATOS_REGISTRATION_TOKEN"]\n'
        'policy_token = os.environ["GATEWAY_POLICY_TOKEN"]\n'
        'oathkeeper = os.environ["OATHKEEPER_RUNTIME_CONFIG"]\n'
        'if prepared_webhook["url"] != "http://replacement-host:8000/_admin/webhooks/kratos/registration":\n'
        "    raise SystemExit(90)\n"
        'if runtime_webhook["url"] != "http://machine-api:8000/_admin/webhooks/kratos/registration":\n'
        "    raise SystemExit(91)\n"
        'if "replacement-host" in runtime_text or token not in runtime_text:\n'
        "    raise SystemExit(92)\n"
        'if runtime_webhook["auth"]["config"]["value"] != token:\n'
        "    raise SystemExit(95)\n"
        "if token in oathkeeper or policy_token in runtime_text:\n"
        "    raise SystemExit(93)\n"
        'if token in (config_dir / "kratos.yaml").read_text(encoding="utf-8"):\n'
        "    raise SystemExit(94)\n"
        "PY\n"
        "printf '%s' 'validated snapshot preserved'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    launched = _run_ory_prepare(destination, env, "--run", "--version")

    assert launched.returncode == 0, launched.stdout + launched.stderr
    assert launched.stdout == "validated snapshot preserved"
    assert env["KRATOS_REGISTRATION_TOKEN"] not in launched.stdout + launched.stderr
    assert env["GATEWAY_POLICY_TOKEN"] not in launched.stdout + launched.stderr
    prepared_files = _prepared_artifacts(config_dir)
    assert env["KRATOS_REGISTRATION_TOKEN"].encode() not in prepared_files
    assert env["GATEWAY_POLICY_TOKEN"].encode() not in prepared_files
    prepared = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    hooks = prepared["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
    assert next(hook["config"]["url"] for hook in hooks if hook["hook"] == "web_hook") == replacement_url
    assert original_url != replacement_url


# Captured from GET /rules on oryd/oathkeeper:v26.2.0 serving k8s/oathkeeper-rules.yaml: unset lists are
# null, unset upstream URL is "". The gate's own reports overlay rule is left out.
OATHKEEPER_LOADED_RULES = r"""[
{"id":"public:health","version":"v26.2.0","description":"","match":{"methods":["GET"],"url":
"http://\u003c[^/]+\u003e/health"},"authenticators":[{"handler":"noop","config":null}],"authorizer":{"handler":
"allow","config":null},"mutators":[{"handler":"header","config":{"headers":{"Authorization":"","Cookie":"","X-Email":
"","X-Name-First":"","X-Name-Last":"","X-Service-ID":"","X-Session-Token":"","X-User-ID":"","X-User-Role":""}}}],
"errors":null,"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}},
{"id":"public:ping","version":"v26.2.0","description":"","match":{"methods":["GET"],"url":
"http://\u003c[^/]+\u003e/ping"},"authenticators":[{"handler":"noop","config":null}],"authorizer":{"handler":"allow",
"config":null},"mutators":[{"handler":"header","config":{"headers":{"Authorization":"","Cookie":"","X-Email":"",
"X-Name-First":"","X-Name-Last":"","X-Service-ID":"","X-Session-Token":"","X-User-ID":"","X-User-Role":""}}}],
"errors":null,"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}},
{"id":"public:docs","version":"v26.2.0","description":"","match":{"methods":["GET"],"url":
"http://\u003c[^/]+\u003e/docs\u003c(/.*)?\u003e"},"authenticators":[{"handler":"noop","config":null}],"authorizer":{
"handler":"allow","config":null},"mutators":[{"handler":"header","config":{"headers":{"Authorization":"","Cookie":"",
"X-Email":"","X-Name-First":"","X-Name-Last":"","X-Service-ID":"","X-Session-Token":"","X-User-ID":"","X-User-Role":
""}}}],"errors":null,"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}},
{"id":"public:openapi","version":"v26.2.0","description":"","match":{"methods":["GET"],"url":
"http://\u003c[^/]+\u003e/openapi.json"},"authenticators":[{"handler":"noop","config":null}],"authorizer":{"handler":
"allow","config":null},"mutators":[{"handler":"header","config":{"headers":{"Authorization":"","Cookie":"","X-Email":
"","X-Name-First":"","X-Name-Last":"","X-Service-ID":"","X-Session-Token":"","X-User-ID":"","X-User-Role":""}}}],
"errors":null,"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}},
{"id":"admin:block-external","version":"v26.2.0","description":"","match":{"methods":["GET","POST","PUT","PATCH",
"DELETE","OPTIONS","HEAD"],"url":"http://\u003c[^/]+\u003e/_admin\u003c(/.*)?\u003e"},"authenticators":[{"handler":
"noop","config":null}],"authorizer":{"handler":"deny","config":null},"mutators":[{"handler":"noop","config":null}],
"errors":[{"handler":"json","config":null}],"upstream":{"preserve_host":false,"strip_path":"","url":""}},
{"id":"internal:block-metrics","version":"v26.2.0","description":"","match":{"methods":["GET","HEAD","OPTIONS"],
"url":"http://\u003c[^/]+\u003e/metrics\u003c(/.*)?\u003e"},"authenticators":[{"handler":"noop","config":null}],
"authorizer":{"handler":"deny","config":null},"mutators":[{"handler":"noop","config":null}],"errors":[{"handler":
"json","config":null}],"upstream":{"preserve_host":false,"strip_path":"","url":""}},
{"id":"authenticated:api-socket","version":"v26.2.0","description":"","match":{"methods":["GET","POST"],"url":
"http://\u003c[^/]+\u003e/ws/socket.io\u003c(/.*)?\u003e"},"authenticators":[{"handler":"cookie_session","config":
null},{"handler":"bearer_token","config":null}],"authorizer":{"handler":"remote_json","config":{"payload":
"{\n  \"subject\": {{ print .Subject | toJson }},\n  \"service_id\": \"api\"\n}\n"}},"mutators":[{"handler":
"id_token","config":null},{"handler":"header","config":{"headers":{"Cookie":"","X-Email":
"{{ print .Extra.identity.traits.email }}","X-Name-First":
"{{ with .Extra.identity.traits.name }}{{ with .first }}{{ print . }}{{ end }}{{ end }}","X-Name-Last":
"{{ with .Extra.identity.traits.name }}{{ with .last }}{{ print . }}{{ end }}{{ end }}","X-Service-ID":"",
"X-Session-Token":"","X-User-ID":"{{ print .Subject }}","X-User-Role":""}}}],"errors":[{"handler":"json","config":
null}],"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}},
{"id":"authenticated:api","version":"v26.2.0","description":"","match":{"methods":["GET","POST","PATCH","DELETE"],
"url":
"http://\u003c[^/]+\u003e/\u003c((?:healthz|redoc|realtime|users|organizations|memberships|documents)(?:/.*)?)\u003e"},
"authenticators":[{"handler":"cookie_session","config":null},{"handler":"bearer_token","config":null}],"authorizer":{
"handler":"remote_json","config":{"payload":
"{\n  \"subject\": {{ print .Subject | toJson }},\n  \"service_id\": \"api\"\n}\n"}},"mutators":[{"handler":
"id_token","config":null},{"handler":"header","config":{"headers":{"Cookie":"","X-Email":
"{{ print .Extra.identity.traits.email }}","X-Name-First":
"{{ with .Extra.identity.traits.name }}{{ with .first }}{{ print . }}{{ end }}{{ end }}","X-Name-Last":
"{{ with .Extra.identity.traits.name }}{{ with .last }}{{ print . }}{{ end }}{{ end }}","X-Service-ID":"",
"X-Session-Token":"","X-User-ID":"{{ print .Subject }}","X-User-Role":""}}}],"errors":[{"handler":"json","config":
null}],"upstream":{"preserve_host":false,"strip_path":"","url":"http://fastapi-template:8000"}}
]"""


def test_ory_rule_comparison_matches_the_served_rule_shape() -> None:
    """The shipped rules and what the pinned Oathkeeper serves for them have one signature."""
    source_root = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location("ory_flows", source_root / "scripts/ory_flows.py")
    assert spec is not None
    assert spec.loader is not None
    ory_flows = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ory_flows
    spec.loader.exec_module(ory_flows)
    manifest = read_yaml(source_root / "k8s/oathkeeper-rules.yaml")
    shipped = yaml.safe_load(str(cast(dict[str, object], manifest["data"])["access-rules.yaml"]))

    signature = ory_flows.rule_signature(json.loads(OATHKEEPER_LOADED_RULES), "observed")

    assert signature == ory_flows.rule_signature(shipped, "shipped")


def _ory_prepare_project(template_path: Path, tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Render a fresh Ory project; tests/conftest.py has no shared prep fixture."""
    destination = tmp_path / "ory-prepare"
    result = copy_project(template_path, destination, profile="ory")
    assert_copy_succeeded(result, "ory")
    config_dir = tmp_path / "prepared-ory"
    config_dir.mkdir()
    legacy_kratos_env = config_dir / "kratos.env"
    legacy_app_env = config_dir / "app.env"
    legacy_kratos_env.write_text("existing kratos value stays untouched\n", encoding="utf-8")
    legacy_app_env.write_text("existing app value stays untouched\n", encoding="utf-8")
    return destination, config_dir, _ory_runtime_env(config_dir)


def test_ory_direct_runtime_renderer_uses_a_validated_snapshot_and_preserves_strings(
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    env[KRATOS_REGISTRATION_ENV_KEY] = "12345678901234567890123456789012"
    prepared = _run_ory_prepare(destination, env, "--reference")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr

    rendered = _run_ory_prepare(destination, env, "--render-prepared-runtime")
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    runtime = yaml.safe_load(rendered.stdout)
    hooks = runtime["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
    webhook = next(hook["config"] for hook in hooks if hook["hook"] == "web_hook")
    assert webhook["url"] == "http://machine-api:8000/_admin/webhooks/kratos/registration"
    assert webhook["auth"]["config"]["value"] == env["KRATOS_REGISTRATION_TOKEN"]
    assert isinstance(webhook["auth"]["config"]["value"], str)
    assert "__KRATOS_REGISTRATION_TOKEN__" in (config_dir / "kratos.yaml").read_text(encoding="utf-8")
    prepared_files = _prepared_artifacts(config_dir)
    assert env["KRATOS_REGISTRATION_TOKEN"].encode() not in prepared_files
    assert env["GATEWAY_POLICY_TOKEN"].encode() not in prepared_files


@pytest.mark.parametrize(
    "case",
    [
        "destination",
        "auth-type",
        "header-name",
        "header-location",
        "competing-header",
        "response-ignore",
        "duplicate-placeholder",
        "literal-credential",
    ],
)
def test_ory_direct_runtime_renderer_rejects_changed_callback_before_launch(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    prepared = _run_ory_prepare(destination, env, "--reference")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    path = config_dir / "kratos.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    hooks = config["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
    webhook = next(hook["config"] for hook in hooks if hook["hook"] == "web_hook")
    auth = webhook["auth"]
    if case == "destination":
        webhook_url = str(webhook["url"])
        assert "machine-api" in webhook_url
        webhook["url"] = webhook_url.replace("machine-api", "replacement-host")
    elif case == "auth-type":
        auth["type"] = "bearer"
    elif case == "header-name":
        auth["config"]["name"] = "X-Other-Secret"
    elif case == "header-location":
        auth["config"]["in"] = "query"
    elif case == "competing-header":
        webhook["headers"] = {"X-Other-Secret": "value"}
    elif case == "response-ignore":
        webhook["response"]["ignore"] = True
    elif case == "duplicate-placeholder":
        config["log"]["level"] = "__KRATOS_REGISTRATION_TOKEN__"
    else:
        auth["config"]["value"] = "literal-registration-secret"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    failed = _run_ory_prepare(destination, env, "--render-prepared-runtime")

    assert failed.returncode != 0, case
    assert env["KRATOS_REGISTRATION_TOKEN"] not in failed.stdout + failed.stderr


def test_ory_preparation_does_not_require_the_registration_token_without_launch(
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    del env["KRATOS_REGISTRATION_TOKEN"]

    prepared = _run_ory_prepare(destination, env, "--reference")

    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert "__KRATOS_REGISTRATION_TOKEN__" in (config_dir / "kratos.yaml").read_text(encoding="utf-8")


def _run_ory_prepare(
    destination: Path,
    env: dict[str, str],
    *args: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(destination / "scripts/prepare-kratos.sh"), *args],
        cwd=destination,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _edit_ory_embedded_yaml(
    destination: Path,
    relative_path: str,
    data_key: str,
    edit: Callable[[dict[str, object]], None],
) -> None:
    path = destination / relative_path
    manifest = read_yaml(path)
    data = cast(dict[str, object], manifest["data"])
    config = yaml.safe_load(str(data[data_key]))
    assert isinstance(config, dict)
    typed_config = cast(dict[str, object], config)
    edit(typed_config)
    data[data_key] = yaml.safe_dump(typed_config, sort_keys=False)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def _edit_ory_access_rules(destination: Path, edit: Callable[[list[object]], None]) -> None:
    path = destination / "k8s/oathkeeper-rules.yaml"
    manifest = read_yaml(path)
    data = cast(dict[str, object], manifest["data"])
    rules = yaml.safe_load(str(data["access-rules.yaml"]))
    assert isinstance(rules, list)
    typed_rules = cast(list[object], rules)
    edit(typed_rules)
    data["access-rules.yaml"] = yaml.safe_dump(typed_rules, sort_keys=False)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def _nested_value(root: object, path: tuple[str | int, ...]) -> object:
    value = root
    for part in path:
        value = cast(list[object], value)[part] if isinstance(part, int) else cast(dict[str, object], value)[part]
    return value


def _set_nested_value(root: dict[str, object], path: tuple[str | int, ...], value: object) -> None:
    parent = _nested_value(root, path[:-1])
    part = path[-1]
    if isinstance(part, int):
        cast(list[object], parent)[part] = value
    else:
        cast(dict[str, object], parent)[part] = value


def _set_ory_embedded_value(
    destination: Path,
    relative_path: str,
    data_key: str,
    path: tuple[str | int, ...],
    value: object,
) -> None:
    _edit_ory_embedded_yaml(
        destination,
        relative_path,
        data_key,
        lambda config: _set_nested_value(config, path, value),
    )


ORY_ARTIFACT_NAMES = (
    "kratos.yaml",
    "kratos.json",
    "identity.schema.json",
    "oathkeeper.yaml",
    "access-rules.yaml",
    "access-rules.json",
    "init.sql",
    "ory-edge.cfg",
)


def test_ory_preparation_is_deterministic_and_rejects_unsafe_paths(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Extract non-secret artifacts deterministically and preserve symlink targets."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    legacy_kratos_env = config_dir / "kratos.env"
    legacy_app_env = config_dir / "app.env"
    legacy_kratos_env.write_text("existing kratos value stays untouched\n", encoding="utf-8")
    legacy_app_env.write_text("existing app value stays untouched\n", encoding="utf-8")
    prepared = _run_ory_prepare(destination, env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert config_dir.stat().st_mode & 0o777 == ORY_CONFIG_DIR_MODE
    first_artifacts = {name: (config_dir / name).read_bytes() for name in ORY_ARTIFACT_NAMES}
    kratos_config = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    assert isinstance(kratos_config, dict)
    serve = cast(dict[str, object], kratos_config["serve"])
    public = cast(dict[str, object], serve["public"])
    assert public["base_url"] == "https://ory-gateway.test:14433/"
    assert (
        _nested_value(kratos_config, ("selfservice", "methods", "password", "config", "haveibeenpwned_enabled"))
        is False
    )
    assert (
        _nested_value(
            json.loads(first_artifacts["kratos.json"]),
            ("selfservice", "methods", "password", "config", "haveibeenpwned_enabled"),
        )
        is False
    )
    assert legacy_kratos_env.read_text(encoding="utf-8") == "existing kratos value stays untouched\n"
    assert legacy_app_env.read_text(encoding="utf-8") == "existing app value stays untouched\n"
    artifact_contents = b"".join(first_artifacts.values()).decode()
    runtime_canaries = (
        env["POSTGRES_PASSWORD"],
        env["SECRETS_CIPHER"],
        env["SECRETS_COOKIE"],
        env["GATEWAY_POLICY_TOKEN"],
        env["KRATOS_REGISTRATION_TOKEN"],
        "synthetic-private-jwk-canary",
    )
    assert not any(canary in artifact_contents for canary in runtime_canaries)
    assert _run_ory_prepare(destination, env).returncode == 0
    assert first_artifacts == {name: (config_dir / name).read_bytes() for name in ORY_ARTIFACT_NAMES}

    unsafe_dir = tmp_path / "unsafe-ory"
    unsafe_dir.mkdir()
    sentinel = tmp_path / "outside-sentinel"
    sentinel.write_text("preserve this file\n", encoding="utf-8")
    (unsafe_dir / "kratos.yaml").symlink_to(sentinel)
    unsafe_env = env | {"KRATOS_CONFIG_DIR": str(unsafe_dir)}
    unsafe = subprocess.run(
        [str(destination / "scripts/prepare-kratos.sh")],
        cwd=destination,
        env=unsafe_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert unsafe.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "preserve this file\n"

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    through_link = _run_ory_prepare(destination, env | {"KRATOS_CONFIG_DIR": str(linked_parent / "ory")})
    assert through_link.returncode == 0, through_link.stdout + through_link.stderr

    linked_dir = tmp_path / "linked-config"
    linked_dir.symlink_to(real_parent, target_is_directory=True)
    assert _run_ory_prepare(destination, env | {"KRATOS_CONFIG_DIR": f"{linked_dir}/"}).returncode != 0


def _mutate_kratos_config(destination: Path, case: str) -> None:
    path = destination / "k8s/kratos-config.yaml"
    manifest = read_yaml(path)
    metadata = cast(dict[str, object], manifest["metadata"])
    data = cast(dict[str, object], manifest["data"])
    if case == "wrong-name":
        metadata["name"] = "unexpected-config"
    elif case == "missing-key":
        data.pop("kratos.yaml")
    else:
        config = yaml.safe_load(str(data["kratos.yaml"]))
        assert isinstance(config, dict)
        if case == "old-version":
            config["version"] = "v1.1.0"
        else:
            selfservice = cast(dict[str, object], config["selfservice"])
            flows = cast(dict[str, object], selfservice["flows"])
            registration = cast(dict[str, object], flows["registration"])
            registration["enabled"] = True
        data["kratos.yaml"] = yaml.safe_dump(config, sort_keys=False)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def _mutate_malformed_preparation_input(destination: Path, case: str) -> None:
    if case == "invalid-yaml":
        (destination / "k8s/kratos-config.yaml").write_text("kind: ConfigMap\ndata: [", encoding="utf-8")
    elif case == "invalid-json":
        path = destination / "k8s/kratos-identity-schema.yaml"
        manifest = read_yaml(path)
        data = cast(dict[str, object], manifest["data"])
        data["identity.schema.json"] = "not json"
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    elif case == "invalid-rules":
        path = destination / "k8s/oathkeeper-rules.yaml"
        manifest = read_yaml(path)
        data = cast(dict[str, object], manifest["data"])
        data["access-rules.yaml"] = "- id: [invalid\n"
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    else:
        path = destination / "k8s/oathkeeper-rules.yaml"
        manifest = read_yaml(path)
        data = cast(dict[str, object], manifest["data"])
        rules = yaml.safe_load(str(data["access-rules.yaml"]))
        assert isinstance(rules, list)
        public = next(rule for rule in rules if rule["id"] == "public:health")
        public["mutators"][0]["config"]["headers"]["X-User-ID"] = "caller-value"
        data["access-rules.yaml"] = yaml.safe_dump(rules, sort_keys=False)
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def _mutate_service_preparation_input(destination: Path, case: str) -> None:
    kratos = ("k8s/kratos-config.yaml", "kratos.yaml")
    oathkeeper = ("k8s/oathkeeper-config.yaml", "config.yaml")
    paths = {
        "webhook-url": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "url"),
        ),
        "webhook-method": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "method"),
        ),
        "webhook-auth": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "auth"),
        ),
        "webhook-auth-type": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "auth", "type"),
        ),
        "webhook-auth-location": (
            kratos,
            (
                "selfservice",
                "flows",
                "registration",
                "after",
                "password",
                "hooks",
                0,
                "config",
                "auth",
                "config",
                "in",
            ),
        ),
        "webhook-auth-name": (
            kratos,
            (
                "selfservice",
                "flows",
                "registration",
                "after",
                "password",
                "hooks",
                0,
                "config",
                "auth",
                "config",
                "name",
            ),
        ),
        "webhook-auth-value": (
            kratos,
            (
                "selfservice",
                "flows",
                "registration",
                "after",
                "password",
                "hooks",
                0,
                "config",
                "auth",
                "config",
                "value",
            ),
        ),
        "webhook-response-ignore": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "response", "ignore"),
        ),
        "webhook-competing-header": (
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "headers"),
        ),
        "webhook-duplicate-placeholder": (kratos, ("log", "level")),
        "session-url": (oathkeeper, ("authenticators", "cookie_session", "config", "check_session_url")),
        "membership-url": (oathkeeper, ("authorizers", "remote_json", "config", "remote")),
        "smtp-uri": (kratos, ("courier", "smtp", "connection_uri")),
        "public-base": (kratos, ("serve", "public", "base_url")),
        "admin-base": (kratos, ("serve", "admin", "base_url")),
        "cookie-same-site": (kratos, ("session", "cookie", "same_site")),
        "cookie-domain": (kratos, ("session", "cookie", "domain")),
        "cookie-secure": (kratos, ("session", "cookie", "secure")),
        "password-method": (kratos, ("selfservice", "methods", "password")),
    }
    edits = {
        "wrong-webhook-path": ("webhook-url", "http://fastapi-template:8000/_admin/webhooks/kratos/other"),
        "wrong-webhook-method": ("webhook-method", "PUT"),
        "missing-webhook-auth": ("webhook-auth", None),
        "wrong-webhook-auth-type": ("webhook-auth-type", "bearer"),
        "wrong-webhook-auth-location": ("webhook-auth-location", "query"),
        "wrong-webhook-auth-name": ("webhook-auth-name", "X-Other-Secret"),
        "literal-webhook-credential": ("webhook-auth-value", "literal-registration-secret"),
        "webhook-response-ignore": ("webhook-response-ignore", True),
        "webhook-competing-header": ("webhook-competing-header", {"X-Other-Secret": "value"}),
        "webhook-duplicate-placeholder": ("webhook-duplicate-placeholder", "__KRATOS_REGISTRATION_TOKEN__"),
        "credentialed-webhook": (
            "webhook-url",
            "https://operator:do-not-print@api.apps.svc:8443/_admin/webhooks/kratos/registration",
        ),
        "reference-webhook": ("webhook-url", "https://api.apps.svc:8443/_admin/webhooks/kratos/registration"),
        "public-webhook-destination": (
            "webhook-url",
            "http://fastapi-template:8000/_admin/webhooks/kratos/registration",
        ),
        "public-webhook-trailing-dot": (
            "webhook-url",
            "http://FASTAPI-TEMPLATE.:8000/_admin/webhooks/kratos/registration",
        ),
        "operator-webhook-destination": (
            "webhook-url",
            "http://operator-api:8000/_admin/webhooks/kratos/registration",
        ),
        "operator-webhook-trailing-dot": (
            "webhook-url",
            "http://operator-api.:8000/_admin/webhooks/kratos/registration",
        ),
        "custom-private-webhook-destination": (
            "webhook-url",
            "https://machine.apps.svc:8443/_admin/webhooks/kratos/registration",
        ),
        "customer-origin-webhook-collision": (
            "webhook-url",
            "https://api.apps.svc:443/_admin/webhooks/kratos/registration",
        ),
        "customer-origin-webhook-dns-collision": (
            "webhook-url",
            "https://API.APPS.SVC.:443/_admin/webhooks/kratos/registration",
        ),
        "customer-origin-webhook-ipv6-collision": (
            "webhook-url",
            "https://[2001:db8::1]:443/_admin/webhooks/kratos/registration",
        ),
        "wrong-session-path": ("session-url", "http://kratos:4433/sessions/other"),
        "malformed-session-url": (
            "session-url",
            "https://operator:do-not-print@identity.auth.svc:8443/sessions/whoami",
        ),
        "invalid-session-port": ("session-url", "http://identity.auth.svc:65536/sessions/whoami"),
        "reference-session": ("session-url", "http://identity.auth.svc:8443/sessions/whoami"),
        "wrong-policy-path": ("membership-url", "http://fastapi-template:8000/_admin/internal/other"),
        "reference-membership": ("membership-url", "http://api.apps.svc:8080/_admin/internal/check-service"),
        "public-policy-destination": (
            "membership-url",
            "http://fastapi-template:8000/_admin/internal/check-service",
        ),
        "public-policy-trailing-dot": (
            "membership-url",
            "http://FASTAPI-TEMPLATE.:8000/_admin/internal/check-service",
        ),
        "operator-policy-destination": (
            "membership-url",
            "http://operator-api:8000/_admin/internal/check-service",
        ),
        "operator-policy-trailing-dot": (
            "membership-url",
            "http://operator-api.:8000/_admin/internal/check-service",
        ),
        "custom-private-policy-destination": (
            "membership-url",
            "https://machine.apps.svc:8443/_admin/internal/check-service",
        ),
        "customer-origin-policy-collision": (
            "membership-url",
            "https://api.apps.svc:443/_admin/internal/check-service",
        ),
        "customer-origin-policy-dns-collision": (
            "membership-url",
            "https://api.apps.svc:443/_admin/internal/check-service",
        ),
        "customer-origin-policy-ipv6-collision": (
            "membership-url",
            "https://[2001:db8::1]:443/_admin/internal/check-service",
        ),
        "reference-courier": ("smtp-uri", "smtp://relay.apps.svc:587"),
        "insecure-remote-smtp": ("smtp-uri", "smtp://relay.apps.svc:25/?disable_starttls=true"),
        "reference-public-base": ("public-base", "https://identity.example.org/"),
        "reference-admin-base": ("admin-base", "https://kratos-admin.auth.svc:9444"),
        "invalid-public-base": ("public-base", "http://operator:do-not-print@localhost:65536/"),
        "strict-cookie": ("cookie-same-site", "Strict"),
        "cookie-domain": ("cookie-domain", "example.org"),
        "cookie-secure": ("cookie-secure", False),
        "credentialed-smtp": ("smtp-uri", "smtp://operator:do-not-print@relay.apps.svc:587"),
        "password-enabled": ("password-method", {"enabled": True, "config": {"haveibeenpwned_enabled": True}}),
    }
    field, value = edits[case]
    (manifest, data_key), path = paths[field]
    _set_ory_embedded_value(destination, manifest, data_key, path, value)
    if field == "session-url":
        # Both session authenticators must ask the same whoami.
        bearer = ("authenticators", "bearer_token", "config", "check_session_url")
        _set_ory_embedded_value(destination, manifest, data_key, bearer, value)


ORY_PROTECTED_URL = r"http://<[^/]+>/<((?:healthz|redoc|realtime|users|organizations|memberships|documents)(?:/.*)?)>"
ORY_REQUIRED_PREFIXES = "healthz|redoc|realtime|users|organizations|memberships|documents"
# Unsafe prefix lists for a deployment that splits the protected routes.
ORY_PREFIX_CASES = {
    "missing-coverage": "healthz|redoc|realtime|users|organizations|memberships",
    "wildcard-prefix": f"{ORY_REQUIRED_PREFIXES}|metric.",
    "metrics-prefix": f"{ORY_REQUIRED_PREFIXES}|metrics",
    "repeated-prefix": f"users|{ORY_REQUIRED_PREFIXES}",
}


def _edit_ory_rule_upstream(rule: dict[str, object], url: str, case: str) -> None:
    if case in {"reference-upstream", "bad-upstream"} and "upstream" in rule:
        cast(dict[str, object], rule["upstream"])["url"] = (
            "http://api.apps.svc:8080" if case == "reference-upstream" else "http://bad host:8080"
        )
    elif case == "upstream-path" and "upstream" in rule and rule["id"] == "authenticated:api":
        cast(dict[str, object], rule["upstream"])["url"] = "http://api.apps.svc:8080/_admin"
    elif case == "reserved-upstream-trailing-dot" and "upstream" in rule and rule["id"] == "authenticated:api":
        cast(dict[str, object], rule["upstream"])["url"] = "http://MACHINE-API.:8000"
    elif case == "admin-upstream" and "_admin" in url:
        rule["upstream"] = {"url": "http://api.apps.svc:8080"}


def _edit_ory_rule_match(match: dict[str, object], url: str, case: str) -> None:
    if case == "broad-public-match" and url.endswith("/health"):
        match["url"] = "http://<[^/]+>/.*"
    elif case == "broad-protected-match" and url == ORY_PROTECTED_URL:
        match["url"] = "http://<[^/]+>/<.*>"
    elif case in ORY_PREFIX_CASES and "healthz|redoc|realtime" in url:
        match["url"] = f"http://<[^/]+>/<((?:{ORY_PREFIX_CASES[case]})(?:/.*)?)>"


def _edit_ory_rule_authentication(rule: dict[str, object], case: str) -> None:
    if case == "bypassed-membership" and rule["id"] == "authenticated:api":
        cast(dict[str, object], rule["authorizer"])["handler"] = "allow"
    elif case == "reordered-mutators" and rule["id"] == "authenticated:api":
        cast(list[object], rule["mutators"]).reverse()
    elif case == "unsafe-protected-headers" and rule["id"] == "authenticated:api":
        header_mutator = cast(dict[str, object], cast(list[object], rule["mutators"])[1])
        header_config = cast(dict[str, object], header_mutator["config"])
        headers = cast(dict[str, object], header_config["headers"])
        headers["X-Email"] = "caller-value"
    elif case == "per-rule-override" and rule["id"] == "authenticated:api":
        cast(list[object], rule["authenticators"])[0] = {"handler": "cookie_session", "config": {}}


def _edit_ory_rule_policy(rule: dict[str, object], url: str, case: str) -> None:
    methods = cast(list[str], cast(dict[str, object], rule["match"])["methods"])
    if case == "admin-allow" and "_admin" in url:
        cast(dict[str, object], rule["authorizer"])["handler"] = "allow"
    elif (case == "admin-missing-delete" and "_admin" in url) or (
        case == "protected-missing-delete" and rule["id"] == "authenticated:api"
    ):
        methods.remove("DELETE")
    elif case == "public-post" and url.endswith("/health"):
        methods.append("POST")
    elif case == "preserve-host-override" and rule["id"] == "authenticated:api":
        cast(dict[str, object], rule["upstream"])["preserve_host"] = True
    elif case == "strip-path-override" and rule["id"] == "authenticated:api":
        cast(dict[str, object], rule["upstream"])["strip_path"] = "/users"


def _add_ory_upstream(rules: list[dict[str, object]], service: str, *, excluded: bool, bound: str) -> None:
    """Protect one independent literal path using the sanitized identity contract."""
    api_rule = next(rule for rule in rules if rule["id"] == "authenticated:api")
    added = copy.deepcopy(api_rule)
    added["id"] = f"authenticated:upstream:{service}"
    added["upstream"] = {"url": f"http://{service}:9000"}
    cast(dict[str, object], added["match"])["url"] = f"http://<[^/]+>/{service}<(/.*)?>"
    config = cast(dict[str, str], cast(dict[str, object], added["authorizer"])["config"])
    config["payload"] = config["payload"].replace('"service_id": "api"', f'"service_id": "{bound}"')
    token_and_headers = cast(list[object], added["mutators"])
    header_mutator = copy.deepcopy(token_and_headers[1])
    header_config = cast(dict[str, object], cast(dict[str, object], header_mutator)["config"])
    headers = cast(dict[str, object], header_config["headers"])
    headers.update({"Authorization": "", "Cookie": "", "X-Session-Token": ""})
    added["mutators"] = [header_mutator]
    _ = excluded
    rules.append(added)


@pytest.mark.parametrize(
    ("upstream", "expected_diagnostic"),
    [
        (("reports", True, "reports"), None),
        (
            ("reports", False, "reports"),
            None,
        ),
        (
            ("reports", True, "api"),
            "Protected Oathkeeper rules must bind verified subject to their own literal service",
        ),
        (
            ("reports", True, "billing"),
            "Protected Oathkeeper rules must bind verified subject to their own literal service",
        ),
        (("api", True, "api"), "Oathkeeper upstream rules must each own one unreserved literal path"),
        (("health", True, "health"), "Oathkeeper upstream rules must each own one unreserved literal path"),
        (("users", True, "users"), "Oathkeeper upstream rules must not overlap an application prefix: users"),
        (("documents", True, "documents"), "Oathkeeper upstream rules must not overlap an application prefix"),
    ],
    ids=[
        "documented",
        "not-excluded",
        "bound-to-api",
        "bound-elsewhere",
        "claims-api",
        "reserved-path",
        "users",
        "documents",
    ],
)
def test_ory_preparation_accepts_only_a_disjoint_literal_upstream(
    upstream: tuple[str, bool, str], expected_diagnostic: str | None, template_path: Path, tmp_path: Path
) -> None:
    service, excluded, bound = upstream
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)

    def edit_rules(rules: list[object]) -> None:
        _add_ory_upstream(cast(list[dict[str, object]], rules), service, excluded=excluded, bound=bound)

    _edit_ory_access_rules(destination, edit_rules)
    existing_names = {path.name for path in config_dir.iterdir()}
    prepared = _run_ory_prepare(destination, env)

    if expected_diagnostic is None:
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
        assert (config_dir / "kratos.json").exists()
        rules = yaml.safe_load((config_dir / "access-rules.yaml").read_text(encoding="utf-8"))
        added = next(rule for rule in rules if rule["id"] == "authenticated:upstream:reports")
        assert len(added["mutators"]) == 1
        headers = added["mutators"][0]["config"]["headers"]
        assert headers["Authorization"] == headers["Cookie"] == headers["X-Session-Token"] == ""
        assert headers["X-User-ID"] == "{{ print .Subject }}"
        assert headers["X-Email"] == "{{ print .Extra.identity.traits.email }}"
    else:
        assert prepared.returncode != 0, prepared.stdout
        assert expected_diagnostic in prepared.stderr, prepared.stdout + prepared.stderr
        assert {path.name for path in config_dir.iterdir()} == existing_names


@pytest.mark.parametrize(
    ("case", "expected_diagnostic"),
    [
        ("legacy-token-chain", "Oathkeeper upstream rules must use one sanitized identity header mutator"),
        ("missing-authorization", "Oathkeeper upstream rules must clear Authorization and Cookie"),
        ("nonempty-authorization", "Oathkeeper upstream rules must clear Authorization and Cookie"),
        ("missing-cookie", "Oathkeeper upstream rules must clear Authorization and Cookie"),
        ("nonempty-cookie", "Oathkeeper upstream rules must clear Authorization and Cookie"),
        ("altered-identity", "Oathkeeper protected rules must replace identity headers from the Kratos session"),
    ],
)
def test_ory_preparation_rejects_upstream_credential_forwarding(
    case: str,
    expected_diagnostic: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)

    def edit_rules(rules: list[object]) -> None:
        typed_rules = cast(list[dict[str, object]], rules)
        _add_ory_upstream(typed_rules, "reports", excluded=True, bound="reports")
        added = typed_rules[-1]
        if case == "legacy-token-chain":
            source = next(rule for rule in typed_rules if rule["id"] == "authenticated:api")
            added["mutators"] = copy.deepcopy(source["mutators"])
            return
        mutators = cast(list[object], added["mutators"])
        header = cast(dict[str, object], mutators[0])
        config = cast(dict[str, object], header["config"])
        headers = cast(dict[str, object], config["headers"])
        if case == "missing-authorization":
            del headers["Authorization"]
        elif case == "nonempty-authorization":
            headers["Authorization"] = "{{ print .Subject }}"
        elif case == "missing-cookie":
            del headers["Cookie"]
        elif case == "nonempty-cookie":
            headers["Cookie"] = "{{ print .Subject }}"
        elif case == "altered-identity":
            headers["X-User-ID"] = "caller-value"

    _edit_ory_access_rules(destination, edit_rules)
    existing_names = {path.name for path in config_dir.iterdir()}
    failed = _run_ory_prepare(destination, env)
    assert failed.returncode != 0, failed.stdout
    assert expected_diagnostic in failed.stderr, failed.stdout + failed.stderr
    assert {path.name for path in config_dir.iterdir()} == existing_names


def _add_ory_router(destination: Path, name: str) -> None:
    """Include one more API router, as a generated project would."""
    api = destination / "test_project/api"
    (api / f"{name}.py").write_text(
        "from fastapi import APIRouter\n\n"
        f'router = APIRouter(prefix="/{name}")\n\n\n'
        '@router.get("")\n'
        "async def listing() -> list[str]:\n"
        "    return []\n",
        encoding="utf-8",
    )
    routes = api / "routes.py"
    routes.write_text(routes.read_text(encoding="utf-8") + f"router.include_router({name}.router)\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("router", "listed", "expected_diagnostic"),
    [
        ("invoices", True, None),
        ("invoices", False, "missing from the rules: invoices; not served by a router: none"),
        (None, True, "missing from the rules: none; not served by a router: invoices"),
    ],
    ids=["router-and-rule", "router-without-rule", "rule-without-router"],
)
def test_ory_preparation_binds_protected_prefixes_to_the_routers(
    router: str | None, listed: bool, expected_diagnostic: str | None, template_path: Path, tmp_path: Path
) -> None:
    destination, _, env = _ory_prepare_project(template_path, tmp_path)
    if router is not None:
        _add_ory_router(destination, router)
    if listed:

        def add_prefix(rules: list[object]) -> None:
            typed = cast(list[dict[str, object]], rules)
            match = cast(dict[str, object], next(rule for rule in typed if rule["id"] == "authenticated:api")["match"])
            match["url"] = str(match["url"]).replace("|documents", "|documents|invoices")

        _edit_ory_access_rules(destination, add_prefix)

    prepared = _run_ory_prepare(destination, env)

    if expected_diagnostic is None:
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    else:
        assert prepared.returncode != 0, prepared.stdout
        assert expected_diagnostic in prepared.stderr, prepared.stdout + prepared.stderr


def test_ory_preparation_reads_a_keyword_route_path(template_path: Path, tmp_path: Path) -> None:
    destination, _, env = _ory_prepare_project(template_path, tmp_path)
    _add_ory_router(destination, "invoices")
    (destination / "test_project/api/invoices.py").write_text(
        "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
        '@router.get(path="/invoices")\nasync def listing() -> list[str]:\n    return []\n',
        encoding="utf-8",
    )

    prepared = _run_ory_prepare(destination, env)

    assert prepared.returncode != 0, prepared.stdout
    assert "missing from the rules: invoices; not served by a router: none" in prepared.stderr, prepared.stderr


ORY_SUPPORTED_INCLUDE = "supports only `router.include_router(<module>.router)`"
ORY_PLAIN_ROUTER = 'router = APIRouter(prefix="/invoices")'
ORY_PLAIN_INCLUDE = "router.include_router(invoices.router)\n"
ORY_DECORATORS_ONLY = "registers routes only with `@router.<method>` decorators in api/invoices.py"
ORY_NO_ROOT_ROUTES = "does not support a route registered on the APIRouter in api/routes.py"
ORY_EXTRA_HANDLER = "\n\nasync def replace() -> None:\n    return None\n"


class OryRouterForm(NamedTuple):
    """One registration style the route inventory cannot read, and its refusal."""

    module_file: str
    router_source: str
    routes_source: str
    expected_diagnostic: str


@pytest.mark.parametrize(
    "form",
    [
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            "from test_project.api.invoices import router as invoices_router\n"
            "router.include_router(invoices_router)\n",
            ORY_SUPPORTED_INCLUDE,
        ),
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            'router.include_router(invoices.router, prefix="/v1")\n',
            ORY_SUPPORTED_INCLUDE,
        ),
        OryRouterForm(
            "invoices.py",
            'PREFIX = "/invoices"\nrouter = APIRouter(prefix=PREFIX)',
            ORY_PLAIN_INCLUDE,
            "literal string APIRouter prefix in api/invoices.py",
        ),
        OryRouterForm(
            "invoices.py",
            'router = build_router(prefix="/invoices")',
            ORY_PLAIN_INCLUDE,
            "one `router = APIRouter(...)` in api/invoices.py",
        ),
        OryRouterForm(
            "invoices.py",
            f"{ORY_PLAIN_ROUTER}\nrouter.include_router(APIRouter())",
            ORY_PLAIN_INCLUDE,
            "nested include_router in api/invoices.py",
        ),
        OryRouterForm("invoices/__init__.py", ORY_PLAIN_ROUTER, ORY_PLAIN_INCLUDE, "no module file api/invoices.py"),
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            f'router = APIRouter(prefix="/v1")\n{ORY_PLAIN_INCLUDE}',
            "one `router = APIRouter(...)` in api/routes.py",
        ),
        OryRouterForm(
            "invoices.py",
            f'{ORY_PLAIN_ROUTER}\n\n\n@router.api_route("/all", methods=["PUT"]){ORY_EXTRA_HANDLER}',
            ORY_PLAIN_INCLUDE,
            ORY_DECORATORS_ONLY,
        ),
        OryRouterForm(
            "invoices.py",
            f'{ORY_PLAIN_ROUTER}{ORY_EXTRA_HANDLER}\n\nrouter.add_api_route("/all", replace, methods=["PUT"])',
            ORY_PLAIN_INCLUDE,
            ORY_DECORATORS_ONLY,
        ),
        OryRouterForm(
            "invoices.py",
            f'{ORY_PLAIN_ROUTER}{ORY_EXTRA_HANDLER}\n\nrouter.put("/all")(replace)',
            ORY_PLAIN_INCLUDE,
            ORY_DECORATORS_ONLY,
        ),
        OryRouterForm(
            "invoices.py",
            f'{ORY_PLAIN_ROUTER}\n\n\n@router.websocket("/stream"){ORY_EXTRA_HANDLER}',
            ORY_PLAIN_INCLUDE,
            ORY_DECORATORS_ONLY,
        ),
        OryRouterForm(
            "invoices.py",
            f'{ORY_PLAIN_ROUTER}\n\n\n@router.trace("/all"){ORY_EXTRA_HANDLER}',
            ORY_PLAIN_INCLUDE,
            ORY_DECORATORS_ONLY,
        ),
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            f'{ORY_PLAIN_INCLUDE}\n\n@router.put("/all"){ORY_EXTRA_HANDLER}',
            ORY_NO_ROOT_ROUTES,
        ),
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            f'{ORY_PLAIN_INCLUDE}\n\n@router.api_route("/all", methods=["PUT"]){ORY_EXTRA_HANDLER}',
            ORY_NO_ROOT_ROUTES,
        ),
        OryRouterForm(
            "invoices.py",
            ORY_PLAIN_ROUTER,
            f'{ORY_PLAIN_INCLUDE}{ORY_EXTRA_HANDLER}\n\nrouter.add_api_route("/all", replace, methods=["PUT"])\n',
            ORY_NO_ROOT_ROUTES,
        ),
    ],
    ids=[
        "aliased-router",
        "include-prefix",
        "computed-prefix",
        "router-factory",
        "nested-include",
        "router-package",
        "reassigned-root-router",
        "api-route-decorator",
        "add-api-route",
        "verb-called-directly",
        "websocket-decorator",
        "trace-decorator",
        "root-verb-decorator",
        "root-api-route",
        "root-add-api-route",
    ],
)
def test_ory_preparation_refuses_router_forms_it_cannot_read(
    form: OryRouterForm,
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, _, env = _ory_prepare_project(template_path, tmp_path)
    api = destination / "test_project/api"
    module = api / form.module_file
    module.parent.mkdir(exist_ok=True)
    module.write_text(
        f'from fastapi import APIRouter\n\n{form.router_source}\n\n\n@router.get("")\n'
        "async def listing() -> list[str]:\n    return []\n",
        encoding="utf-8",
    )
    routes = api / "routes.py"
    routes.write_text(routes.read_text(encoding="utf-8") + form.routes_source, encoding="utf-8")

    prepared = _run_ory_prepare(destination, env)

    assert prepared.returncode != 0, prepared.stdout
    assert form.expected_diagnostic in prepared.stderr, prepared.stdout + prepared.stderr


def _split_ory_protected_rules(rules: list[dict[str, object]], groups: tuple[tuple[str, str], ...]) -> None:
    """Split the explicit API route group and preserve the separate socket rule."""
    api_rule = next(rule for rule in rules if rule["id"] == "authenticated:api")
    match = cast(dict[str, object], api_rule["match"])
    split = [
        {**api_rule, "id": name, "match": {**match, "url": f"http://<[^/]+>/<((?:{prefixes})(?:/.*)?)>"}}
        for prefixes, name in groups
    ]
    rules[:] = [rule for rule in rules if rule["id"] != "authenticated:api"] + copy.deepcopy(split)


def _append_ory_overlapping_rule(rules: list[dict[str, object]]) -> None:
    """Add a second protected rule, with its own ID, that repeats one prefix."""
    _split_ory_protected_rules(rules, ((ORY_REQUIRED_PREFIXES, "first-protected"), ("users", "second-protected")))


def _edit_ory_access_rules_for_case(rules: list[object], case: str) -> None:
    typed = [cast(dict[str, object], rule) for rule in rules]
    if case == "duplicate-id":
        typed[-1]["id"] = typed[0]["id"]
    elif case == "blank-id":
        typed[0]["id"] = " "
    elif case == "overlapping-rules":
        _append_ory_overlapping_rule(typed)
        rules[:] = typed
    else:
        if case in ORY_PREFIX_CASES:
            _split_ory_protected_rules(typed, ((ORY_REQUIRED_PREFIXES, "prefix-protected"),))
            rules[:] = typed
        for rule in typed:
            match = cast(dict[str, object], rule["match"])
            url = str(match["url"])
            _edit_ory_rule_upstream(rule, url, case)
            _edit_ory_rule_match(match, url, case)
            _edit_ory_rule_authentication(rule, case)
            _edit_ory_rule_policy(rule, url, case)


def _mutate_rule_preparation_input(destination: Path, case: str) -> None:
    def edit_rules(rules: list[object]) -> None:
        _edit_ory_access_rules_for_case(rules, case)

    _edit_ory_access_rules(destination, edit_rules)


def _mutate_origin_preparation_input(destination: Path, case: str) -> None:
    edits = {
        "wildcard-secondary-origin": (
            ("serve", "public", "cors", "allowed_origins"),
            ["https://ory-gateway.test:8443", "https://*.example.org"],
        ),
        "malformed-secondary-origin": (
            ("serve", "public", "cors", "allowed_origins"),
            ["https://ory-gateway.test:8443", "https://bad_host.example.org"],
        ),
        "insecure-browser-origin": (
            ("serve", "public", "cors", "allowed_origins"),
            ["http://ory-gateway.test:8443"],
        ),
        "divergent-returns": (("selfservice", "allowed_return_urls"), ["https://other.example.org"]),
        "stale-ui": (("selfservice", "flows", "login", "ui_url"), "http://old.example.org/login"),
        "stale-logout": (
            ("selfservice", "flows", "logout", "after", "default_browser_return_url"),
            "http://old.example.org/login",
        ),
    }
    path, value = edits[case]
    _set_ory_embedded_value(destination, "k8s/kratos-config.yaml", "kratos.yaml", path, value)


def _mutate_handler_preparation_input(destination: Path, case: str) -> None:
    path, value = (
        (("mutators", "id_token", "config", "jwks_url"), "file:///tmp/jwks.json")
        if case == "invalid-jwks-mount"
        else (("authenticators", "cookie_session", "enabled"), False)
    )
    _set_ory_embedded_value(destination, "k8s/oathkeeper-config.yaml", "config.yaml", path, value)


RUNTIME_CONFIG_DELIVERY_CASES = {
    "public-kratos-env-file": ("fastapi-template", "env_file", "KRATOS_RUNTIME_CONFIG", "kratos-runtime-config"),
    "operator-oathkeeper-env-file": (
        "operator-api",
        "env_file",
        "OATHKEEPER_RUNTIME_CONFIG",
        "oathkeeper-runtime-config",
    ),
    "machine-kratos-env-file": ("machine-api", "env_file", "KRATOS_RUNTIME_CONFIG", "kratos-runtime-config"),
    "public-policy-token-env-file": ("fastapi-template", "env_file", "GATEWAY_POLICY_TOKEN", "gateway-policy-token"),
    "operator-registration-token-env-file": (
        "operator-api",
        "env_file",
        "KRATOS_REGISTRATION_TOKEN",
        "kratos-registration-token",
    ),
    "public-kratos-short-secret": (
        "fastapi-template",
        "short_secret",
        "KRATOS_RUNTIME_CONFIG",
        "kratos-runtime-config",
    ),
    "operator-oathkeeper-long-secret": (
        "operator-api",
        "long_secret",
        "OATHKEEPER_RUNTIME_CONFIG",
        "oathkeeper-runtime-config",
    ),
    "public-kratos-short-volume": (
        "fastapi-template",
        "short_volume",
        "KRATOS_RUNTIME_CONFIG",
        "kratos-runtime-config",
    ),
    "operator-oathkeeper-long-volume": (
        "operator-api",
        "long_volume",
        "OATHKEEPER_RUNTIME_CONFIG",
        "oathkeeper-runtime-config",
    ),
    "machine-kratos-long-volume": (
        "machine-api",
        "long_volume",
        "KRATOS_RUNTIME_CONFIG",
        "kratos-runtime-config",
    ),
    "kratos-oathkeeper-short-volume": (
        "kratos",
        "short_volume",
        "OATHKEEPER_RUNTIME_CONFIG",
        "oathkeeper-runtime-config",
    ),
    "oathkeeper-kratos-long-volume": (
        "oathkeeper",
        "long_volume",
        "KRATOS_RUNTIME_CONFIG",
        "kratos-runtime-config",
    ),
}
ORY_GATEWAY_CONTRACT_CASES = (
    "gateway-trust-disabled",
    "organization-claim",
    "literal-policy-token",
    *RUNTIME_CONFIG_DELIVERY_CASES,
)
CALLBACK_CREDENTIAL_ALIAS_CASES = {
    "public-environment-token-alias",
    "operator-environment-list-token-alias",
    "public-env-file-token-alias",
    "operator-environment-secret-alias",
}
COMPOSE_NETWORK_CASES = {
    "postgres-missing-machine-network",
    "postgres-missing-operator-network",
    "edge-joins-machine-network",
    "edge-joins-operator-network",
    "machine-joins-operator-network",
    "operator-joins-machine-network",
    "kratos-joins-operator-network",
    "oathkeeper-joins-operator-network",
    "machine-network-not-internal",
    "operator-network-not-internal",
    "ory-ui-joins-machine-network",
    "ory-ui-joins-operator-network",
    "mailpit-joins-machine-network",
    "mailpit-joins-operator-network",
    "gateway-operator-joins-machine-network",
    "gateway-operator-joins-operator-network",
    "app-migrate-joins-machine-network",
    "app-migrate-joins-operator-network",
    "kratos-migrate-joins-machine-network",
    "kratos-migrate-joins-operator-network",
    "rogue-service-joins-machine-network",
    "rogue-service-joins-operator-network",
    "other-service-shares-machine-network-namespace",
}
LISTENER_TARGET_CASES = {
    "public-command-private-target",
    "public-entrypoint-private-target",
    "operator-entrypoint-override",
    "machine-entrypoint-override",
}


def _mutate_runtime_config_delivery(destination: Path, case: str) -> None:
    service_name, delivery, variable_name, config_name = RUNTIME_CONFIG_DELIVERY_CASES[case]
    path = destination / "compose.kratos.yaml"
    compose = read_yaml(path)
    services = cast(dict[str, object], compose["services"])
    service = cast(dict[str, object], services[service_name])
    if delivery == "env_file":
        service["env_file"] = ["runtime-config.env"]
        (destination / "runtime-config.env").write_text(
            f"{variable_name}=redacted-test-value\n",
            encoding="utf-8",
        )
    elif delivery in {"short_secret", "long_secret"}:
        secrets = cast(list[object], service.setdefault("secrets", []))
        if delivery == "short_secret":
            secrets.append(config_name)
        else:
            secrets.append({"source": config_name, "target": f"/run/secrets/{config_name}"})
    else:
        mount_source = f"./secrets/{config_name}.yaml"
        mount_target = f"/run/secrets/{config_name}.yaml"
        volume: object
        if delivery == "short_volume":
            volume = f"{mount_source}:{mount_target}:ro"
        else:
            volume = {
                "type": "bind",
                "source": mount_source,
                "target": mount_target,
                "read_only": True,
            }
        volumes = cast(list[object], service.setdefault("volumes", []))
        volumes.append(volume)
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def _mutate_gateway_contract_input(destination: Path, case: str) -> None:
    if case == "gateway-trust-disabled":
        path = destination / "compose.kratos.yaml"
        compose = read_yaml(path)
        services = cast(dict[str, object], compose["services"])
        app = cast(dict[str, object], services["fastapi-template"])
        environment = cast(dict[str, object], app["environment"])
        environment["TRUST_GATEWAY_IDENTITY_HEADERS"] = "false"
        path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    elif case == "organization-claim":
        path = destination / "k8s/oathkeeper-config.yaml"
        manifest = read_yaml(path)
        data = cast(dict[str, object], manifest["data"])
        config = str(data["config.yaml"])
        data["config.yaml"] = config.replace('"aud": ["api"],', '"aud": ["api"], "org_id": null,')
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    elif case == "literal-policy-token":
        _replace_in_config_map(
            destination / "k8s/oathkeeper-config.yaml", "config.yaml", "__GATEWAY_POLICY_TOKEN__", "a" * 40
        )
    elif case in RUNTIME_CONFIG_DELIVERY_CASES:
        _mutate_runtime_config_delivery(destination, case)


def _mutate_callback_credential_alias(destination: Path, case: str) -> None:
    compose_path = destination / "compose.kratos.yaml"
    compose = read_yaml(compose_path)
    services = cast(dict[str, object], compose["services"])
    if case == "public-environment-token-alias":
        service = cast(dict[str, object], services["fastapi-template"])
        environment = cast(dict[str, object], service["environment"])
        environment["CALLBACK_TOKEN_ALIAS"] = "$" + "{GATEWAY_POLICY_TOKEN}"
    elif case == "operator-environment-list-token-alias":
        service = cast(dict[str, object], services["operator-api"])
        environment = cast(dict[str, object], service["environment"])
        service["environment"] = [f"{key}={value}" for key, value in environment.items()] + [
            "CALLBACK_TOKEN_ALIAS=$KRATOS_REGISTRATION_TOKEN"
        ]
    elif case == "public-env-file-token-alias":
        service = cast(dict[str, object], services["fastapi-template"])
        service["env_file"] = ["callback-alias.env"]
        (destination / "callback-alias.env").write_text(
            "CALLBACK_TOKEN_ALIAS=${KRATOS_REGISTRATION_TOKEN}\n",
            encoding="utf-8",
        )
    elif case == "operator-environment-secret-alias":
        service = cast(dict[str, object], services["operator-api"])
        secrets = cast(dict[str, object], compose.setdefault("secrets", {}))
        secrets["callback-policy-alias"] = {"environment": "GATEWAY_POLICY_TOKEN"}
        service["secrets"] = [{"source": "callback-policy-alias", "target": "policy-token"}]
    else:
        message = f"Unsupported callback credential alias case: {case}"
        raise AssertionError(message)
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def _mutate_compose_network(destination: Path, case: str) -> None:
    compose_path = destination / "compose.kratos.yaml"
    compose = read_yaml(compose_path)
    services = cast(dict[str, object], compose["services"])
    networks = cast(dict[str, object], compose["networks"])
    if case == "other-service-shares-machine-network-namespace":
        service = cast(dict[str, object], services["ory-ui"])
        service["network_mode"] = "service:machine-api"
    elif case == "postgres-missing-machine-network":
        postgres = cast(dict[str, object], services["postgres"])
        postgres_networks = cast(list[str], postgres["networks"])
        postgres_networks.remove("machine-internal")
    elif case == "postgres-missing-operator-network":
        postgres = cast(dict[str, object], services["postgres"])
        postgres_networks = cast(list[str], postgres["networks"])
        postgres_networks.remove("operator-internal")
    elif case in {"edge-joins-machine-network", "edge-joins-operator-network"}:
        edge = cast(dict[str, object], services["ory-edge"])
        edge_networks = cast(dict[str, object], edge["networks"])
        edge_networks["machine-internal" if case.endswith("machine-network") else "operator-internal"] = {}
    elif case in {
        "machine-joins-operator-network",
        "operator-joins-machine-network",
        "kratos-joins-operator-network",
        "oathkeeper-joins-operator-network",
    }:
        service_name = {
            "machine-joins-operator-network": "machine-api",
            "operator-joins-machine-network": "operator-api",
            "kratos-joins-operator-network": "kratos",
            "oathkeeper-joins-operator-network": "oathkeeper",
        }[case]
        service = cast(dict[str, object], services[service_name])
        service_networks = service["networks"]
        network_name = "machine-internal" if case == "operator-joins-machine-network" else "operator-internal"
        if isinstance(service_networks, list):
            service_networks.append(network_name)
        else:
            cast(dict[str, object], service_networks)[network_name] = {}
    elif case in {"machine-network-not-internal", "operator-network-not-internal"}:
        network_name = "machine-internal" if case.startswith("machine-") else "operator-internal"
        network = cast(dict[str, object], networks[network_name])
        network["internal"] = False
    elif case.endswith(("-joins-machine-network", "-joins-operator-network")):
        network_name = "machine-internal" if case.endswith("-joins-machine-network") else "operator-internal"
        service_name = case.removesuffix("-joins-machine-network").removesuffix("-joins-operator-network")
        service = cast(dict[str, object], services.setdefault(service_name, {"image": "busybox", "command": ["true"]}))
        service_networks = service.setdefault("networks", [])
        if isinstance(service_networks, list):
            service_networks.append(network_name)
        else:
            cast(dict[str, object], service_networks)[network_name] = {}
    else:
        message = f"Unsupported Compose network case: {case}"
        raise AssertionError(message)
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def _mutate_listener_target(destination: Path, case: str) -> None:
    compose_path = destination / "compose.kratos.yaml"
    compose = read_yaml(compose_path)
    services = cast(dict[str, object], compose["services"])
    service_name = {
        "public-command-private-target": "fastapi-template",
        "public-entrypoint-private-target": "fastapi-template",
        "operator-entrypoint-override": "operator-api",
        "machine-entrypoint-override": "machine-api",
    }[case]
    service = cast(dict[str, object], services[service_name])
    field_name = "command" if case == "public-command-private-target" else "entrypoint"
    service[field_name] = ["sh", "scripts/start.sh", "operator"]
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def _mutate_private_listener_contract(destination: Path, case: str) -> None:
    if case in CALLBACK_CREDENTIAL_ALIAS_CASES:
        _mutate_callback_credential_alias(destination, case)
    elif case in LISTENER_TARGET_CASES:
        _mutate_listener_target(destination, case)
    else:
        _mutate_compose_network(destination, case)


def _mutate_preparation_input(destination: Path, case: str) -> None:
    if case in {"invalid-yaml", "invalid-json", "invalid-rules", "untrusted-public-headers"}:
        _mutate_malformed_preparation_input(destination, case)
    elif case in {
        "wrong-webhook-path",
        "wrong-webhook-method",
        "missing-webhook-auth",
        "wrong-webhook-auth-type",
        "wrong-webhook-auth-location",
        "wrong-webhook-auth-name",
        "literal-webhook-credential",
        "webhook-response-ignore",
        "webhook-competing-header",
        "webhook-duplicate-placeholder",
        "credentialed-webhook",
        "reference-webhook",
        "public-webhook-destination",
        "public-webhook-trailing-dot",
        "operator-webhook-destination",
        "operator-webhook-trailing-dot",
        "custom-private-webhook-destination",
        "customer-origin-webhook-collision",
        "customer-origin-webhook-dns-collision",
        "customer-origin-webhook-ipv6-collision",
        "wrong-session-path",
        "malformed-session-url",
        "invalid-session-port",
        "reference-session",
        "wrong-policy-path",
        "reference-membership",
        "public-policy-destination",
        "public-policy-trailing-dot",
        "operator-policy-destination",
        "operator-policy-trailing-dot",
        "custom-private-policy-destination",
        "customer-origin-policy-collision",
        "customer-origin-policy-dns-collision",
        "customer-origin-policy-ipv6-collision",
        "reference-courier",
        "insecure-remote-smtp",
        "reference-public-base",
        "reference-admin-base",
        "invalid-public-base",
        "strict-cookie",
        "cookie-domain",
        "cookie-secure",
        "credentialed-smtp",
        "password-enabled",
    }:
        _mutate_service_preparation_input(destination, case)
    elif case in {
        "reference-upstream",
        "reserved-upstream-trailing-dot",
        "bad-upstream",
        "upstream-path",
        "admin-upstream",
        "broad-public-match",
        "broad-protected-match",
        "missing-coverage",
        "metrics-prefix",
        "repeated-prefix",
        "overlapping-rules",
        "wildcard-prefix",
        "admin-allow",
        "admin-missing-delete",
        "protected-missing-delete",
        "public-post",
        "preserve-host-override",
        "strip-path-override",
        "duplicate-id",
        "blank-id",
        "bypassed-membership",
        "reordered-mutators",
        "unsafe-protected-headers",
        "per-rule-override",
    }:
        _mutate_rule_preparation_input(destination, case)
    elif case in {
        "wildcard-secondary-origin",
        "malformed-secondary-origin",
        "insecure-browser-origin",
        "divergent-returns",
        "stale-ui",
        "stale-logout",
    }:
        _mutate_origin_preparation_input(destination, case)
    elif case in {"invalid-jwks-mount", "disabled-handler"}:
        _mutate_handler_preparation_input(destination, case)
    elif case in ORY_GATEWAY_CONTRACT_CASES:
        _mutate_gateway_contract_input(destination, case)
    elif case in CALLBACK_CREDENTIAL_ALIAS_CASES | COMPOSE_NETWORK_CASES | LISTENER_TARGET_CASES:
        _mutate_private_listener_contract(destination, case)
    elif case in ORY_RULE_EDITS:
        old, new = ORY_RULE_EDITS[case]
        _replace_in_config_map(destination / "k8s/oathkeeper-rules.yaml", "access-rules.yaml", old, new)
    elif case == "public-kratos-admin":
        _publish_kratos_admin(destination)
    else:
        _mutate_kratos_config(destination, case)


def _publish_kratos_admin(destination: Path) -> None:
    path = destination / "compose.kratos.yaml"
    source = path.read_text(encoding="utf-8")
    assert "http://kratos:4434" in source
    path.write_text(source.replace("http://kratos:4434", "https://kratos.example.org"), encoding="utf-8")


# Copier renders this file, so the Go template opening braces are never written literally.
def _go_action(body: str) -> str:
    return "{" + "{ " + body + " }}"


# Unsafe edits to the protected rules: (text to find, replacement).
ORY_RULE_EDITS = {
    "service-id-from-header": (
        '"service_id": "api"',
        '"service_id": ' + _go_action('print (.MatchContext.Header.Get "X-Service-ID") | toJson'),
    ),
    "subject-from-header": (
        _go_action("print .Subject | toJson"),
        _go_action('print (.MatchContext.Header.Get "X-User-ID") | toJson'),
    ),
    "caller-service-header": ('X-Service-ID: ""', 'X-Service-ID: "api"'),
    "narrowed-explicit-routes": ("|documents)(?:/.*)?)>", "|metrics)(?:/.*)?)>"),
}


def _replace_in_config_map(path: Path, key: str, old: str, new: str) -> None:
    manifest = read_yaml(path)
    data = cast(dict[str, object], manifest["data"])
    source = str(data[key])
    assert old in source, old
    data[key] = source.replace(old, new)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


@pytest.mark.parametrize(
    "case",
    [
        "wrong-name",
        "missing-key",
        "invalid-yaml",
        "invalid-json",
        "invalid-rules",
        "old-version",
        "registration-enabled",
        "untrusted-public-headers",
        "gateway-trust-disabled",
        "organization-claim",
        "literal-policy-token",
        *ORY_RULE_EDITS,
        "public-kratos-admin",
    ],
)
def test_ory_preparation_rejects_malformed_inputs(case: str, template_path: Path, tmp_path: Path) -> None:
    """Reject changed ConfigMap names, missing data and malformed extracted content."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)
    failed = _run_ory_prepare(destination, env)
    assert failed.returncode != 0, case
    assert not (config_dir / "kratos.json").exists()


def test_ory_preparation_accepts_custom_services_and_split_protected_rules(
    template_path: Path, tmp_path: Path
) -> None:
    """Preserve safe service addresses, cookie settings, and reordered route groups."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    assert _generated_kratos_config(destination)["version"] == "v26.2.0"
    origins = ["https://app.example.org", "https://admin.example.org"]

    def edit_kratos(config: dict[str, object]) -> None:
        updates = {
            ("serve", "public", "base_url"): "https://identity.example.org/",
            ("serve", "admin", "base_url"): "https://kratos-admin.auth.svc:9444",
            ("serve", "public", "cors", "allowed_origins"): origins,
            ("selfservice", "allowed_return_urls"): origins,
            ("selfservice", "default_browser_return_url"): f"{origins[0]}/",
            ("selfservice", "flows", "logout", "after", "default_browser_return_url"): f"{origins[0]}/login",
            (
                "selfservice",
                "flows",
                "registration",
                "after",
                "password",
                "hooks",
                0,
                "config",
                "url",
            ): "https://machine.apps.svc:8443/_admin/webhooks/kratos/registration",
            ("session", "cookie", "same_site"): "Strict",
            ("courier", "smtp", "connection_uri"): "smtp://relay.example.net:587",
        }
        for path, value in updates.items():
            _set_nested_value(config, path, value)
        for name in ("error", "settings", "recovery", "verification", "login", "registration"):
            _set_nested_value(config, ("selfservice", "flows", name, "ui_url"), f"{origins[0]}/{name}")

    _edit_ory_embedded_yaml(destination, "k8s/kratos-config.yaml", "kratos.yaml", edit_kratos)

    def edit_oathkeeper(config: dict[str, object]) -> None:
        _set_nested_value(
            config,
            ("authenticators", "cookie_session", "config", "check_session_url"),
            "http://identity.auth.svc:8443/sessions/whoami",
        )
        _set_nested_value(
            config,
            ("authenticators", "bearer_token", "config", "check_session_url"),
            "http://identity.auth.svc:8443/sessions/whoami",
        )
        _set_nested_value(
            config,
            ("authorizers", "remote_json", "config", "remote"),
            "https://machine.apps.svc:8443/_admin/internal/check-service",
        )

    _edit_ory_embedded_yaml(destination, "k8s/oathkeeper-config.yaml", "config.yaml", edit_oathkeeper)

    def edit_rules(rules: list[object]) -> None:
        typed = [cast(dict[str, object], rule) for rule in rules]
        _split_ory_protected_rules(
            typed,
            (
                ("users|organizations|memberships", "custom-primary-routes"),
                ("documents|realtime|redoc|healthz", "custom-realtime-routes"),
            ),
        )
        for index, rule in enumerate(typed):
            rule["id"] = f"custom-rule-{index}"
            if "upstream" in rule:
                cast(dict[str, object], rule["upstream"])["url"] = "http://api.apps.svc:8080"
        rules[:] = list(reversed(typed))

    _edit_ory_access_rules(destination, edit_rules)
    prepared = _run_ory_prepare(destination, env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    artifacts = {name: (config_dir / name).read_bytes() for name in ORY_ARTIFACT_NAMES}
    kratos = yaml.safe_load(artifacts["kratos.yaml"])
    assert kratos == json.loads(artifacts["kratos.json"])
    assert _nested_value(kratos, ("serve", "public", "base_url")) == "https://identity.example.org/"
    assert _nested_value(kratos, ("serve", "admin", "base_url")) == "https://kratos-admin.auth.svc:9444"
    assert _nested_value(kratos, ("serve", "public", "cors", "allowed_origins")) == origins
    assert _nested_value(kratos, ("selfservice", "allowed_return_urls")) == origins
    assert (
        _nested_value(
            kratos,
            ("selfservice", "flows", "registration", "after", "password", "hooks", 0, "config", "url"),
        )
        == "https://machine.apps.svc:8443/_admin/webhooks/kratos/registration"
    )
    assert _nested_value(kratos, ("session", "cookie", "same_site")) == "Strict"
    assert _nested_value(kratos, ("courier", "smtp", "connection_uri")) == "smtp://relay.example.net:587"
    assert _nested_value(kratos, ("selfservice", "methods", "password", "config")) == {}
    oathkeeper = yaml.safe_load(artifacts["oathkeeper.yaml"])
    assert _nested_value(oathkeeper, ("authenticators", "cookie_session", "config", "check_session_url")) == (
        "http://identity.auth.svc:8443/sessions/whoami"
    )
    assert _nested_value(oathkeeper, ("authorizers", "remote_json", "config", "remote")) == (
        "https://machine.apps.svc:8443/_admin/internal/check-service"
    )
    rules = yaml.safe_load(artifacts["access-rules.yaml"])
    assert rules == json.loads(artifacts["access-rules.json"])
    assert len(rules) == EXPECTED_CUSTOM_ORY_RULE_COUNT
    assert {rule["id"] for rule in rules} == {f"custom-rule-{i}" for i in range(EXPECTED_CUSTOM_ORY_RULE_COUNT)}
    assert all(
        cast(dict[str, object], rule["upstream"])["url"] == "http://api.apps.svc:8080"
        for rule in rules
        if "upstream" in rule
    )
    assert _run_ory_prepare(destination, env).returncode == 0
    assert artifacts == {name: (config_dir / name).read_bytes() for name in ORY_ARTIFACT_NAMES}


@pytest.mark.parametrize(
    ("case", "expected_diagnostic"),
    [
        ("credentialed-webhook", "web_hook URL must not contain credentials"),
        ("missing-webhook-auth", "Expected password registration web_hook auth to be a mapping"),
        ("wrong-webhook-auth-type", "must use API-key authentication"),
        ("wrong-webhook-auth-location", "one registration-token header placeholder"),
        ("wrong-webhook-auth-name", "one registration-token header placeholder"),
        ("literal-webhook-credential", "one registration-token header placeholder"),
        ("webhook-response-ignore", "must fail on an unsuccessful response"),
        ("webhook-competing-header", "must not define competing header sources"),
        ("webhook-duplicate-placeholder", "one registration-token header placeholder"),
        ("wrong-webhook-path", "web_hook URL must use its required callback path"),
        ("wrong-webhook-method", "web_hook must use POST"),
        ("wrong-session-path", "session check URL must use its required callback path"),
        ("malformed-session-url", "session check URL must not contain credentials"),
        ("invalid-session-port", "session check URL has an invalid host or port"),
        ("wrong-policy-path", "policy endpoint must use its required callback path"),
        ("invalid-public-base", "Kratos public base URL has an invalid host or port"),
        ("bad-upstream", "upstream URL must not contain whitespace"),
        (
            "reserved-upstream-trailing-dot",
            "Public Oathkeeper proxy rules must not target private machine or operator listeners",
        ),
        ("upstream-path", "upstream URL must be an origin without a path"),
        ("preserve-host-override", "must preserve the reference host and path behavior"),
        ("strip-path-override", "must preserve the reference host and path behavior"),
        ("disabled-handler", "handler cookie_session is disabled"),
        ("duplicate-id", "rule IDs must be unique nonblank strings"),
        ("blank-id", "rule IDs must be unique nonblank strings"),
        ("missing-coverage", "must cover every registered protected route prefix"),
        ("broad-public-match", "unrecognized or overly broad route match"),
        ("broad-protected-match", "unrecognized or overly broad route match"),
        ("public-post", "public routes must be unique GET matches"),
        ("admin-upstream", "must not forward to the application"),
        ("admin-allow", "admin authorizer must use the deny handler"),
        ("admin-missing-delete", "administrative deny rule must cover every supported HTTP method"),
        ("protected-missing-delete", "protected rules must cover every supported HTTP method"),
        ("metrics-prefix", "must exclude public, admin, and metrics paths"),
        ("repeated-prefix", "protected route prefixes must be unique"),
        ("overlapping-rules", "protected rules overlap on a route prefix"),
        ("wildcard-prefix", "unrecognized or overly broad route match"),
        ("bypassed-membership", "protected authorizer must use the remote_json handler"),
        ("reordered-mutators", "protected token mutator must use the id_token handler"),
        ("unsafe-protected-headers", "must replace identity headers from the Kratos session"),
        ("per-rule-override", "Oathkeeper cookie authenticator must use the cookie_session handler"),
        ("invalid-jwks-mount", "signing key must use the runtime secret mount"),
        ("insecure-remote-smtp", "SMTP relay must not contain a query or fragment"),
        ("credentialed-smtp", "SMTP relay must not contain credentials"),
        ("cookie-domain", "must be host-only with no secure override"),
        ("cookie-secure", "must be host-only with no secure override"),
        ("wildcard-secondary-origin", "browser origin must be a safe absolute URL"),
        ("malformed-secondary-origin", "browser origin must contain a valid host"),
        ("insecure-browser-origin", "Kratos browser origin must use an allowed URL scheme"),
        ("divergent-returns", "return allowlist must match its trusted origins"),
        ("stale-ui", "login UI URL does not match its primary origin"),
        ("stale-logout", "logout must return to the primary login page"),
    ],
)
def test_ory_preparation_rejects_unsafe_service_and_gateway_edits(
    case: str,
    expected_diagnostic: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject unsafe edits before writing any prepared artifact or leaking input values."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)
    existing_names = {path.name for path in config_dir.iterdir()}
    failed = _run_ory_prepare(destination, env)
    diagnostic = failed.stdout + failed.stderr
    assert failed.returncode != 0, case
    assert expected_diagnostic in failed.stderr, diagnostic
    assert "do-not-print" not in diagnostic, case
    assert {path.name for path in config_dir.iterdir()} == existing_names, case


# Each edit is one literal replacement in a shipped file, and the diagnostic it must earn.
ORY_EDGE_EDITS = {
    "bearer-not-whoami": (
        "k8s/oathkeeper-config.yaml",
        "bearer_token:\n        enabled: true",
        "bearer_token:\n        enabled: false",
        "must validate opaque Kratos sessions through whoami",
    ),
    "exposed-port": (
        "compose.kratos.yaml",
        '    command: ["serve", "-c", "/run/secrets/kratos.yaml", "--watch-courier"]\n',
        '    command: ["serve", "-c", "/run/secrets/kratos.yaml", "--watch-courier"]\n'
        '    ports: ["127.0.0.1:4433:4433"]\n',
        "Only the HTTPS edge may publish loopback ports",
    ),
    "public-bind": (
        "compose.kratos.yaml",
        '"127.0.0.1:${ORY_EDGE_PORT',
        '"0.0.0.0:${ORY_EDGE_PORT',
        "Only the HTTPS edge may publish loopback ports",
    ),
    "kratos-dev": (
        "compose.kratos.yaml",
        '"--watch-courier"]',
        '"--watch-courier", "--dev"]',
        "without development mode",
    ),
    "unpinned-edge": (
        "compose.kratos.yaml",
        "image: haproxy:3.2.29-alpine",
        "image: haproxy:latest",
        "must pin the HAProxy edge image",
    ),
    "edge-listener": (
        "scripts/ory-edge.cfg",
        "bind :__KRATOS_PORT__ ssl",
        "bind :8444 ssl",
        "listeners must use the two runtime TLS ports",
    ),
    "edge-origin": (
        "scripts/ory-edge.cfg",
        "bind :__KRATOS_PORT__ ssl",
        "acl extra_origin req.hdr(Origin) -i __TRUSTED_ORIGINS__\n    bind :__KRATOS_PORT__ ssl",
        "check exact origins on both TLS listeners",
    ),
}


@pytest.mark.parametrize("case", sorted(ORY_EDGE_EDITS))
def test_ory_preparation_rejects_an_unsafe_edge_or_bearer_edit(case: str, template_path: Path, tmp_path: Path) -> None:
    """Reject each launcher boundary edit before anything is written."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    relative_path, old, new, diagnostic = ORY_EDGE_EDITS[case]
    path = destination / relative_path
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1
    path.write_text(source.replace(old, new), encoding="utf-8")

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0
    assert diagnostic in failed.stderr, failed.stdout + failed.stderr
    assert not (config_dir / "kratos.json").exists()


def test_ory_reference_preparation_keeps_only_the_local_stack(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """The reference mode keeps its loopback and Compose destinations isolated."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    prepared = _run_ory_prepare(destination, env, "--reference")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    kratos_yaml = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    kratos_json = json.loads((config_dir / "kratos.json").read_text(encoding="utf-8"))
    assert kratos_yaml == kratos_json
    assert kratos_yaml["serve"]["public"]["base_url"] == "https://ory-gateway.test:14433/"
    assert kratos_yaml["serve"]["admin"]["base_url"] == "http://kratos:4434"
    assert kratos_yaml["selfservice"]["methods"]["password"]["config"]["haveibeenpwned_enabled"] is False


@pytest.mark.parametrize(
    "case",
    [
        "reference-courier",
        "reference-webhook",
        "reference-session",
        "reference-membership",
        "reference-upstream",
        "reference-public-base",
        "reference-admin-base",
        "strict-cookie",
    ],
)
def test_ory_reference_preparation_rejects_custom_destinations(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject each deployment destination separately in the isolated harness."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)
    failed = _run_ory_prepare(destination, env, "--reference")
    assert failed.returncode != 0, case
    assert "--reference requires the isolated Compose service addresses" in failed.stderr
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize(
    "case",
    [
        "public-webhook-destination",
        "public-webhook-trailing-dot",
        "operator-webhook-destination",
        "operator-webhook-trailing-dot",
        "public-policy-destination",
        "public-policy-trailing-dot",
        "operator-policy-destination",
        "operator-policy-trailing-dot",
    ],
)
def test_ory_ordinary_preparation_rejects_public_and_operator_callback_destinations(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Ordinary preparation also keeps both Ory callbacks off public and operator listeners."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    assert "must target the private machine listener" in failed.stderr
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize("case", sorted(RUNTIME_CONFIG_DELIVERY_CASES))
def test_ory_preparation_rejects_callback_runtime_config_on_unauthorized_services(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject private runtime files smuggled through env_file, volumes, or Compose secrets."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    diagnostic = failed.stdout + failed.stderr
    normalized_diagnostic = diagnostic.lower()
    assert any(
        expected in normalized_diagnostic
        for expected in (
            "runtime config",
            "runtime configuration",
            "must stay private to the",
        )
    )
    if case in {"kratos-oathkeeper-short-volume", "oathkeeper-kratos-long-volume"}:
        _, _, _, config_name = RUNTIME_CONFIG_DELIVERY_CASES[case]
        allowed_service = "oathkeeper" if config_name == "oathkeeper-runtime-config" else "kratos"
        assert f"runtime config mount {config_name} may only mount on: {allowed_service}" in normalized_diagnostic
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize("case", sorted(CALLBACK_CREDENTIAL_ALIAS_CASES))
def test_ory_preparation_rejects_callback_credential_aliases_on_unauthorized_services(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject callback credentials passed by aliases through environment files or secrets."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    assert "callback credential" in (failed.stdout + failed.stderr).lower()
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize("case", sorted(COMPOSE_NETWORK_CASES))
def test_ory_preparation_rejects_compose_network_isolation_regressions(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Keep private networks isolated and reject network namespace sharing."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    assert "network" in (failed.stdout + failed.stderr).lower()
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize("case", sorted(LISTENER_TARGET_CASES))
def test_ory_preparation_rejects_compose_listener_target_overrides(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """The public image command and fixed private commands cannot be replaced before launch."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    assert "Compose listener targets must use the image public target" in (failed.stdout + failed.stderr)
    assert not (config_dir / "kratos.json").exists()


def test_ory_ordinary_preparation_accepts_custom_private_callback_destinations(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Custom private DNS names remain valid outside the fixed reference stack."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, "custom-private-webhook-destination")
    _mutate_preparation_input(destination, "custom-private-policy-destination")

    prepared = _run_ory_prepare(destination, env)

    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    kratos = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    webhook = kratos["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"][0]["config"]
    assert webhook["url"] == "https://machine.apps.svc:8443/_admin/webhooks/kratos/registration"
    oathkeeper = yaml.safe_load((config_dir / "oathkeeper.yaml").read_text(encoding="utf-8"))
    policy_url = oathkeeper["authorizers"]["remote_json"]["config"]["remote"]
    assert policy_url == "https://machine.apps.svc:8443/_admin/internal/check-service"


@pytest.mark.parametrize(
    ("case", "customer_origin"),
    [
        ("customer-origin-webhook-collision", "https://api.apps.svc"),
        ("customer-origin-webhook-dns-collision", "https://api.apps.svc"),
        ("customer-origin-webhook-ipv6-collision", "https://[2001:0db8:0:0:0:0:0:1]"),
        ("customer-origin-policy-collision", "https://api.apps.svc"),
        ("customer-origin-policy-dns-collision", "https://API.APPS.SVC."),
        ("customer-origin-policy-ipv6-collision", "https://[2001:0db8:0:0:0:0:0:1]"),
    ],
)
def test_ory_ordinary_preparation_rejects_callback_origins_matching_custom_customer_upstreams(
    case: str,
    customer_origin: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject a callback sharing a customer upstream origin after URL normalization."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)

    def set_customer_origin(rules: list[object]) -> None:
        for raw_rule in rules:
            rule = cast(dict[str, object], raw_rule)
            upstream = rule.get("upstream")
            if isinstance(upstream, dict):
                upstream["url"] = customer_origin

    _edit_ory_access_rules(destination, set_customer_origin)
    failed = _run_ory_prepare(destination, env)

    assert failed.returncode != 0, case
    assert "must not share a customer upstream origin" in failed.stderr
    assert not (config_dir / "kratos.json").exists()


def test_ory_password_check_override_tracks_reference_inputs_only(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Keep an explicit password-check setting in both prepared formats."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, "password-enabled")
    prepared = _run_ory_prepare(destination, env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    for config in (
        yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8")),
        json.loads((config_dir / "kratos.json").read_text(encoding="utf-8")),
    ):
        assert (
            _nested_value(config, ("selfservice", "methods", "password", "config", "haveibeenpwned_enabled")) is True
        )


@pytest.mark.parametrize("case", ["reference-courier", "reference-session"])
def test_ory_one_custom_destination_keeps_the_password_breach_check(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """One non-reference destination is enough to leave the breach check enabled."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    _mutate_preparation_input(destination, case)
    prepared = _run_ory_prepare(destination, env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    for config in (
        yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8")),
        json.loads((config_dir / "kratos.json").read_text(encoding="utf-8")),
    ):
        password_config = _nested_value(config, ("selfservice", "methods", "password", "config"))
        assert "haveibeenpwned_enabled" not in cast(dict[str, object], password_config)


def test_ory_app_cors_edits_do_not_change_prepared_kratos_allowlists(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """An app-only .env change leaves the source Kratos browser lists untouched."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    before = _run_ory_prepare(destination, env)
    assert before.returncode == 0, before.stdout + before.stderr
    first = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    dotenv = destination / ".env"
    # Rendering skips setup tasks, so seed .env the way _tasks.py does.
    shutil.copyfile(destination / "dotenv.example", dotenv)
    dotenv_text = dotenv.read_text(encoding="utf-8")
    assert "CORS_ALLOWED_ORIGINS=https://ory-gateway.test:8443" in dotenv_text
    dotenv.write_text(
        dotenv_text.replace(
            "CORS_ALLOWED_ORIGINS=https://ory-gateway.test:8443",
            "CORS_ALLOWED_ORIGINS=https://app.example.org",
        ),
        encoding="utf-8",
    )
    after = _run_ory_prepare(destination, env)
    assert after.returncode == 0, after.stdout + after.stderr
    second = yaml.safe_load((config_dir / "kratos.yaml").read_text(encoding="utf-8"))
    assert first["serve"]["public"]["cors"]["allowed_origins"] == second["serve"]["public"]["cors"]["allowed_origins"]
    assert first["selfservice"]["allowed_return_urls"] == second["selfservice"]["allowed_return_urls"]


@pytest.mark.parametrize(
    "policy_token",
    [
        "short",
        "Abcdef12" * 3 + "Abcdef1",
        "a" * 32 + '"',
        "a" * 32 + "\\n",
        "a" * 32 + "\n  X-Injected: 1",
        "a" * 32 + " b",
        "abcdefg" * 6,
    ],
    ids=["short", "31-characters", "quote", "backslash", "newline", "space", "low-variety"],
)
def test_ory_launcher_rejects_tokens_that_would_alter_the_configuration(
    policy_token: str, template_path: Path, tmp_path: Path
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    failed = subprocess.run(
        [str(destination / "scripts/prepare-kratos.sh"), "--run", "version"],
        cwd=destination,
        env=env | {"GATEWAY_POLICY_TOKEN": policy_token},
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode != 0
    assert "GATEWAY_POLICY_TOKEN" in failed.stderr
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize(
    "case",
    ["blank", "short", "one-below-minimum", "low-variety", "unsafe", "placeholder", "policy-token"],
)
def test_ory_launcher_rejects_invalid_registration_tokens_before_compose(
    case: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    values = {
        "blank": "",
        "short": "short",
        "one-below-minimum": "Reg1stration.token-0123456789.A",
        "low-variety": "a" * 32,
        "unsafe": "Abcdef12" * 4 + "!",
        "placeholder": "__KRATOS_REGISTRATION_TOKEN__",
        "policy-token": env["GATEWAY_POLICY_TOKEN"],
    }
    registration_token = values[case]
    fake_bin = tmp_path / "invalid-token-bin"
    fake_bin.mkdir()
    compose_marker = tmp_path / "compose-invoked"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text('#!/bin/sh\n: > "$DOCKER_CALLED_FILE"\n', encoding="utf-8")
    fake_docker.chmod(0o755)
    invalid_env = env | {
        "KRATOS_REGISTRATION_TOKEN": registration_token,
        "DOCKER_CALLED_FILE": str(compose_marker),
        "PATH": f"{fake_bin}:{env['PATH']}",
    }
    failed = _run_ory_prepare(
        destination,
        invalid_env,
        "--run",
        "version",
    )

    assert failed.returncode != 0, case
    assert "KRATOS_REGISTRATION_TOKEN" in failed.stderr
    assert not registration_token or registration_token not in failed.stdout + failed.stderr
    assert not (config_dir / "kratos.json").exists()
    assert not compose_marker.exists()


@pytest.mark.parametrize(
    "name",
    ["POSTGRES_USER", "POSTGRES_PASSWORD", "SECRETS_COOKIE", "SECRETS_CIPHER", "OATHKEEPER_JWKS"],
)
def test_ory_preparation_requires_runtime_inputs(name: str, template_path: Path, tmp_path: Path) -> None:
    """Require runtime-only database and signing inputs before extraction."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    del env[name]
    failed = _run_ory_prepare(destination, env)
    assert failed.returncode != 0
    assert name in failed.stderr
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SECRETS_CIPHER", "c" * 31),
        ("SECRETS_CIPHER", "c" * 33),
        ("SECRETS_COOKIE", "c" * 31),
        ("POSTGRES_PASSWORD", "synthetic@password"),
        ("OATHKEEPER_JWKS", "not json"),
        ("OATHKEEPER_JWKS", '{"keys":[{"kty":"RSA","n":"public-only","e":"AQAB"}]}'),
        ("OATHKEEPER_JWKS", '{"keys":[{"kty":"RSA","alg":"RS512","use":"sig","kid":"a","d":"x"}]}'),
        ("OATHKEEPER_JWKS", '{"keys":[{"kty":"RSA","alg":"RS256","use":"sig","d":"x"}]}'),
        (
            "OATHKEEPER_JWKS",
            '{"keys":[{"kty":"RSA","alg":"RS256","use":"sig","kid":"a","d":"x"},'
            '{"kty":"RSA","alg":"RS256","use":"sig","kid":"a","d":"y"}]}',
        ),
        ("ORY_EDGE_PORT", "0"),
        ("ORY_EDGE_PORT", "65536"),
        ("ORY_EDGE_PORT", "edge"),
    ],
)
def test_ory_preparation_rejects_invalid_runtime_inputs(
    name: str,
    value: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject malformed secrets and signing keys before extraction."""
    destination, config_dir, env = _ory_prepare_project(template_path, tmp_path)
    failed = _run_ory_prepare(destination, env | {name: value})
    assert failed.returncode != 0
    assert name in failed.stderr
    assert not (config_dir / "kratos.json").exists()


@pytest.mark.parametrize(
    "origins",
    [
        "*",
        "",
        "http://localhost:5173,",
        "ftp://app.example.org",
        "https://app.example.org/path",
        "https://app.example.org?flow=1",
        "https://app.example.org#section",
        "https://user:pass@app.example.org",
        "http://localhost:65536",
        "https://bad_host.example.org",
        "http://localhost:5173,\nhttps://app.example.org",
    ],
)
def test_ory_rejects_untrusted_origin_values(
    origins: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Reject Ory browser origins that are not explicit HTTP(S) origins."""
    destination = tmp_path / "invalid-ory-origin"
    result = copy_project(
        template_path,
        destination,
        profile="ory",
        extra_answers=("--data", f"cors_origins={origins}"),
    )
    assert result.returncode != 0
    assert not (destination / "test_project").exists()


def test_description_and_sphinx_title_follow_name_and_slug(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Keep free-text metadata valid while a fixed slug remains stable."""
    description = 'Billing API \U0001f680 # notes with trailing "quotes" \\ <tag>'
    project_name = "Billing 'Service' \"Display\" \U0001f4b8"
    destination = tmp_path / "named-project"
    result = copy_project(
        template_path,
        destination,
        profile="minimal",
        answers={
            "project_name": project_name,
            "project_slug": "fixed_package",
            "description": description,
        },
    )
    assert_copy_succeeded(result, "minimal")

    project = tomllib.loads((destination / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "fixed_package"
    assert project["description"] == description
    assert (destination / "fixed_package/main.py").is_file()
    assert "from fixed_package" in (destination / "fixed_package/main.py").read_text(encoding="utf-8")
    docs_config = (destination / "docs/conf.py").read_text(encoding="utf-8")
    project_line = next(line for line in docs_config.splitlines() if line.startswith("project ="))
    assert ast.literal_eval(project_line.partition("=")[2].strip()) == project_name
    hatch = tomllib.loads((destination / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]
    assert hatch["build"]["targets"]["wheel"]["packages"] == ["fixed_package"]
    devspace = read_yaml(destination / "devspace.yaml")
    assert devspace["name"] == "fixed-package"


def git(repository: Path, *arguments: str) -> str:
    """Run git in one disposable repository and return its output."""
    executable = shutil.which("git")
    assert executable is not None
    command = [executable, "-C", str(repository), *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def commit_project(destination: Path) -> None:
    """Track the generated project; Copier only updates git-tracked ones."""
    for arguments in (("init", "--quiet"), ("add", "--all"), ("commit", "--quiet", "--message", "project")):
        git(destination, *arguments)


def legacy_project(
    template_path: Path,
    destination: Path,
    answers: Mapping[str, bool | str],
    legacy_files: tuple[str, ...] = (),
) -> Path:
    """Generate from a pre-profile revision whose successor is the current template.

    The legacy revision asks the retired questions, so ``copier update`` runs
    against the same history shape as a real pre-profile project.
    """
    source = destination.with_name(f"{destination.name}-source")
    source.mkdir()
    questions = {
        name: {"type": "bool" if isinstance(value, bool) else "str", "default": value}
        for name, value in answers.items()
    }
    metadata = {name: {"type": "str", "default": value} for name, value in LEGACY_METADATA.items()}
    config = {**metadata, **questions}
    (source / "copier.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    (source / "{{_copier_conf.answers_file}}.jinja").write_text(
        "{{ _copier_answers|to_nice_yaml -}}\n", encoding="utf-8"
    )
    for name in legacy_files:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text("legacy\n", encoding="utf-8")
    commit_project(source)
    git(source, "tag", "v1.0.0")

    for child in source.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(template_path, source, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    git(source, "add", "--all")
    git(source, "commit", "--quiet", "--message", "profiles")
    git(source, "tag", "v2.0.0")
    # The published template lives on this branch, which the documented commands name.
    git(source, "branch", "copier")

    copier = shutil.which("copier")
    assert copier is not None
    subprocess.run(
        [copier, "copy", str(source), str(destination), "--vcs-ref", "v1.0.0", "--defaults", "--trust"],
        check=True,
        capture_output=True,
    )
    commit_project(destination)
    return destination


def _reset_snapshot_source(source: Path, template_path: Path | None) -> str:
    """Replace prior template history with one untagged publication-shaped commit."""
    for child in source.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    if template_path is not None:
        shutil.copytree(template_path, source, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    else:
        config = {"project_name": "Test Project", "project_slug": "test_project", "auth_enabled": False}
        (source / "copier.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        (source / "{{_copier_conf.answers_file}}.jinja").write_text(
            "{{ _copier_answers|to_nice_yaml -}}\n", encoding="utf-8"
        )
    commit_project(source)
    git(source, "branch", "--move", "copier")
    git(source, "remote", "add", "origin", str(source))
    revision = git(source, "rev-parse", "refs/heads/copier").strip()
    assert git(source, "rev-list", "--count", "refs/heads/copier").strip() == "1"
    assert git(source, "rev-list", "--parents", "-n", "1", "refs/heads/copier").split() == [revision]
    return revision


def _snapshot_guidance_blocks(template_path: Path) -> tuple[str, ...]:
    """Read the runnable blocks from the staged update procedure."""
    getting_started = (template_path / "GETTING-STARTED.md").read_text(encoding="utf-8")
    update_section = getting_started.split("## Updating from Template", 1)[1].split("## Project Structure", 1)[0]
    blocks = tuple(re.findall(r"(?ms)^```bash\n(.*?)^```", update_section))
    assert len(blocks) == UPDATE_GUIDANCE_BASH_BLOCK_COUNT, (
        f"expected {UPDATE_GUIDANCE_BASH_BLOCK_COUNT} update-procedure Bash blocks, found {len(blocks)}"
    )
    return blocks


def _run_guidance_bash(
    script: str,
    cwd: Path,
    environment: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run one copied guidance block with only its documented shell state."""
    bash = shutil.which("bash")
    assert bash is not None
    env = dict(os.environ)
    env.update(environment)
    return subprocess.run([bash, "-ec", script], cwd=cwd, env=env, capture_output=True, text=True, check=False)


def _run_snapshot_preview(
    blocks: tuple[str, ...],
    source: Path,
    destination: Path,
    preview_root: Path,
) -> Path:
    """Run the documented exact-revision capture and isolated recopy blocks."""
    source_url = 'template_url="https://github.com/mattwwarren/fastapi-template.git"'
    local_source = f"template_url={shlex.quote(str(source))}"
    capture = blocks[0].replace(source_url, local_source)
    assert capture != blocks[0], "snapshot guidance source URL changed"
    result = _run_guidance_bash(capture, destination, {"TMPDIR": str(preview_root)})
    assert result.returncode == 0, result.stdout + result.stderr
    preview_match = re.search(r"(?m)^Preview: (.+)$", result.stdout)
    revision_match = re.search(r"(?m)^Template revision: ([0-9a-f]{40,64})$", result.stdout)
    assert preview_match is not None, result.stdout + result.stderr
    assert revision_match is not None, result.stdout + result.stderr
    preview = Path(preview_match.group(1))
    assert revision_match.group(1) == git(source, "rev-parse", "refs/heads/copier").strip()
    recopy = _run_guidance_bash(blocks[1], destination, {"preview": str(preview)})
    assert recopy.returncode == 0, recopy.stdout + recopy.stderr
    comparison = _run_guidance_bash(blocks[2], destination, {"preview": str(preview)})
    assert comparison.returncode == 0, comparison.stdout + comparison.stderr
    removal = f"D\t{preview}/current/test_project/core/auth.py"
    assert removal in comparison.stdout.splitlines(), comparison.stdout
    return preview


@pytest.mark.parametrize(
    ("recorded", "expanded"),
    [
        ("gh:owner/repo", "https://github.com/owner/repo.git"),
        ("gh:owner/repo.git", "https://github.com/owner/repo.git"),
        ("gl:owner/repo", "https://gitlab.com/owner/repo.git"),
        ("https://example.invalid/repo.git", "https://example.invalid/repo.git"),
    ],
)
def test_snapshot_guidance_expands_copier_source_shorthand(
    recorded: str,
    expanded: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Turn the recorded Copier shorthand into a URL plain Git can resolve."""
    capture = _snapshot_guidance_blocks(template_path)[0]
    expansion = re.search(r'(?ms)^case "\$template_url" in\n.*?^esac$', capture)
    assert expansion is not None, "snapshot guidance no longer expands source shorthand"
    assert capture.index(expansion.group(0)) < capture.index("git ls-remote")
    script = expansion.group(0) + "\nprintf '%s' \"$template_url\""
    result = _run_guidance_bash(script, tmp_path, {"template_url": recorded})
    assert result.returncode == 0, result.stderr
    assert result.stdout == expanded


class _SnapshotWorkspace(NamedTuple):
    """Paths for a generated project copied into a clean Git repository."""

    source: Path
    repository: Path
    destination: Path
    edited_file: Path
    project_only: Path
    answers_path: Path
    env_file: Path


class _SnapshotBaseline(NamedTuple):
    """Byte snapshots of files outside the published template candidate."""

    project: dict[str, bytes]
    answers: bytes
    env: bytes


def _create_snapshot_workspace(
    template_path: Path,
    tmp_path: Path,
    subdirectory: str,
) -> _SnapshotWorkspace:
    """Create a legacy project with committed local changes and a private env file."""
    project = legacy_project(
        template_path,
        tmp_path / "legacy-project",
        {"auth_enabled": False, "multi_tenant": False},
        legacy_files=("test_project/core/auth.py", "test_project/main.py"),
    )
    source = project.with_name(f"{project.name}-source")
    repository = tmp_path / "repository"
    destination = repository / subdirectory if subdirectory else repository
    if subdirectory:
        repository.mkdir()
        destination.parent.mkdir(parents=True)
    shutil.copytree(project, destination, ignore=shutil.ignore_patterns(".git"))
    commit_project(repository)

    edited_file = destination / "test_project/main.py"
    edited_file.write_text("locally edited and committed\n", encoding="utf-8")
    project_only = destination / "test_project/local_work.py"
    project_only.write_text("project-owned file\n", encoding="utf-8")
    git(repository, "add", "--all")
    git(repository, "commit", "--quiet", "--message", "local project edits")
    answers_path = destination / ".copier-answers.yml"
    env_file = keep_env(destination, b"DATABASE_URL=postgresql+psycopg://local:local@db:5432/local\n")
    assert git(repository, "status", "--porcelain", "--untracked-files=all") == ""
    return _SnapshotWorkspace(source, repository, destination, edited_file, project_only, answers_path, env_file)


def _capture_snapshot_baseline(workspace: _SnapshotWorkspace) -> _SnapshotBaseline:
    """Capture project files plus files omitted by rendered_files()."""
    return _SnapshotBaseline(
        rendered_files(workspace.destination),
        workspace.answers_path.read_bytes(),
        workspace.env_file.read_bytes(),
    )


def _assert_snapshot_candidate(
    preview: Path,
    workspace: _SnapshotWorkspace,
    target_revision: str,
    baseline: _SnapshotBaseline,
) -> None:
    """Verify the candidate records the pinned source and leaves the real project untouched."""
    project_head = (preview / "project-head").read_text(encoding="utf-8").strip()
    assert project_head == git(workspace.repository, "rev-parse", "HEAD").strip()
    assert (preview / "template-sha").read_text(encoding="utf-8").strip() == target_revision
    assert (preview / "current/.copier-answers.yml").read_bytes() == baseline.answers
    candidate_answers = read_yaml(preview / "candidate/.copier-answers.yml")
    assert Path(str(candidate_answers["_src_path"])).resolve() == workspace.source.resolve()
    candidate_revision = str(candidate_answers["_commit"])
    assert target_revision.startswith(candidate_revision), "candidate does not record the pinned template revision"
    assert git(workspace.source, "rev-parse", f"{candidate_revision}^{{commit}}").strip() == target_revision
    assert candidate_answers["project_slug"] == LEGACY_METADATA["project_slug"]
    assert candidate_answers["profile"] == "standalone"
    assert rendered_files(workspace.destination) == baseline.project
    assert workspace.answers_path.read_bytes() == baseline.answers
    assert workspace.env_file.read_bytes() == baseline.env


def _assert_preview_rejected_without_changes(
    result: subprocess.CompletedProcess[str],
    workspace: _SnapshotWorkspace,
    project_before: dict[str, bytes],
    answers_before: bytes,
    env_before: bytes,
) -> None:
    """Check the stale guard rejects and preserves all project-owned bytes."""
    assert result.returncode != 0
    assert "project changed since preview" in result.stderr
    assert rendered_files(workspace.destination) == project_before
    assert workspace.answers_path.read_bytes() == answers_before
    assert workspace.env_file.read_bytes() == env_before


def _assert_clean_head_advance_is_rejected(
    blocks: tuple[str, ...],
    preview: Path,
    workspace: _SnapshotWorkspace,
) -> None:
    """Reject a stale review even when the changed project tree is clean."""
    (workspace.repository / "post-preview.txt").write_text("committed after preview\n", encoding="utf-8")
    git(workspace.repository, "add", "--", "post-preview.txt")
    git(workspace.repository, "commit", "--quiet", "--message", "advance project after preview")
    assert git(workspace.repository, "status", "--porcelain", "--untracked-files=all") == ""
    expected_project = rendered_files(workspace.destination)
    expected_answers = workspace.answers_path.read_bytes()
    expected_env = workspace.env_file.read_bytes()
    result = _run_guidance_bash(blocks[3], workspace.destination, {"preview": str(preview)})
    _assert_preview_rejected_without_changes(result, workspace, expected_project, expected_answers, expected_env)


def _assert_dirty_tree_is_rejected(
    blocks: tuple[str, ...],
    preview: Path,
    workspace: _SnapshotWorkspace,
) -> None:
    """Reject tracked and untracked edits made after a successful preview."""
    clean_edit = workspace.edited_file.read_bytes()
    workspace.edited_file.write_text("uncommitted edit after preview\n", encoding="utf-8")
    untracked_file = workspace.destination / "local-untracked.txt"
    untracked_file.write_text("untracked after preview\n", encoding="utf-8")
    expected_project = rendered_files(workspace.destination)
    expected_answers = workspace.answers_path.read_bytes()
    expected_env = workspace.env_file.read_bytes()
    project_head = git(workspace.repository, "rev-parse", "HEAD").strip()
    assert git(workspace.repository, "status", "--porcelain", "--untracked-files=all")
    result = _run_guidance_bash(blocks[3], workspace.destination, {"preview": str(preview)})
    _assert_preview_rejected_without_changes(result, workspace, expected_project, expected_answers, expected_env)
    assert git(workspace.repository, "rev-parse", "HEAD").strip() == project_head
    workspace.edited_file.write_bytes(clean_edit)
    untracked_file.unlink()
    assert git(workspace.repository, "status", "--porcelain", "--untracked-files=all") == ""


def _selectively_adopt_snapshot(preview: Path, workspace: _SnapshotWorkspace) -> None:
    """Port only reviewed generated answers and one selected deletion."""
    obsolete_file = workspace.destination / "test_project/core/auth.py"
    assert obsolete_file.is_file()
    candidate_answers = (preview / "candidate/.copier-answers.yml").read_bytes()
    edited_bytes = workspace.edited_file.read_bytes()
    project_only_bytes = workspace.project_only.read_bytes()
    obsolete_file.unlink()
    workspace.answers_path.write_bytes(candidate_answers)
    assert read_yaml(workspace.answers_path)["profile"] == "standalone"
    assert workspace.answers_path.read_bytes() == candidate_answers
    assert workspace.edited_file.read_bytes() == edited_bytes
    assert workspace.project_only.read_bytes() == project_only_bytes
    assert workspace.env_file.read_bytes() == b"DATABASE_URL=postgresql+psycopg://local:local@db:5432/local\n"
    assert not obsolete_file.exists()


@pytest.mark.parametrize("subdirectory", ["", "services/api"])
@pytest.mark.usefixtures("offline_setup_tasks")
def test_snapshot_preview_rejects_stale_project_and_selectively_adopts(
    subdirectory: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Pin a one-commit source and reject changed project baselines in both layouts."""
    workspace = _create_snapshot_workspace(template_path, tmp_path, subdirectory)
    old_revision = str(read_yaml(workspace.answers_path)["_commit"])
    target_revision = _reset_snapshot_source(workspace.source, template_path)
    unavailable = subprocess.run(
        [
            shutil.which("git") or "git",
            "-C",
            str(workspace.source),
            "cat-file",
            "-e",
            f"{old_revision}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert unavailable.returncode != 0, "replaced snapshot unexpectedly retained the old revision"

    preview_root = tmp_path / "previews"
    preview_root.mkdir()
    blocks = _snapshot_guidance_blocks(template_path)
    baseline = _capture_snapshot_baseline(workspace)
    preview = _run_snapshot_preview(blocks, workspace.source, workspace.destination, preview_root)
    _assert_snapshot_candidate(preview, workspace, target_revision, baseline)
    accepted = _run_guidance_bash(blocks[3], workspace.destination, {"preview": str(preview)})
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr

    _assert_clean_head_advance_is_rejected(blocks, preview, workspace)
    fresh_preview = _run_snapshot_preview(blocks, workspace.source, workspace.destination, preview_root)
    accepted = _run_guidance_bash(blocks[3], workspace.destination, {"preview": str(fresh_preview)})
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    _assert_dirty_tree_is_rejected(blocks, fresh_preview, workspace)

    final_preview = _run_snapshot_preview(blocks, workspace.source, workspace.destination, preview_root)
    accepted = _run_guidance_bash(blocks[3], workspace.destination, {"preview": str(final_preview)})
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    _selectively_adopt_snapshot(final_preview, workspace)


@pytest.mark.usefixtures("offline_setup_tasks")
def test_snapshot_preview_stops_before_recopy_without_profile_question(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """A source without the profile question fails before candidate generation."""
    project = legacy_project(
        template_path,
        tmp_path / "legacy-no-profile",
        {"auth_enabled": False, "multi_tenant": False},
    )
    source = project.with_name(f"{project.name}-source")
    revision = _reset_snapshot_source(source, None)
    assert "profile:" not in (source / "copier.yaml").read_text(encoding="utf-8")
    assert git(source, "rev-parse", "refs/heads/copier").strip() == revision

    blocks = _snapshot_guidance_blocks(template_path)
    source_url = 'template_url="https://github.com/mattwwarren/fastapi-template.git"'
    capture = blocks[0].replace(source_url, f"template_url={shlex.quote(str(source))}")
    assert capture != blocks[0]
    preview_root = tmp_path / "previews"
    preview_root.mkdir()
    answers_path = project / ".copier-answers.yml"
    answers_before = answers_path.read_bytes()
    project_before = rendered_files(project)
    result = _run_guidance_bash(capture, project, {"TMPDIR": str(preview_root)})
    assert result.returncode != 0
    assert "this template revision has no profile question" in result.stderr
    assert rendered_files(project) == project_before
    assert answers_path.read_bytes() == answers_before
    candidates = [path / "candidate" for path in preview_root.iterdir()]
    assert candidates
    assert all(not list(candidate.iterdir()) for candidate in candidates)


@pytest.mark.parametrize("subdirectory", ["", "services/api"])
@pytest.mark.usefixtures("offline_setup_tasks")
def test_versioned_update_blocks_preview_then_apply_the_same_target(
    subdirectory: str,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Run the guide's versioned preview and apply blocks on the tagged fixture."""
    answers: dict[str, bool | str] = {"auth_enabled": False, "multi_tenant": False}
    repository = tmp_path / "repository"
    destination = repository / subdirectory
    project = legacy_project(
        template_path, tmp_path / "legacy", answers, legacy_files=("{{project_slug}}/core/auth.py",)
    )
    shutil.copytree(project, destination, ignore=shutil.ignore_patterns(".git"))
    commit_project(repository)
    preview_block, apply_block = _snapshot_guidance_blocks(template_path)[4:]

    preview_root = tmp_path / "preview"
    preview_root.mkdir()
    preview = _run_guidance_bash(preview_block, destination, {"TMPDIR": str(preview_root)})
    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert git(repository, "status", "--porcelain") == ""

    applied = _run_guidance_bash(apply_block, destination, {"target": "v2.0.0", "profile": "standalone"})
    assert applied.returncode == 0, applied.stdout + applied.stderr
    deleted = git(destination, "diff", "--name-only", "--diff-filter=D", "--relative").splitlines()
    assert deleted == ["test_project/core/auth.py"]
    assert deleted[0] in preview.stdout.splitlines(), preview.stdout


def test_fresh_render_rejects_obsolete_auth_inputs(template_path: Path, tmp_path: Path) -> None:
    """A retired auth answer must never fall back to the public default."""
    result = copy_project(template_path, tmp_path / "obsolete", extra_answers=("--data", "auth_enabled=true"))
    assert result.returncode != 0
    assert not (tmp_path / "obsolete" / "test_project").exists()


def test_invalid_profile_is_rejected(template_path: Path, tmp_path: Path) -> None:
    """Only the four profile names render."""
    result = copy_project(template_path, tmp_path / "invalid", profile="public")
    assert result.returncode != 0
    assert not (tmp_path / "invalid" / "test_project").exists()


@pytest.mark.parametrize("profile", PROFILES)
def test_same_profile_update_matches_fresh_output(profile: str, template_path: Path, tmp_path: Path) -> None:
    """Updating without changing the profile keeps the project unchanged."""
    destination = tmp_path / f"same-profile-{profile}"
    result = copy_project(
        template_path,
        destination,
        profile=None if profile == "standalone" else profile,
    )
    assert_copy_succeeded(result, profile)
    _assert_profile_summary(result, profile)
    commit_project(destination)
    copier = shutil.which("copier")
    assert copier is not None
    update = subprocess.run(
        [copier, "update", "--vcs-ref", "HEAD", "--defaults", "--trust", "--skip-tasks"],
        cwd=destination,
        capture_output=True,
        text=True,
        check=False,
    )
    assert update.returncode == 0, update.stdout + update.stderr
    _assert_profile_summary(update, profile)
    assert git(destination, "status", "--porcelain") == ""


def test_profile_change_is_rejected_during_update(
    template_path: Path,
    tmp_path: Path,
) -> None:
    """In-place updates keep the selected profile and preserve custom env."""
    destination = tmp_path / "stable-profile"
    result = copy_project(template_path, destination, profile="standalone")
    assert_copy_succeeded(result, "standalone")
    env_file = destination / ".env"
    env_file.write_text("DATABASE_URL=custom-value\n", encoding="utf-8")
    commit_project(destination)

    copier = shutil.which("copier")
    assert copier is not None
    update = subprocess.run(
        [copier, "update", "--vcs-ref", "HEAD", "--defaults", "--trust", "--skip-tasks", "--data", "profile=external"],
        cwd=destination,
        capture_output=True,
        text=True,
        check=False,
    )
    assert update.returncode != 0
    assert "Profile changes are not supported" in update.stdout + update.stderr
    assert env_file.read_text(encoding="utf-8") == "DATABASE_URL=custom-value\n"


def update_project(
    destination: Path,
    *arguments: str,
    skip_tasks: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``copier update`` with setup tasks unless a test opts out."""
    copier = shutil.which("copier")
    assert copier is not None
    command = [copier, "update", "--defaults", "--trust", *arguments]
    if skip_tasks:
        command.append("--skip-tasks")
    return subprocess.run(command, cwd=destination, capture_output=True, text=True, check=False)


def keep_env(destination: Path, content: bytes) -> Path:
    """Write an untracked ``.env`` the way a developer's project holds one."""
    git_dir = Path(git(destination, "rev-parse", "--absolute-git-dir").strip())
    (git_dir / "info").mkdir(exist_ok=True)
    exclude = git_dir / "info/exclude"
    old_excludes = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".env" not in old_excludes.splitlines():
        exclude.write_text(f"{old_excludes}.env\n", encoding="utf-8")
    env_file = destination / ".env"
    env_file.write_bytes(content)
    return env_file


def rendered_files(destination: Path) -> dict[str, bytes]:
    """Read the template-owned files, ignoring git and setup-task artifacts."""
    # Updates keep _tasks.py for legacy revisions; see copier.yaml _exclude.
    skipped = {".git", ".venv", "__pycache__", ".env", "uv.lock", ".copier-answers.yml", "_tasks.py"}
    return {
        str(path.relative_to(destination)): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file() and not skipped.intersection(path.relative_to(destination).parts)
    }


@pytest.fixture
def offline_setup_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let update tasks run without touching the network or this environment."""
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)


@pytest.mark.parametrize(
    "legacy_config",
    [
        LegacyProfileConfig(True, False, "auth0", ("external", "ory"), "standalone"),
        LegacyProfileConfig(False, True, "none", ("external", "ory"), "standalone"),
        LegacyProfileConfig(True, True, "ory", ("ory",), "external"),
        LegacyProfileConfig(False, False, "none", ("standalone",), "minimal"),
    ],
)
@pytest.mark.usefixtures("offline_setup_tasks")
def test_legacy_profile_mapping_requires_compatible_explicit_selection(
    legacy_config: LegacyProfileConfig,
    template_path: Path,
    tmp_path: Path,
) -> None:
    """Make the legacy answer mapping visible to the actual update validator."""
    answers: dict[str, bool | str] = {
        "auth_enabled": legacy_config.auth_enabled,
        "multi_tenant": legacy_config.multi_tenant,
        "auth_provider": legacy_config.auth_provider,
    }
    custom_env = b"DATABASE_URL=postgresql+psycopg://custom:custom@db:5432/custom\n"

    for target_profile in legacy_config.accepted_profiles:
        destination = legacy_project(template_path, tmp_path / f"legacy-{target_profile}", answers)
        env_file = keep_env(destination, custom_env)
        update = update_project(destination, "--data", f"profile={target_profile}")
        assert update.returncode == 0, update.stdout + update.stderr
        if target_profile == "standalone":
            assert LEGACY_WARNING_TEXT in " ".join((update.stdout + update.stderr).split())
        assert env_file.read_bytes() == custom_env

        recorded = read_yaml(destination / ".copier-answers.yml")
        assert recorded["profile"] == target_profile
        assert recorded["project_slug"] == LEGACY_METADATA["project_slug"]
        assert recorded["_commit"] == "v2.0.0"

        fresh = tmp_path / f"fresh-{target_profile}"
        assert_copy_succeeded(copy_project(template_path, fresh, profile=target_profile), target_profile)
        updated_files, fresh_files = rendered_files(destination), rendered_files(fresh)
        assert sorted(updated_files.keys() ^ fresh_files.keys()) == []
        assert [name for name, content in fresh_files.items() if updated_files[name] != content] == []

    rejected_destination = legacy_project(template_path, tmp_path / "legacy-rejected", answers)
    rejected = update_project(rejected_destination, "--data", f"profile={legacy_config.rejected_profile}")
    assert rejected.returncode != 0
    assert "this legacy" in (rejected.stdout + rejected.stderr).lower()
    assert git(rejected_destination, "status", "--porcelain") == ""

    missing_destination = legacy_project(template_path, tmp_path / "legacy-missing-selection", answers)
    missing = update_project(missing_destination)
    assert missing.returncode != 0
    assert MISSING_SELECTION_ERROR in missing.stdout + missing.stderr
    assert git(missing_destination, "status", "--porcelain") == ""


def test_pre_profile_env_still_configures_standalone(
    template_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retained ``.env`` of a public project must not stop the updated app."""
    answers: dict[str, bool | str] = {"auth_enabled": False, "multi_tenant": False}
    destination = legacy_project(template_path, tmp_path / "pre-profile-env", answers)
    env_file = keep_env(destination, PRE_PROFILE_DOTENV.read_bytes())
    update = update_project(destination, "--data", "profile=standalone", skip_tasks=True)
    assert update.returncode == 0, update.stdout + update.stderr
    for name in [line.partition("=")[0] for line in env_file.read_text(encoding="utf-8").splitlines()]:
        monkeypatch.delenv(name, raising=False)

    command = [
        sys.executable,
        "-c",
        "from test_project.core.config import Settings; Settings().validate_config()",
    ]
    configured = subprocess.run(command, cwd=destination, capture_output=True, text=True, check=False)
    assert configured.returncode == 0, configured.stderr

    monkeypatch.setenv("AUTH_PROVIDER_TYPE", "ory")
    refused = subprocess.run(command, cwd=destination, capture_output=True, text=True, check=False)
    assert refused.returncode != 0
    assert "AUTH_PROVIDER_TYPE" in refused.stderr


@pytest.mark.parametrize("missing", ["cache", "services", "tests/unit/cache", "realtime", "alembic/versions"])
def test_staging_rejects_missing_selections(missing: str, tmp_path: Path) -> None:
    """A renamed directory or emptied revision set must not be skipped silently."""
    checkout = tmp_path / "checkout"
    shutil.copytree(Path(__file__).resolve().parents[1], checkout, ignore=shutil.ignore_patterns(*UNSTAGED))
    shutil.rmtree(checkout / missing if missing.startswith("alembic") else checkout / "fastapi_template" / missing)

    result = subprocess.run(
        [str(checkout / "scripts/templatize.sh"), str(tmp_path / "staged")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert missing in result.stderr
