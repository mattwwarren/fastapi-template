"""The disposable stack leaves no secrets behind. Needs no Docker."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from http.cookiejar import CookieJar
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import httpx
import ory_evidence
import pytest
import yaml
from ory_stack import (
    APP_SERVICE,
    KRATOS_REGISTRATION_CALLBACK,
    MACHINE_SERVICE,
    STATE_FILE,
    TEMPLATE_ROOT,
    Stack,
    StackError,
    run,
)
from test_ory_collector import CAPTURED, StubStack
from test_ory_collector import _record as _observation_record
from test_ory_collector import _scenario as _evidence_scenario
from test_ory_collector import _stack as _collector_stack

REGISTRATION_CREDENTIAL = "registration-test-token-0123456789.ABC"
REGISTRATION_CREDENTIAL_PLACEHOLDER = "__KRATOS_REGISTRATION_TOKEN__"
REGISTRATION_CALLBACK = KRATOS_REGISTRATION_CALLBACK


def _prepared_kratos_source() -> str:
    manifest = yaml.safe_load((TEMPLATE_ROOT / "k8s/kratos-config.yaml").read_text(encoding="utf-8"))
    data = manifest["data"]
    return str(data["kratos.yaml"])


def test_a_failed_command_writes_none_of_its_output_to_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The removed branch logged only under the user's cache directory.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    workdir = tmp_path / ".cache" / "run"
    workdir.mkdir(parents=True)

    with pytest.raises(StackError) as failure:
        run(["sh", "-c", "echo secret-password >&2; exit 3"], cwd=workdir, label="operator-role")

    assert "secret-password" not in str(failure.value)
    assert list(workdir.iterdir()) == []


def _stack(workdir: Path) -> Stack:
    config = workdir / "ory-config"
    config.mkdir()
    (config / "secret").write_text("key", encoding="utf-8")
    (config / "kratos.yaml").write_text(_prepared_kratos_source(), encoding="utf-8")
    (workdir / "api").mkdir()
    env = {
        "KRATOS_CONFIG_DIR": str(config),
        "ORY_EDGE_PORT": "1",
        "KRATOS_PORT": "2",
        "FASTAPI_IMAGE": "none",
        "GATEWAY_POLICY_TOKEN": "",
        "KRATOS_REGISTRATION_TOKEN": REGISTRATION_CREDENTIAL,
    }
    stack = Stack(workdir, {"project": "gate", "env": env})
    stack.save()
    return stack


def test_teardown_after_a_partial_startup_removes_the_private_files(tmp_path: Path) -> None:
    _stack(tmp_path).down()

    assert not (tmp_path / "ory-config").exists()
    assert not (tmp_path / STATE_FILE).exists()


def test_teardown_includes_the_opt_in_operator_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stack = _stack(tmp_path)
    (tmp_path / "api" / "compose.gate.yaml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "ory-config" / "oathkeeper.yaml").write_text("runtime: true\n", encoding="utf-8")
    compose_args: list[object] = []

    def capture_compose(*args: str, **_kwargs: object) -> str:
        compose_args.extend(args)
        return "compose called"

    def capture_image_rm(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(stack, "compose", capture_compose)
    monkeypatch.setattr(subprocess, "run", capture_image_rm)
    stack.down()

    assert compose_args[:4] == ["--profile", "console", "down", "--volumes"]


def test_a_failing_compose_down_still_removes_the_private_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stack = _stack(tmp_path)
    (tmp_path / "api" / "compose.gate.yaml").write_text("", encoding="utf-8")
    (tmp_path / "ory-config" / "oathkeeper.yaml").write_text("", encoding="utf-8")

    called = False

    def refuse(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess([], 1, "", "")

    monkeypatch.setattr(subprocess, "run", refuse)

    with pytest.raises(StackError):
        stack.down()

    assert called
    assert not (tmp_path / "ory-config").exists()
    assert not (tmp_path / STATE_FILE).exists()


def test_compose_renders_the_current_kratos_snapshot_without_persisting_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stack = _stack(tmp_path)
    (tmp_path / "ory-config" / "oathkeeper.yaml").write_text("", encoding="utf-8")
    stack._enable_recovery_links()
    captured_environment: dict[str, str] = {}

    def capture(*_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        captured_environment.update(environment)
        return subprocess.CompletedProcess([], 0, "compose called", "")

    monkeypatch.setattr(subprocess, "run", capture)
    assert stack.compose("config", "--quiet", label="runtime-config") == "compose called"

    runtime = yaml.safe_load(captured_environment["KRATOS_RUNTIME_CONFIG"])
    hooks = runtime["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
    webhook = next(hook["config"] for hook in hooks if hook["hook"] == "web_hook")
    assert webhook["url"] == REGISTRATION_CALLBACK
    assert webhook["auth"]["config"]["value"] == REGISTRATION_CREDENTIAL
    assert isinstance(webhook["auth"]["config"]["value"], str)
    assert runtime["selfservice"]["methods"]["link"] == {"enabled": True}
    prepared = (tmp_path / "ory-config" / "kratos.yaml").read_text(encoding="utf-8")
    assert REGISTRATION_CREDENTIAL_PLACEHOLDER in prepared
    assert REGISTRATION_CREDENTIAL not in prepared
    state = (tmp_path / STATE_FILE).read_text(encoding="utf-8")
    assert "KRATOS_RUNTIME_CONFIG" not in state
    assert captured_environment["KRATOS_REGISTRATION_TOKEN"] == REGISTRATION_CREDENTIAL


def test_gate_mounts_public_readiness_inputs_without_callback_credentials(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    compose = {
        "services": {
            APP_SERVICE: {
                "environment": {"PROJECT_SLUG": "ory_gate"},
                "volumes": [],
            }
        }
    }
    (tmp_path / "api" / "compose.kratos.yaml").write_text(yaml.safe_dump(compose), encoding="utf-8")

    stack._write_override()

    override = yaml.safe_load((tmp_path / "api" / "compose.gate.yaml").read_text(encoding="utf-8"))
    services = override["services"]
    public = services[APP_SERVICE]
    machine = services[MACHINE_SERVICE]
    mounts = public["volumes"]
    assert any(str(mount).endswith(":/etc/ory-config/ory-edge-ca.pem:ro") for mount in mounts)
    assert any(str(mount).endswith(":/etc/ory-config/kratos.json:ro") for mount in mounts)
    assert any(str(mount).endswith(":/etc/ory-config/identity.schema.json:ro") for mount in mounts)
    assert any(str(mount).endswith(":/etc/ory-config/access-rules.json:ro") for mount in mounts)
    assert "KRATOS_REGISTRATION_TOKEN" not in public["environment"]
    assert "GATEWAY_POLICY_TOKEN" not in public["environment"]
    assert "KRATOS_REGISTRATION_TOKEN" not in machine["environment"]
    assert "GATEWAY_POLICY_TOKEN" not in machine["environment"]
    assert REGISTRATION_CREDENTIAL not in (tmp_path / "api" / "compose.gate.yaml").read_text(encoding="utf-8")


def test_wait_ready_probes_machine_listener_before_fixture_controls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stack = _stack(tmp_path)
    calls: list[tuple[str, tuple[str, ...]]] = []

    def capture(*arguments: str, label: str, **_kwargs: object) -> str:
        calls.append((label, arguments))
        return "ready"

    monkeypatch.setattr(stack, "compose", capture)
    stack.wait_ready()

    assert [label for label, _arguments in calls] == ["machine-ready", "ready"]
    machine_probe = calls[0][1]
    assert machine_probe[:3] == ("exec", "-T", MACHINE_SERVICE)
    assert "http://127.0.0.1:8000/health" in machine_probe[-1]


def test_collector_keeps_interleaved_edge_and_machine_refusals_in_observed_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Keep a captured edge 401 between machine 403s by their observed timestamps."""
    edge_line = CAPTURED["http1"]
    edge_wall_time = (
        datetime.strptime(edge_line.split("[", 1)[1].split("]", 1)[0], "%d/%b/%Y:%H:%M:%S.%f")
        .replace(tzinfo=UTC)
        .timestamp()
    )
    now_wall_time = edge_wall_time + 30
    now_monotonic = 5000.0
    monkeypatch.setattr(
        ory_evidence,
        "_wall_to_monotonic_offset",
        lambda: now_monotonic - now_wall_time,
    )
    edge_monotonic = now_monotonic - (now_wall_time - edge_wall_time)
    saved_before_at = edge_monotonic - 0.75
    before_edge_at = edge_monotonic - 0.25
    after_edge_at = edge_monotonic + 0.25
    records = [
        _observation_record(
            "policy", saved_before_at, replica="machine-api", subject="subject-saved", service="api", status=403
        ),
        _observation_record(
            "policy", before_edge_at, replica="machine-api", subject="subject-before", service="api", status=403
        ),
        _observation_record(
            "policy", after_edge_at, replica="machine-api", subject="subject-after", service="api", status=403
        ),
    ]
    scenario = _evidence_scenario(
        events={f"policy:machine-api:{saved_before_at}": {"sequence": 1}},
    )
    events = ory_evidence._collect(_collector_stack(StubStack(tmp_path, records, edge=[edge_line]), scenario))

    assert [event["sequence"] for event in events] == [1, 2, 3, 4]
    assert [(event["policyDecisionClass"], event["httpStatus"]) for event in events] == [
        ("service_denied", 403),
        ("service_denied", 403),
        ("signed_out", 401),
        ("service_denied", 403),
    ]


@pytest.mark.parametrize(
    "case",
    [
        "destination",
        "auth-type",
        "header-name",
        "header-location",
        "competing-header",
        "duplicate-placeholder",
        "literal-credential",
    ],
)
def test_compose_refuses_a_changed_kratos_callback_before_launch(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stack = _stack(tmp_path)
    (tmp_path / "ory-config" / "oathkeeper.yaml").write_text("", encoding="utf-8")
    config_path = tmp_path / "ory-config" / "kratos.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    hooks = config["selfservice"]["flows"]["registration"]["after"]["password"]["hooks"]
    webhook = next(hook["config"] for hook in hooks if hook["hook"] == "web_hook")
    auth = webhook["auth"]
    if case == "destination":
        assert "machine-api" in REGISTRATION_CALLBACK
        webhook["url"] = REGISTRATION_CALLBACK.replace("machine-api", "replacement-host")
    elif case == "auth-type":
        auth["type"] = "bearer"
    elif case == "header-name":
        auth["config"]["name"] = "X-Other-Secret"
    elif case == "header-location":
        auth["config"]["in"] = "query"
    elif case == "competing-header":
        webhook["headers"] = {"X-Other-Secret": "value"}
    elif case == "duplicate-placeholder":
        config["duplicate"] = REGISTRATION_CREDENTIAL_PLACEHOLDER
    else:
        auth["config"]["value"] = "literal-registration-secret"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    called = False

    def capture(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(subprocess, "run", capture)

    with pytest.raises(StackError) as failure:
        stack.compose("up", label="invalid-runtime-config")

    assert not called
    assert REGISTRATION_CREDENTIAL not in str(failure.value)


def _ory_flows() -> ModuleType:
    spec = spec_from_file_location("ory_flows", TEMPLATE_ROOT / "scripts/ory_flows.py")
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _issued(header: str) -> CookieJar:
    """The jar a client holds after one response sets ``header``."""
    cookies = httpx.Cookies()
    request = httpx.Request("GET", "https://ory-gateway.test:8444/")
    cookies.extract_cookies(httpx.Response(200, headers={"set-cookie": header}, request=request))
    return cookies.jar


SESSION_COOKIE = "ory_kratos_session=value; Path=/; HttpOnly; Secure; SameSite=Lax"


def test_a_host_only_session_cookie_is_accepted() -> None:
    _ory_flows().assert_host_only_session_cookie([SESSION_COOKIE], _issued(SESSION_COOKIE))


@pytest.mark.parametrize(
    "header",
    [
        SESSION_COOKIE.replace("; Secure", ""),
        SESSION_COOKIE.replace("; HttpOnly", ""),
        SESSION_COOKIE.replace("SameSite=Lax", "SameSite=None"),
        SESSION_COOKIE + "; Domain=ory-gateway.test",
    ],
    ids=["not-secure", "script-readable", "cross-site", "parent-domain"],
)
def test_a_weaker_session_cookie_is_refused(header: str) -> None:
    with pytest.raises(SystemExit):
        _ory_flows().assert_host_only_session_cookie([header], _issued(header))


def test_a_login_that_sets_no_session_cookie_is_refused() -> None:
    with pytest.raises(SystemExit):
        _ory_flows().assert_host_only_session_cookie([], CookieJar())
