"""Generate and exercise the FastAPI, React and worker templates together.

This standalone suite uses only pytest's temporary-directory fixtures and the
pytest-docker plugin's ``docker_ip`` and ``docker_services`` fixtures for its
shared PostgreSQL and Redis services. ``fastapi_template/tests/conftest.py``
is reference material for the seed shape; its application-local database and
Redis fixtures are not available here and must not be requested by this suite.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import psycopg
import pytest
import redis
import yaml
from pytest_docker.plugin import Services

API_ROOT = Path(__file__).resolve().parents[2]
STACK_ROOT = API_ROOT / "tests" / "stack"
CONTRACT_LINK = "https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract"
API_ORIGIN = "http://localhost:5173"
API_PORT = 8000
GATEWAY_PORT = 8001
VITE_PORT = 5173
POSTGRES_PORT = 5432
REDIS_PORT = 6379
WORKER_HEALTH_PORT = 8080
POSTGRES_CREDENTIAL = "app"
GATEWAY_ISSUER = "https://stack-gateway.test/"
GATEWAY_AUDIENCE = "fastapi-template-stack-contract"
GATEWAY_SUBJECT_A = "e212f2da-2d8c-49c5-a856-0e008fed94c1"
HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
SOCKET_ORIGIN_REJECTED = 400
EVENT_NAMES = (
    "task_status_changed",
    "task_progress",
    "task_completed",
    "task_failed",
)
EXPECTED_CONTRACT: dict[str, object] = {
    "ports": {"api": API_PORT, "react_vite": VITE_PORT, "worker_health": WORKER_HEALTH_PORT},
    "http": {
        "default_origin": API_ORIGIN,
        "cors_variable": "CORS_ALLOWED_ORIGINS",
        "cors_format": "comma-separated origins",
        "react_api_url": "http://localhost:8000",
        "react_api_url_override": "Copier api_url or VITE_API_URL",
    },
    "openapi": {
        "path_relative_to_each_project": "../specs/openapi.json",
        "export_command": "scripts/export-openapi.sh",
        "generation_order": [
            "export FastAPI OpenAPI spec",
            "run React OPENAPI_FILE=../specs/openapi.json npm run generate:types",
            "run React npm run build",
        ],
    },
    "socketio": {
        "path": "/ws/socket.io/",
        "cors_origins": "inherits CORS_ALLOWED_ORIGINS unless SOCKETIO_CORS_ORIGINS is set",
        "room": "org:<org_id>",
        "organization_selector": "auth.org_id",
    },
    "events": {
        "catalog": "fastapi_template/api/realtime_schemas.py",
        "discriminators": {name: name for name in EVENT_NAMES},
    },
    "authentication": {
        "browser_session": (
            "host-only Secure HttpOnly Lax Kratos cookie; native bearer is an opaque Kratos session token"
        ),
        "gateway_rule": (
            "Oathkeeper authenticated:api and authenticated:api-socket with cookie_session or bearer_token"
        ),
        "gateway_edge": (
            "loopback HTTPS HAProxy; /api strips once, /ws/socket.io stays unchanged, "
            "Kratos uses a second TLS listener"
        ),
        "upstream_credential": "id_token mutator forwards Authorization: Bearer JWT",
        "http_identity": (
            "trusted X-User-ID and X-Email; tenant routes require a selected organization with mapped-user membership"
        ),
        "socket_identity": "gateway JWT plus auth.org_id checked for membership",
        "http_middleware": "AuthMiddleware remains opt-in",
        "react_provider": "SocketProvider remains cookie-based; React does not handle gateway JWTs",
    },
}

pytestmark = pytest.mark.timeout(1800)


@dataclass(frozen=True)
class StackProjects:
    """Generated project roots and shared OpenAPI location."""

    api: Path
    custom_api: Path
    react: Path
    worker: Path
    spec: Path


@pytest.fixture(scope="session")
def docker_compose_file() -> str:
    """Use the repository's pinned PostgreSQL and Redis services."""
    return str(API_ROOT / "tests" / "docker-compose.yml")


@pytest.fixture(scope="session")
def docker_compose_project_name() -> str:
    """Give each invocation its own Compose namespace."""
    return f"stack_contract_{uuid4().hex[:12]}"


def _run(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = 300,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    resolved_command = list(command)
    assert resolved_command, "Command must not be empty"
    resolved_command[0] = _executable(resolved_command[0])
    result = subprocess.run(
        resolved_command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode != 0:
        message = (
            f"Command failed ({result.returncode}): {' '.join(command)}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        raise RuntimeError(message)
    return result


def _executable(name: str) -> str:
    executable = shutil.which(name)
    assert executable is not None, f"Required executable is missing from PATH: {name}"
    return executable


def _project_env(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env.pop("PYTHONPATH", None)
    if overrides:
        env.update(overrides)
    return env


def _source_path(variable: str) -> Path:
    value = os.environ.get(variable)
    assert value, f"{variable} must name the checked-out sibling template"
    source = Path(value).resolve()
    assert source.is_dir(), f"{variable} is not a directory: {source}"
    assert (source / "scripts" / "templatize.sh").is_file(), f"{variable} is missing scripts/templatize.sh: {source}"
    return source


def _generate_project(
    source: Path,
    destination: Path,
    *,
    project_name: str,
    project_slug: str,
    answers: Mapping[str, str] | None = None,
) -> None:
    template_dir = destination.parent / f"{destination.name}-template"
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(["bash", str(source / "scripts" / "templatize.sh"), str(template_dir)], cwd=source)
    command = [
        "copier",
        "copy",
        str(template_dir),
        str(destination),
        "--defaults",
        "--trust",
        "--data",
        f"project_name={project_name}",
        "--data",
        f"project_slug={project_slug}",
    ]
    for name, value in (answers or {}).items():
        command.extend(("--data", f"{name}={value}"))
    _run(command, cwd=source, timeout=300)


def _load_yaml_mapping(path: Path) -> dict[str, object]:
    raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict), f"Expected a YAML mapping in {path}"
    assert all(isinstance(key, str) for key in raw), f"Expected string keys in YAML mapping {path}"
    return {cast(str, key): value for key, value in raw.items()}


def _dotenv_value(paths: Sequence[Path], key: str) -> str:
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{key}="):
                return line.partition("=")[2].strip().strip("\"'")
    pytest.fail(f"Could not find {key} in {[str(path) for path in paths]}")


def _assert_contract_document(path: Path) -> None:
    contents = path.read_text(encoding="utf-8")
    assert "### Stack contract" in contents, f"{path} is missing its Stack contract section"
    assert "### Oathkeeper" in contents, f"{path} is missing its Oathkeeper section"
    section = contents.split("### Stack contract", maxsplit=1)[1].split("### Oathkeeper", maxsplit=1)[0]
    match = re.search(r"```json\s*(.*?)\s*```", section, re.DOTALL)
    assert match is not None, f"{path} is missing its JSON stack contract block"
    parsed: object = json.loads(match.group(1))
    assert parsed == EXPECTED_CONTRACT, f"Stack contract drift in {path}: {parsed!r}"


def _assert_sibling_architecture(source: Path, role: str) -> None:
    path = source / "ARCHITECTURE.md"
    assert path.is_file(), f"{role} template is missing ARCHITECTURE.md"
    contents = path.read_text(encoding="utf-8")
    required = {
        "react": (
            CONTRACT_LINK,
            "VITE_API_URL",
            "SocketProvider",
            "generate:types",
            "auth.org_id",
            "/ws/socket.io/",
            "8000",
            "5173",
        ),
        "worker": (
            CONTRACT_LINK,
            "../specs/openapi.json",
            "worker health",
            "8080",
            "org:<org_id>",
            "realtime/contracts.py",
            "drift",
            "task_completed",
        ),
    }[role]
    missing = [value for value in required if value not in contents]
    assert not missing, f"{role} ARCHITECTURE.md does not document the stack contract: {missing}"


def _assert_generated_output(source: Path, project: Path, role: str) -> None:
    assert not project.resolve().is_relative_to(source.resolve()), (
        f"Generated {role} output is inside its source tree: {project}"
    )
    for forbidden in ("tests/stack", ".stack-sources", ".cw", ".templatized"):
        assert not (project / forbidden).exists(), f"Generated {role} project contains template-only path {forbidden}"


def _assert_cors_and_socket_origins(api_root: Path) -> None:
    preflight_headers = {
        "Origin": API_ORIGIN,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization,content-type,x-selected-org",
    }
    accepted = httpx.options(f"http://127.0.0.1:{API_PORT}/users", headers=preflight_headers, timeout=10)
    assert accepted.status_code == HTTP_OK
    assert accepted.headers.get("access-control-allow-origin") == API_ORIGIN
    assert accepted.headers.get("access-control-allow-credentials") == "true"
    allowed_headers = accepted.headers.get("access-control-allow-headers", "").lower().split(",")
    assert "x-selected-org" in {header.strip() for header in allowed_headers}

    rejected_headers = {**preflight_headers, "Origin": "https://unrelated.example"}
    rejected = httpx.options(f"http://127.0.0.1:{API_PORT}/users", headers=rejected_headers, timeout=10)
    assert rejected.status_code != HTTP_OK
    assert rejected.headers.get("access-control-allow-origin") != "https://unrelated.example"

    inherited = httpx.get(
        f"http://127.0.0.1:{API_PORT}/ws/socket.io/",
        params={"EIO": "4", "transport": "polling"},
        headers={"Origin": API_ORIGIN},
        timeout=10,
    )
    assert inherited.status_code == HTTP_OK
    assert inherited.headers.get("access-control-allow-origin") == API_ORIGIN
    unrelated = httpx.get(
        f"http://127.0.0.1:{API_PORT}/ws/socket.io/",
        params={"EIO": "4", "transport": "polling"},
        headers={"Origin": "https://unrelated.example"},
        timeout=10,
    )
    assert unrelated.status_code == SOCKET_ORIGIN_REJECTED
    assert unrelated.headers.get("access-control-allow-origin") != "https://unrelated.example"

    # A non-default origin, so inheritance cannot pass on a hardcoded default.
    override_check = (
        "from fastapi_template.core.config import Settings; "
        "from fastapi_template.realtime.server import _build_cors_origins; "
        "assert _build_cors_origins(Settings(CORS_ALLOWED_ORIGINS='http://localhost:5199')) "
        "== ['http://localhost:5199']; "
        "assert _build_cors_origins(Settings(CORS_ALLOWED_ORIGINS='http://localhost:5199', "
        "SOCKETIO_CORS_ORIGINS='http://localhost:5174')) == ['http://localhost:5174']"
    )
    _run(["uv", "run", "python", "-c", override_check], cwd=api_root, env=_project_env())


def _wait_for_url(url: str, process: subprocess.Popen[bytes], timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    last_error = "no response"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            message = f"Server process exited with status {process.returncode} before {url} became ready"
            raise RuntimeError(message)
        try:
            response = httpx.get(url, timeout=2)
            if response.status_code == HTTP_OK:
                return
            last_error = f"HTTP {response.status_code}"
        except httpx.HTTPError as error:
            last_error = str(error)
        time.sleep(0.25)
    message = f"Server did not become ready at {url}: {last_error}"
    raise TimeoutError(message)


def _assert_port_available(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        # Match the servers: TIME_WAIT from a previous run is not a collision.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as error:
            message = f"Required stack port {port} is already in use"
            raise RuntimeError(message) from error


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=15)


def _assert_postgres_ready(host: str, port: int) -> bool:
    try:
        with psycopg.connect(
            host=host,
            port=port,
            user="app",
            password=POSTGRES_CREDENTIAL,
            dbname="app_test",
            connect_timeout=2,
        ):
            return True
    except psycopg.OperationalError:
        return False


def _assert_redis_ready(host: str, port: int) -> bool:
    client = redis.Redis(host=host, port=port, db=0, socket_connect_timeout=2, socket_timeout=2)
    try:
        return bool(client.ping())
    except redis.RedisError:
        return False
    finally:
        client.close()


def _wait_for_test_services(docker_ip: str, docker_services: Services) -> tuple[int, str]:
    postgres_port = docker_services.port_for("postgres", POSTGRES_PORT)
    redis_port = docker_services.port_for("redis", REDIS_PORT)
    docker_services.wait_until_responsive(
        timeout=45,
        pause=0.5,
        check=lambda: _assert_postgres_ready(docker_ip, postgres_port),
    )
    docker_services.wait_until_responsive(
        timeout=45,
        pause=0.5,
        check=lambda: _assert_redis_ready(docker_ip, redis_port),
    )
    return postgres_port, f"redis://{docker_ip}:{redis_port}/0"


def _generate_stack_projects(output_root: Path, react_source: Path, worker_source: Path) -> StackProjects:
    api_project = output_root / "api"
    custom_api_project = output_root / "api-custom"
    react_project = output_root / "react"
    worker_project = output_root / "worker"
    _generate_project(
        API_ROOT,
        api_project,
        project_name="Stack API Contract",
        project_slug="fastapi_template",
        answers={"profile": "external"},
    )
    _generate_project(
        API_ROOT,
        custom_api_project,
        project_name="Stack API Custom Origins",
        project_slug="stack_api_custom",
        answers={
            "profile": "external",
            "cors_origins": "http://localhost:5174,https://app.example.com",
        },
    )
    _generate_project(
        react_source,
        react_project,
        project_name="Stack React Contract",
        project_slug="stack-react-contract",
    )
    _generate_project(
        worker_source,
        worker_project,
        project_name="Stack Worker Contract",
        project_slug="worker_template",
    )
    for project, source, role in (
        (api_project, API_ROOT, "api"),
        (custom_api_project, API_ROOT, "api-custom"),
        (react_project, react_source, "react"),
        (worker_project, worker_source, "worker"),
    ):
        _assert_generated_output(source, project, role)

    return StackProjects(
        api=api_project,
        custom_api=custom_api_project,
        react=react_project,
        worker=worker_project,
        spec=output_root / "specs" / "openapi.json",
    )


def _assert_api_project_defaults(api_project: Path, custom_api_project: Path) -> None:
    api_answers = _load_yaml_mapping(api_project / ".copier-answers.yml")
    assert api_answers.get("profile") == "external", f"Unexpected generated API profile: {api_answers!r}"
    assert api_answers.get("cors_origins") == API_ORIGIN, f"Unexpected generated API CORS answer: {api_answers!r}"
    for path in (api_project / ".env", api_project / "dotenv.example"):
        assert _dotenv_value((path,), "CORS_ALLOWED_ORIGINS") == API_ORIGIN, (
            f"Generated API CORS origin did not reach {path}"
        )

    # The API has no port answer, so the contract port lives in its runtime files.
    for relative_path, declaration in (
        ("scripts/start.sh", f'port="${{PORT:-{API_PORT}}}"'),
        ("Dockerfile", f"EXPOSE {API_PORT}\n"),
        ("devspace.yaml", f"containerPort: {API_PORT}\n"),
    ):
        assert declaration in (api_project / relative_path).read_text(encoding="utf-8"), (
            f"Generated API default port drifted from {API_PORT} in {relative_path}"
        )

    custom_answers = _load_yaml_mapping(custom_api_project / ".copier-answers.yml")
    custom_origins = "http://localhost:5174,https://app.example.com"
    assert custom_answers.get("cors_origins") == custom_origins, (
        f"Custom CORS Copier answer was lost: {custom_answers.get('cors_origins')!r}"
    )
    for path in (custom_api_project / ".env", custom_api_project / "dotenv.example"):
        assert _dotenv_value((path,), "CORS_ALLOWED_ORIGINS") == custom_origins, (
            f"Custom CORS origins were not rendered into {path}"
        )


def _assert_react_project_defaults(react_project: Path) -> None:
    react_answers = _load_yaml_mapping(react_project / ".copier-answers.yml")
    assert react_answers.get("port") == VITE_PORT, f"Unexpected generated React Vite port: {react_answers!r}"
    assert react_answers.get("api_url") == "http://localhost:8000", (
        f"Unexpected generated React API URL: {react_answers!r}"
    )
    # .env.development.local takes precedence over .env.development, so check every copy.
    for name in (".env.development", ".env.example", ".env.development.local"):
        for key in ("VITE_API_URL", "VITE_WS_URL"):
            assert _dotenv_value((react_project / name,), key) == f"http://localhost:{API_PORT}", (
                f"Generated React {key} in {name} does not target the default FastAPI port"
            )


def _assert_vite_runtime_defaults(react_project: Path) -> None:
    """Resolve the Vite config with no VITE_API_URL in the environment or env files."""
    isolated = react_project / "__stack_defaults"
    isolated.mkdir()
    env = {name: value for name, value in _project_env().items() if not name.startswith("VITE_")}
    script = (
        "import { loadConfigFromFile } from 'vite';"
        "const { config } = await loadConfigFromFile("
        "{ command: 'serve', mode: 'development' }, '__stack_defaults/vite.config.ts');"
        "console.log('STACK_VITE_DEFAULTS=' + JSON.stringify("
        "{ port: config.server.port, apiTarget: config.server.proxy['/api'].target }))"
    )
    try:
        shutil.copy2(react_project / "vite.config.ts", isolated / "vite.config.ts")
        shutil.copy2(react_project / "package.json", isolated / "package.json")
        assert {path.name for path in isolated.iterdir()} == {"vite.config.ts", "package.json"}
        result = _run(["node", "--input-type=module", "-e", script], cwd=react_project, env=env)
    finally:
        shutil.rmtree(isolated)
    match = re.search(r"^STACK_VITE_DEFAULTS=(.*)$", result.stdout, re.MULTILINE)
    assert match is not None, f"Could not resolve the React Vite defaults:\n{result.stdout}"
    assert json.loads(match.group(1)) == {"port": VITE_PORT, "apiTarget": f"http://localhost:{API_PORT}"}, (
        f"React runtime defaults drifted from the stack contract: {match.group(1)}"
    )


def _assert_react_socket_provider(react_project: Path) -> None:
    """The browser harness copies the handshake, so pin the shipped provider to it."""
    contents = (react_project / "src" / "realtime" / "SocketContext.tsx").read_text(encoding="utf-8")
    required = (
        "path: '/ws/socket.io/'",
        "auth: { org_id: orgId }",
        "withCredentials: true",
        f"|| 'http://localhost:{API_PORT}'",
    )
    missing = [value for value in required if value not in contents]
    assert not missing, f"React SocketProvider drifted from the stack contract: {missing}"


def _assert_react_api_client(react_project: Path) -> None:
    """Pin the fallback that applies without VITE_API_URL; the browser run always sets it."""
    contents = (react_project / "src" / "api" / "client.ts").read_text(encoding="utf-8")
    required = (
        "? '/api'",
        "import.meta.env.VITE_API_URL || '/api'",
    )
    missing = [value for value in required if value not in contents]
    assert not missing, f"React API client drifted from the stack contract: {missing}"


def _assert_worker_project_defaults(worker_project: Path) -> None:
    worker_answers = _load_yaml_mapping(worker_project / ".copier-answers.yml")
    assert worker_answers.get("port") == WORKER_HEALTH_PORT, (
        f"Generated worker health port changed: {worker_answers.get('port')!r}"
    )
    for path in (worker_project / ".env", worker_project / "dotenv.example"):
        assert _dotenv_value((path,), "HEALTH_SERVER_PORT") == str(WORKER_HEALTH_PORT), (
            f"Generated worker HEALTH_SERVER_PORT changed in {path}"
        )


def _assert_project_contracts(projects: StackProjects, react_source: Path, worker_source: Path) -> None:
    _assert_contract_document(API_ROOT / "ARCHITECTURE.md")
    _assert_contract_document(projects.api / "ARCHITECTURE.md")
    _assert_sibling_architecture(react_source, "react")
    _assert_sibling_architecture(worker_source, "worker")
    _assert_api_project_defaults(projects.api, projects.custom_api)
    _assert_react_project_defaults(projects.react)
    _assert_react_socket_provider(projects.react)
    _assert_react_api_client(projects.react)
    _assert_worker_project_defaults(projects.worker)


def _install_generated_dependencies(projects: StackProjects) -> None:
    _run(["uv", "sync", "--dev"], cwd=projects.api, env=_project_env(), timeout=600)
    _run(["uv", "sync", "--dev"], cwd=projects.worker, env=_project_env(), timeout=600)
    npm_command = ["npm", "ci"] if (projects.react / "package-lock.json").is_file() else ["npm", "install"]
    _run(npm_command, cwd=projects.react, env=_project_env(), timeout=600)
    # --with-deps installs system packages through sudo, which only CI runners allow.
    system_deps = ["--with-deps"] if os.environ.get("CI") else []
    _run(
        ["npm", "exec", "--", "playwright", "install", *system_deps, "chromium"],
        cwd=projects.react,
        env=_project_env(),
        timeout=600,
    )


def _write_browser_harness(react_project: Path) -> tuple[Path, Path]:
    browser_entry = react_project / "src" / "__stack_contract_browser.tsx"
    browser_html = react_project / "stack-contract.html"
    browser_entry.write_text((STACK_ROOT / "browser.tsx").read_text(encoding="utf-8"), encoding="utf-8")
    browser_html.write_text(
        '<!doctype html><html><body><div id="root"></div>'
        '<script type="module" src="/src/__stack_contract_browser.tsx"></script>'
        "</body></html>\n",
        encoding="utf-8",
    )
    return browser_entry, browser_html


def _prepare_openapi_and_types(projects: StackProjects) -> None:
    assert not projects.spec.exists(), f"Shared OpenAPI spec unexpectedly exists before export: {projects.spec}"
    generated_types = projects.react / "src" / "api" / "generated" / "types.ts"
    generated_types.unlink(missing_ok=True)
    react_env = _project_env({"OPENAPI_FILE": "../specs/openapi.json"})
    missing_spec = _run(["npm", "run", "generate:types"], cwd=projects.react, env=react_env, check=False)
    assert missing_spec.returncode != 0, "React type generation succeeded before shared OpenAPI export existed"
    missing_spec_output = f"{missing_spec.stdout}\n{missing_spec.stderr}"
    assert "openapi" in missing_spec_output.lower() or "spec" in missing_spec_output.lower(), (
        f"React type generation failed for a reason other than the absent shared spec:\n{missing_spec_output}"
    )
    assert not generated_types.exists(), "React left generated types behind without the shared spec"

    _run(["bash", "scripts/export-openapi.sh"], cwd=projects.api, env=_project_env(), timeout=300)
    assert projects.spec.is_file(), f"FastAPI did not create the contract spec at {projects.spec}"
    public_spec: object = json.loads(projects.spec.read_text(encoding="utf-8"))
    _assert_public_contract_artifact(public_spec)
    _run(["npm", "run", "generate:types"], cwd=projects.react, env=react_env, timeout=300)
    assert generated_types.is_file(), "React did not generate types from the public contract"
    _assert_public_contract_artifact(generated_types.read_text(encoding="utf-8"))
    _assert_generated_users_get(generated_types.read_text(encoding="utf-8"))
    _run(["npm", "run", "build"], cwd=projects.react, env=_project_env(), timeout=300)
    built_files = [
        path
        for path in (projects.react / "dist").rglob("*")
        if path.is_file() and path.suffix in {".js", ".mjs", ".map"}
    ]
    assert built_files, "React build emitted no inspectable JavaScript assets"
    for path in built_files:
        _assert_public_contract_artifact(path.read_text(encoding="utf-8"))


PRIVATE_CONTRACT_MARKERS = (
    "/_admin/platform/v1/me",
    "/_admin/internal/check-service",
    "/_admin/webhooks/kratos/registration",
    "checkOperatorAccess",
    "KratosRegistrationPayload",
    "KratosIdentity",
    "KratosIdentityTraits",
    "GatewayServiceCheck",
    "admin-webhooks",
    "admin-internal",
    "operator-access",
    "X-Gateway-Policy",
    "X-Kratos-Registration",
    "x-kratos-registration",
    "x-gateway-policy",
    "KRATOS_REGISTRATION_TOKEN",
    "GATEWAY_POLICY_TOKEN",
)


def _assert_public_contract_artifact(artifact: object) -> None:
    encoded = json.dumps(artifact, sort_keys=True) if not isinstance(artifact, str) else artifact
    assert all(marker not in encoded for marker in PRIVATE_CONTRACT_MARKERS)
    if isinstance(artifact, dict):
        paths = artifact.get("paths")
        assert isinstance(paths, dict)
        assert all(not str(path).startswith("/_admin") for path in paths)
        assert "/users" in paths


def _assert_generated_users_get(content: str) -> None:
    """Require a real GET entry for the known customer operation in generated types."""
    users_path = re.search(r'(?m)^\s*["\']/users["\']\s*:\s*\{', content)
    assert users_path is not None, "Generated client types omitted the public /users path"
    following_paths = re.search(r'(?m)^\s*["\']/[^"\']+["\']\s*:\s*\{', content[users_path.end() :])
    users_block = (
        content[users_path.end() : users_path.end() + following_paths.start()]
        if following_paths
        else content[users_path.end() :]
    )
    assert re.search(r"(?m)^\s*get\s*:", users_block), "Generated client types omitted GET /users"


def test_public_contract_guard_rejects_private_operations_and_orphan_components() -> None:
    public: dict[str, object] = {
        "paths": {"/users": {"get": {"operationId": "listUsers"}}},
        "components": {"schemas": {"UserRead": {"type": "object"}}},
    }
    _assert_public_contract_artifact(public)

    private_operation = json.loads(json.dumps(public))
    private_operation["paths"]["/_admin/platform/v1/me"] = {"get": {"operationId": "checkOperatorAccess"}}
    with pytest.raises(AssertionError):
        _assert_public_contract_artifact(private_operation)

    orphan_component = json.loads(json.dumps(public))
    orphan_component["components"]["schemas"]["KratosIdentity"] = {"type": "object"}
    with pytest.raises(AssertionError):
        _assert_public_contract_artifact(orphan_component)

    for callback_path in (
        "/_admin/internal/check-service",
        "/_admin/webhooks/kratos/registration",
    ):
        with pytest.raises(AssertionError):
            _assert_public_contract_artifact(f"callback destination: {callback_path}")


def test_generated_public_contract_guard_requires_a_surviving_get_operation() -> None:
    _assert_generated_users_get('export interface paths {\n  "/users": {\n    get: operations["listUsers"]\n  }\n}')
    with pytest.raises(AssertionError):
        _assert_generated_users_get(
            'export interface paths {\n  "/users": {\n    post: operations["createUser"]\n  }\n}'
        )


def _service_environment(docker_ip: str, postgres_port: int, redis_url: str) -> dict[str, str]:
    database_url = f"postgresql+psycopg://app:{POSTGRES_CREDENTIAL}@{docker_ip}:{postgres_port}/app_test"
    return _project_env(
        {
            "DATABASE_URL": database_url,
            "REDIS_URL": redis_url,
            "PUBLIC_SINGLE_TENANT": "false",
            "ENFORCE_TENANT_ISOLATION": "true",
            "AUTH_PROVIDER_TYPE": "none",
            "CORS_ALLOWED_ORIGINS": API_ORIGIN,
            "TRUST_GATEWAY_IDENTITY_HEADERS": "true",
            "OATHKEEPER_JWKS_URL": f"http://127.0.0.1:{GATEWAY_PORT}/.well-known/jwks.json",
            "OATHKEEPER_ISSUER": GATEWAY_ISSUER,
            "OATHKEEPER_AUDIENCE": GATEWAY_AUDIENCE,
        }
    )


def _assert_live_openapi(spec_path: Path) -> None:
    exported_spec: object = json.loads(spec_path.read_text(encoding="utf-8"))
    response = httpx.get(f"http://127.0.0.1:{API_PORT}/openapi.json", timeout=20)
    assert response.status_code == HTTP_OK
    assert exported_spec == response.json(), "Exported OpenAPI differs from the generated API's live schema"


def _assert_gateway_discards_caller_identity_headers() -> None:
    response = httpx.get(
        f"http://127.0.0.1:{GATEWAY_PORT}/users/debug/headers",
        headers=[
            ("Cookie", "stack_session=session-a"),
            ("X-User-ID", "caller-forged"),
            ("x-user-id", "caller-forged-again"),
            ("X-Email", "forged@example.net"),
            ("x-email", "forged-again@example.net"),
        ],
        timeout=20,
        follow_redirects=False,
    )
    assert response.status_code == HTTP_OK, "Gateway forwarded forged duplicate identity headers"
    assert response.json() == {"x_user_id": GATEWAY_SUBJECT_A, "x_email": "stack-user-a@example.com"}


def _assert_gateway_rejects_unauthenticated_identity_headers() -> None:
    headers = [
        ("x-uSeR-iD", GATEWAY_SUBJECT_A),
        ("x-eMaIl", "stack-user-a@example.com"),
    ]
    forwarded = httpx.get(
        f"http://127.0.0.1:{GATEWAY_PORT}/__stack/identity-headers",
        headers=headers,
        timeout=20,
        follow_redirects=False,
    )
    assert forwarded.status_code == HTTP_OK
    assert forwarded.json() == {"x_user_id": None, "x_email": None}

    response = httpx.get(
        f"http://127.0.0.1:{GATEWAY_PORT}/users",
        headers=headers,
        timeout=20,
        follow_redirects=False,
    )
    assert response.status_code == HTTP_UNAUTHORIZED, "Gateway trusted identity headers without a session"


def _run_browser_contract(projects: StackProjects, vite_process: subprocess.Popen[bytes], redis_url: str) -> None:
    _wait_for_url(f"http://127.0.0.1:{VITE_PORT}/stack-contract.html", vite_process)
    browser_env = _project_env(
        {
            "STACK_GATEWAY_URL": f"http://localhost:{GATEWAY_PORT}",
            "STACK_VITE_URL": f"http://localhost:{VITE_PORT}",
            "STACK_API_ROOT": str(projects.api),
            "STACK_API_PACKAGE": "fastapi_template",
            "STACK_WORKER_ROOT": str(projects.worker),
            "STACK_WORKER_PACKAGE": "worker_template",
            "STACK_OPENAPI_PATH": str(projects.spec),
            "STACK_REDIS_URL": redis_url,
            "STACK_EVENT_DRIVER": str(STACK_ROOT / "worker_events.py"),
        }
    )
    browser_env["PYTHONPATH"] = str(projects.api)
    _run([_executable("node"), str(STACK_ROOT / "browser.mjs")], cwd=projects.react, env=browser_env, timeout=600)


def _server_log_tail(path: Path, lines: int = 60) -> str:
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


def _run_live_stack(projects: StackProjects, service_env: dict[str, str], redis_url: str) -> None:
    _run(["uv", "run", "alembic", "upgrade", "head"], cwd=projects.api, env=service_env, timeout=300)
    for port in (API_PORT, GATEWAY_PORT, VITE_PORT):
        _assert_port_available(port)

    gateway_log = projects.api.parent / "gateway.log"
    vite_log = projects.api.parent / "vite.log"
    gateway_output = gateway_log.open("wb")
    vite_output = vite_log.open("wb")
    gateway_process = subprocess.Popen(
        [
            _executable("uv"),
            "run",
            "python",
            str(STACK_ROOT / "gateway.py"),
            "--api-port",
            str(API_PORT),
            "--gateway-port",
            str(GATEWAY_PORT),
        ],
        cwd=projects.api,
        env=service_env,
        stdout=gateway_output,
        stderr=subprocess.STDOUT,
    )
    vite_env = _project_env(
        {
            "VITE_API_URL": f"http://127.0.0.1:{GATEWAY_PORT}",
            "VITE_WS_URL": f"http://localhost:{GATEWAY_PORT}",
            "VITE_USE_MOCKS": "false",
        }
    )
    vite_process: subprocess.Popen[bytes] | None = None
    try:
        _wait_for_url(f"http://127.0.0.1:{API_PORT}/healthz", gateway_process)
        _wait_for_url(f"http://127.0.0.1:{GATEWAY_PORT}/.well-known/jwks.json", gateway_process)
        _assert_live_openapi(projects.spec)
        _assert_gateway_rejects_unauthenticated_identity_headers()
        _assert_gateway_discards_caller_identity_headers()
        _assert_cors_and_socket_origins(projects.api)
        vite_process = subprocess.Popen(
            [
                _executable("npm"),
                "run",
                "dev",
                "--",
                "--host",
                "127.0.0.1",
                # No --port: the generated config's own default must be the contract port.
                "--strictPort",
            ],
            cwd=projects.react,
            env=vite_env,
            stdout=vite_output,
            stderr=subprocess.STDOUT,
        )
        _run_browser_contract(projects, vite_process, redis_url)
    except Exception as error:
        error.add_note(f"gateway log:\n{_server_log_tail(gateway_log)}\nvite log:\n{_server_log_tail(vite_log)}")
        raise
    finally:
        _stop_process(vite_process)
        _stop_process(gateway_process)
        gateway_output.close()
        vite_output.close()


def test_generated_stack_contract(
    docker_ip: str,
    docker_services: Services,
    tmp_path: Path,
) -> None:
    """Fail when generated defaults, auth, OpenAPI or event delivery drift."""
    react_source = _source_path("REACT_TEMPLATE_PATH")
    worker_source = _source_path("WORKER_TEMPLATE_PATH")
    output_root = tmp_path.resolve()
    input_roots = (API_ROOT.resolve(), react_source.resolve(), worker_source.resolve())
    assert all(not output_root.is_relative_to(source) for source in input_roots), (
        "pytest temporary output must stay outside all template source trees"
    )
    postgres_port, redis_url = _wait_for_test_services(docker_ip, docker_services)
    projects = _generate_stack_projects(output_root, react_source, worker_source)
    _assert_project_contracts(projects, react_source, worker_source)
    _install_generated_dependencies(projects)
    _assert_vite_runtime_defaults(projects.react)
    browser_files = _write_browser_harness(projects.react)
    try:
        _prepare_openapi_and_types(projects)
        _run_live_stack(projects, _service_environment(docker_ip, postgres_port, redis_url), redis_url)
    finally:
        for path in browser_files:
            path.unlink(missing_ok=True)
