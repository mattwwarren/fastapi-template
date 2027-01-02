"""Disposable generated Ory stack shared by the live gateway, browser and device gates.

A run generates the ``ory`` profile from this template, starts its reference
Compose project with a second application replica, a second protected service
and the observer mounted, and drives operator actions inside the application
container. Secrets live only in the run directory's 0600 state file and travel
to containers through the environment or standard input, never as arguments.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import yaml

TEMPLATE_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "ory_gate"
EDGE_HOST = "ory-gateway.test"
STATE_FILE = "stack.json"
OBSERVER_MOUNT = "/gate/ory_observer.py"
OBSERVATION_DIRECTORY = "/gate-state"
OBSERVATION_FILE = f"{OBSERVATION_DIRECTORY}/observations.jsonl"
APP_SERVICE = "fastapi-template"
REPLICA_SERVICE = "fastapi-template-b"
MACHINE_SERVICE = "machine-api"
OPERATOR_SERVICE = "operator-api"
COMMAND_TIMEOUT = 900
READY_ATTEMPTS = 120
KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER = "__KRATOS_REGISTRATION_TOKEN__"
KRATOS_REGISTRATION_CALLBACK = "http://machine-api:8000/_admin/webhooks/kratos/registration"
MIN_REGISTRATION_CREDENTIAL_LENGTH = 32
MIN_REGISTRATION_CREDENTIAL_DISTINCT_CHARACTERS = 8


class StackError(RuntimeError):
    """A stack step failed; the message carries no runtime values."""


def render_kratos_runtime_config(source: str, registration_token: str, policy_token: str) -> str:
    """Validate and render one prepared Kratos snapshot without persisting its secret."""
    if source.count(KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER) != 1 or registration_token in source:
        msg = "Prepared Kratos config must contain one registration token placeholder"
        raise StackError(msg)
    try:
        loaded = yaml.safe_load(source)
    except yaml.YAMLError:
        msg = "Prepared Kratos config is invalid"
        raise StackError(msg) from None
    if not isinstance(loaded, dict):
        msg = "Prepared Kratos config is invalid"
        raise StackError(msg)

    auth_config = _validated_prepared_kratos_auth_config(loaded)
    if not _is_valid_registration_credential(registration_token, policy_token):
        msg = "KRATOS_REGISTRATION_TOKEN is invalid"
        raise StackError(msg)

    auth_config["value"] = registration_token
    rendered = yaml.safe_dump(loaded, sort_keys=False)
    if KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER in rendered or rendered.count(registration_token) != 1:
        msg = "Kratos runtime config did not render one registration credential"
        raise StackError(msg)
    _validate_rendered_kratos_runtime_config(rendered, registration_token)
    return rendered


def _registration_hooks(document: object, error_message: str) -> list[object]:
    value = document
    for key in ("selfservice", "flows", "registration", "after", "password", "hooks"):
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, list):
        raise StackError(error_message)
    return value


def _validated_prepared_kratos_auth_config(loaded: dict[str, object]) -> dict[str, object]:
    hooks = _registration_hooks(loaded, "Prepared Kratos password registration hooks are invalid")
    webhooks = [hook for hook in hooks if isinstance(hook, dict) and hook.get("hook") == "web_hook"]
    session_hooks = [hook for hook in hooks if isinstance(hook, dict) and hook.get("hook") == "session"]
    if len(webhooks) != 1 or len(session_hooks) != 1 or hooks.index(webhooks[0]) >= hooks.index(session_hooks[0]):
        msg = "Prepared Kratos registration hook order is invalid"
        raise StackError(msg)

    webhook = webhooks[0].get("config")
    if not isinstance(webhook, dict) or set(webhook) != {"url", "method", "body", "response", "auth"}:
        msg = "Prepared Kratos callback defines a competing header source"
        raise StackError(msg)
    response = webhook.get("response")
    auth = webhook.get("auth")
    if webhook.get("url") != KRATOS_REGISTRATION_CALLBACK or webhook.get("method") != "POST":
        msg = "Prepared Kratos callback destination or method is invalid"
        raise StackError(msg)
    if not isinstance(response, dict) or response.get("ignore") is not False:
        msg = "Prepared Kratos callback must fail on an unsuccessful response"
        raise StackError(msg)
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        msg = "Prepared Kratos callback authentication is invalid"
        raise StackError(msg)

    auth_config = auth.get("config")
    if (
        not isinstance(auth_config, dict)
        or set(auth_config) != {"in", "name", "value"}
        or auth_config.get("in") != "header"
        or auth_config.get("name") != "X-Kratos-Registration"
        or auth_config.get("value") != KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER
    ):
        msg = "Prepared Kratos callback authentication is invalid"
        raise StackError(msg)
    return auth_config


def _is_valid_registration_credential(registration_token: str, policy_token: str) -> bool:
    return (
        len(registration_token) >= MIN_REGISTRATION_CREDENTIAL_LENGTH
        and len(set(registration_token)) >= MIN_REGISTRATION_CREDENTIAL_DISTINCT_CHARACTERS
        and registration_token not in (KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER, policy_token)
        and re.fullmatch(r"[A-Za-z0-9._~-]+", registration_token) is not None
    )


def _validate_rendered_kratos_runtime_config(rendered: str, registration_token: str) -> None:
    try:
        runtime_document = yaml.safe_load(rendered)
    except yaml.YAMLError:
        msg = "Kratos runtime config is invalid"
        raise StackError(msg) from None
    runtime_hooks = _registration_hooks(
        runtime_document,
        "Kratos runtime config did not preserve its registration hook",
    )
    runtime_webhooks = [hook for hook in runtime_hooks if isinstance(hook, dict) and hook.get("hook") == "web_hook"]
    if len(runtime_webhooks) != 1:
        msg = "Kratos runtime config did not preserve its registration hook"
        raise StackError(msg)
    runtime_config = runtime_webhooks[0].get("config")
    if not isinstance(runtime_config, dict):
        msg = "Kratos runtime config did not preserve its registration callback"
        raise StackError(msg)
    runtime_auth = runtime_config.get("auth")
    runtime_auth_config = runtime_auth.get("config") if isinstance(runtime_auth, dict) else None
    runtime_auth_value = runtime_auth_config.get("value") if isinstance(runtime_auth_config, dict) else None
    if runtime_config.get("url") != KRATOS_REGISTRATION_CALLBACK:
        msg = "Kratos runtime config changed the validated callback destination"
        raise StackError(msg)
    if not isinstance(runtime_auth_value, str) or runtime_auth_value != registration_token:
        msg = "Kratos runtime config did not preserve the registration credential as a string"
        raise StackError(msg)


def run(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
    label: str,
) -> str:
    """Run a command, keeping its output private unless it fails."""
    completed = subprocess.run(
        list(command),
        cwd=cwd,
        env=dict(env) if env is not None else None,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    if completed.returncode != 0:
        msg = f"{label} failed with exit code {completed.returncode}"
        raise StackError(msg)
    return completed.stdout


def executable(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        msg = f"{name} is required for the live Ory gates"
        raise StackError(msg)
    return found


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def clean_environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Host environment without the outer project's virtualenv or settings."""
    keep = ("PATH", "HOME", "LANG", "TMPDIR", "XDG_RUNTIME_DIR", "DOCKER_HOST", "ANDROID_HOME", "JAVA_HOME")
    environment = {key: os.environ[key] for key in keep if key in os.environ}
    environment.update(extra or {})
    return environment


def generate_api(workdir: Path) -> Path:
    """Templatize this checkout and generate its ``ory`` profile."""
    template = workdir / "api-template"
    project = workdir / "api"
    environment = clean_environment()
    run(
        ["bash", str(TEMPLATE_ROOT / "scripts/templatize.sh"), str(template)],
        cwd=TEMPLATE_ROOT,
        env=environment,
        label="templatize",
    )
    command = ["copier", "copy", str(template), str(project), "--defaults", "--trust"]
    for answer in ("project_name=Ory Gate", f"project_slug={PACKAGE}", "profile=ory"):
        command.extend(("--data", answer))
    run(command, cwd=workdir, env=environment, label="generate-api")
    return project


class Stack:
    """One running generated project, reconstructible from its state file."""

    def __init__(self, workdir: Path, state: dict[str, object]) -> None:
        self.workdir = workdir
        self.state = state
        self.api = workdir / "api"
        self.env = cast(dict[str, str], state["env"])
        self.project = str(state["project"])
        self.edge_port = int(self.env["ORY_EDGE_PORT"])
        self.kratos_port = int(self.env["KRATOS_PORT"])

    @property
    def origin(self) -> str:
        return f"https://{EDGE_HOST}:{self.edge_port}"

    @property
    def sdk_url(self) -> str:
        return f"https://{EDGE_HOST}:{self.kratos_port}"

    @property
    def ca_file(self) -> Path:
        return Path(self.env["KRATOS_CONFIG_DIR"]) / "ory-edge-ca.pem"

    @classmethod
    def load(cls, workdir: Path) -> Stack:
        return cls(workdir, json.loads((workdir / STATE_FILE).read_text(encoding="utf-8")))

    def save(self) -> None:
        path = self.workdir / STATE_FILE
        path.touch(mode=0o600)
        path.write_text(json.dumps(self.state), encoding="utf-8")

    @classmethod
    def create(cls, workdir: Path) -> Stack:
        """Generate, configure and start a new disposable project."""
        workdir.mkdir(mode=0o700, parents=True, exist_ok=False)
        api = generate_api(workdir)
        project = f"ory-gate-{uuid.uuid4().hex[:10]}"
        config = workdir / "ory-config"
        config.mkdir(mode=0o700)
        ui = workdir / "ui"
        ui.mkdir(mode=0o755)
        (ui / "index.html").write_text("<!doctype html><title>gate</title>", encoding="utf-8")
        jwks = run(
            ["uv", "run", "--project", str(TEMPLATE_ROOT), "python", "scripts/ory_flows.py", "jwks"],
            cwd=api,
            env=clean_environment(),
            label="jwks",
        )
        edge_port = str(free_port())
        env = {
            "KRATOS_CONFIG_DIR": str(config),
            "ORY_UI_ROOT": str(ui),
            "ORY_SESSION_LIFESPAN": "24h",
            "FASTAPI_IMAGE": f"{project}:local",
            "KRATOS_PORT": str(free_port()),
            "ORY_EDGE_PORT": edge_port,
            # The generated .env names the default edge port; socket origins must match this one.
            "CORS_ALLOWED_ORIGINS": f"https://{EDGE_HOST}:{edge_port}",
            "POSTGRES_USER": "ory_reference",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "SECRETS_COOKIE": secrets.token_urlsafe(32),
            "SECRETS_CIPHER": secrets.token_hex(16),
            "GATEWAY_POLICY_TOKEN": secrets.token_urlsafe(36),
            "KRATOS_REGISTRATION_TOKEN": secrets.token_urlsafe(36),
            "GATEWAY_AUDIT_REFERENCE_KEY": secrets.token_urlsafe(36),
            "OATHKEEPER_JWKS": jwks,
        }
        stack = cls(workdir, {"project": project, "env": env})
        stack.save()
        stack.start()
        return stack

    def _environment(self) -> dict[str, str]:
        return clean_environment(self.env)

    def compose(
        self, *arguments: str, stdin: str | None = None, label: str, extra: Mapping[str, str] | None = None
    ) -> str:
        environment = self._environment() | dict(extra or {})
        runtime = Path(self.env["KRATOS_CONFIG_DIR"]) / "oathkeeper.yaml"
        environment["OATHKEEPER_RUNTIME_CONFIG"] = runtime.read_text(encoding="utf-8").replace(
            "__GATEWAY_POLICY_TOKEN__", self.env["GATEWAY_POLICY_TOKEN"]
        )
        kratos_runtime = Path(self.env["KRATOS_CONFIG_DIR"]) / "kratos.yaml"
        kratos_source = kratos_runtime.read_text(encoding="utf-8")
        environment["KRATOS_RUNTIME_CONFIG"] = render_kratos_runtime_config(
            kratos_source,
            environment["KRATOS_REGISTRATION_TOKEN"],
            environment["GATEWAY_POLICY_TOKEN"],
        )
        command = ["docker", "compose", "-f", "compose.kratos.yaml", "-f", "compose.gate.yaml", "-p", self.project]
        return run([*command, *arguments], cwd=self.api, env=environment, stdin=stdin, label=f"compose-{label}")

    def _write_override(self) -> None:
        # The production entry point of scripts/start.sh, serving the observed factory instead.
        start = (
            "PYTHONPATH=/app:/gate exec /app/.venv/bin/uvicorn ory_observer:observed_app --factory "
            '--host "$${HOST:-0.0.0.0}" --port "$${PORT:-8000}" --proxy-headers '
            '--forwarded-allow-ips "$${FORWARDED_ALLOW_IPS-10.42.0.0/16}" '
            '--log-config "$${PROJECT_SLUG}/core/logging.yaml"'
        )
        observed = ["sh", "-c", start]
        mount = f"{Path(__file__).with_name('ory_observer.py')}:{OBSERVER_MOUNT}:ro"
        config_dir = Path(self.env["KRATOS_CONFIG_DIR"])
        inspection_mounts = [
            f"{config_dir / 'ory-edge-ca.pem'}:/etc/ory-config/ory-edge-ca.pem:ro",
            f"{config_dir / 'kratos.json'}:/etc/ory-config/kratos.json:ro",
            f"{config_dir / 'identity.schema.json'}:/etc/ory-config/identity.schema.json:ro",
            f"{config_dir / 'access-rules.json'}:/etc/ory-config/access-rules.json:ro",
        ]
        application: dict[str, object] = {
            "command": observed,
            "volumes": [mount, *inspection_mounts],
            "tmpfs": [f"{OBSERVATION_DIRECTORY}:mode=1777"],
            "environment": {
                "REDIS_URL": "redis://gate-redis:6379/0",
                "GATE_REPLICA": "replica-a",
                # A gate replaces it to run the application with a verifier that must refuse the gateway.
                "OATHKEEPER_AUDIENCE": "${ORY_GATE_AUDIENCE:-api}",
            },
        }
        revision = run(["git", "rev-parse", "HEAD"], cwd=TEMPLATE_ROOT, label="revision").strip()
        application["build"] = {"labels": {"gate.revision": revision}}
        machine_start = (
            "PYTHONPATH=/app:/gate exec /app/.venv/bin/uvicorn ory_observer:observed_machine_app --factory "
            '--host "$${HOST:-0.0.0.0}" --port "$${PORT:-8000}" --proxy-headers '
            '--forwarded-allow-ips "$${FORWARDED_ALLOW_IPS-10.42.0.0/16}" '
            '--log-config "$${PROJECT_SLUG}/core/logging.yaml"'
        )
        machine = {
            "command": ["sh", "-c", machine_start],
            "volumes": [mount],
            "tmpfs": [f"{OBSERVATION_DIRECTORY}:mode=1777"],
            "environment": {"GATE_REPLICA": "machine"},
            "build": {"labels": {"gate.revision": revision}},
        }
        base = yaml.safe_load((self.api / "compose.kratos.yaml").read_text(encoding="utf-8"))
        replica = dict(base["services"][APP_SERVICE])
        replica.pop("build", None)
        replica["image"] = self.env["FASTAPI_IMAGE"]
        replica["command"] = observed
        replica["tmpfs"] = [f"{OBSERVATION_DIRECTORY}:mode=1777"]
        replica["volumes"] = [*replica.get("volumes", []), mount]
        replica["environment"] = {
            **replica["environment"],
            "REDIS_URL": "redis://gate-redis:6379/0",
            "GATE_REPLICA": "replica-b",
        }
        replica["networks"] = {"default": {"aliases": [APP_SERVICE]}}
        override = {
            "services": {
                APP_SERVICE: application,
                REPLICA_SERVICE: replica,
                MACHINE_SERVICE: machine,
                "gate-redis": {"image": "redis:8-alpine"},
                "reports": {
                    "image": self.env["FASTAPI_IMAGE"],
                    "command": ["/app/.venv/bin/python", "/app/scripts/ory_policy_flows.py", "responder"],
                },
                "kratos": {"environment": {"SESSION_LIFESPAN": "${ORY_SESSION_LIFESPAN:-24h}"}},
            }
        }
        (self.api / "compose.gate.yaml").write_text(yaml.safe_dump(override, sort_keys=False), encoding="utf-8")

    def _add_reports_rule(self) -> None:
        """Add the second protected service, as docs/DEPLOYMENT.md describes."""
        path = Path(self.env["KRATOS_CONFIG_DIR"]) / "access-rules.yaml"
        rules = yaml.safe_load(path.read_text(encoding="utf-8"))
        api_rule = next(rule for rule in rules if rule["id"] == "authenticated:api")
        reports = json.loads(json.dumps(api_rule))
        reports["id"] = "authenticated:reports"
        reports["upstream"] = {"url": "http://reports:9000"}
        reports["match"]["url"] = "http://<[^/]+>/reports<(/.*)?>"
        payload = reports["authorizer"]["config"]["payload"]
        reports["authorizer"]["config"]["payload"] = payload.replace('"service_id": "api"', '"service_id": "reports"')
        header = next(item for item in reports["mutators"] if item["handler"] == "header")
        header["config"]["headers"] |= {"Authorization": "", "Cookie": ""}
        reports["mutators"] = [header]
        rules.append(reports)
        path.write_text(yaml.safe_dump(rules, sort_keys=False), encoding="utf-8")
        # The readiness check compares Oathkeeper's loaded rules with this copy.
        path.with_suffix(".json").write_text(json.dumps(rules), encoding="utf-8")

    def _enable_recovery_links(self) -> None:
        """The companion's link handoff needs Kratos's link method in this disposable project only."""
        path = Path(self.env["KRATOS_CONFIG_DIR"]) / "kratos.yaml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        config["selfservice"]["methods"]["link"] = {"enabled": True}
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    def start(self) -> None:
        run(
            ["./scripts/prepare-kratos.sh", "--reference"],
            cwd=self.api,
            env=self._environment(),
            label="prepare",
        )
        self._add_reports_rule()
        self._enable_recovery_links()
        self._write_override()
        self.compose("up", "--build", "--detach", label="up")
        self.wait_ready()
        self._provision_operator()
        self.control("enroll", {})

    def smoke_operator_listener(self) -> None:
        """Start the opt-in operator listener and verify its image and deny-only route."""
        self.compose(
            "--profile",
            "console",
            "up",
            "--detach",
            "--wait",
            "--wait-timeout",
            "90",
            "--no-deps",
            OPERATOR_SERVICE,
            label="operator-listener-up",
        )
        images: list[str] = []
        for service in (APP_SERVICE, REPLICA_SERVICE, MACHINE_SERVICE, OPERATOR_SERVICE):
            profile = ("--profile", "console") if service == OPERATOR_SERVICE else ()
            container_id = self.compose(*profile, "ps", "-q", service, label=f"{service}-container").strip()
            if not container_id:
                msg = "A private listener container is missing"
                raise StackError(msg)
            images.append(
                run(
                    [executable("docker"), "inspect", "--format", "{{.Image}}", container_id],
                    cwd=self.api,
                    env=self._environment(),
                    label="listener-image",
                ).strip()
            )
        if len(set(images)) != 1:
            msg = "Public replicas and private listeners do not use one image"
            raise StackError(msg)
        self.compose(
            "--profile",
            "console",
            "exec",
            "-T",
            OPERATOR_SERVICE,
            "/app/.venv/bin/python",
            "-c",
            (
                "import json\n"
                "import urllib.error\n"
                "import urllib.request\n"
                "request = urllib.request.Request('http://127.0.0.1:8000/_admin/platform/v1/me')\n"
                "try:\n"
                "    response = urllib.request.urlopen(request, timeout=5)\n"
                "except urllib.error.HTTPError as error:\n"
                "    response = error\n"
                "body = response.read()\n"
                "assert response.status == 403 and json.loads(body) == "
                "{'detail': 'Operator access denied'}\n"
            ),
            label="operator-listener-contract",
        )

    def wait_ready(self) -> None:
        for _attempt in range(READY_ATTEMPTS):
            try:
                self.compose(
                    "exec",
                    "-T",
                    MACHINE_SERVICE,
                    "/app/.venv/bin/python",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)",
                    label="machine-ready",
                )
                self.compose(
                    "exec",
                    "-T",
                    APP_SERVICE,
                    "/app/.venv/bin/python",
                    "/app/scripts/ory_flows.py",
                    "ready",
                    label="ready",
                )
            except StackError:
                time.sleep(1)
            else:
                return
        msg = "Generated Ory services did not become ready"
        raise StackError(msg)

    def _provision_operator(self) -> None:
        """One disposable personal operator login, as docs/DEPLOYMENT.md grants it."""
        login = f"gateway_op_{uuid.uuid4().hex}"
        password = secrets.token_urlsafe(32)
        statements = f"""
CREATE ROLE gateway_policy_operators NOLOGIN;
CREATE ROLE {login} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE app TO {login};
GRANT USAGE ON SCHEMA public TO {login};
GRANT SELECT, INSERT, UPDATE ON TABLE
  app_user, gateway_subject, gateway_service, gateway_deny, gateway_remote_intent TO {login};
GRANT SELECT, INSERT ON TABLE activity_log TO {login};
GRANT DELETE ON TABLE gateway_subject TO {login};
GRANT gateway_policy_operators TO {login};
"""
        self.compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            self.env["POSTGRES_USER"],
            "-d",
            "app",
            stdin=statements,
            label="operator-role",
        )
        self.state["operator_url"] = f"postgresql+psycopg://{login}:{password}@postgres:5432/app"
        self.save()

    def control(self, command: str, payload: Mapping[str, object], *, service: str = APP_SERVICE) -> dict[str, object]:
        """Run one private fixture command inside the application container."""
        request = {"command": command, "operator_url": self.state["operator_url"], **payload}
        output = self.compose(
            "exec",
            "-T",
            service,
            "/app/.venv/bin/python",
            OBSERVER_MOUNT,
            stdin=json.dumps(request),
            label=f"control-{command}",
        )
        lines = [line for line in output.splitlines() if line.startswith("GATE_RESULT ")]
        if len(lines) != 1:
            msg = f"Control command {command} returned no single result"
            raise StackError(msg)
        return cast(dict[str, object], json.loads(lines[0].removeprefix("GATE_RESULT ")))

    def recreate_kratos(self, *, session_lifespan: str) -> None:
        self.env["ORY_SESSION_LIFESPAN"] = session_lifespan
        self.save()
        self.compose("up", "--detach", "--no-deps", "--force-recreate", "kratos", label="kratos-recreate")
        self.wait_ready()

    def recreate_application(self, *, audience: str) -> None:
        self.env["ORY_GATE_AUDIENCE"] = audience
        self.save()
        self.compose("up", "--detach", "--no-deps", "--force-recreate", APP_SERVICE, label="app-recreate")
        self.wait_ready()

    def stop_kratos(self) -> None:
        self.compose("stop", "kratos", label="kratos-stop")

    def start_kratos(self) -> None:
        self.compose("start", "kratos", label="kratos-start")
        self.wait_ready()

    def down(self) -> None:
        """Remove only this run's containers, volumes, image and private files."""
        config = Path(self.env["KRATOS_CONFIG_DIR"])
        try:
            # A startup that failed before preparation finished has no Compose project to take down.
            if (self.api / "compose.gate.yaml").is_file() and (config / "oathkeeper.yaml").is_file():
                self.compose("--profile", "console", "down", "--volumes", "--remove-orphans", label="down")
                subprocess.run(
                    [executable("docker"), "image", "rm", self.env["FASTAPI_IMAGE"]],
                    capture_output=True,
                    check=False,
                    timeout=COMMAND_TIMEOUT,
                )
        finally:
            if config.exists():
                shutil.rmtree(config)
            (self.workdir / STATE_FILE).unlink(missing_ok=True)
