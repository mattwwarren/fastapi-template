"""Live gates for the Ory gateway: companion browser scenario, transport checks, Android.

Run explicitly, with the sibling templates checked out::

    REACT_TEMPLATE_PATH=... WORKER_TEMPLATE_PATH=... \\
    uv run --with pyyaml pytest tests/stack/test_ory_gateway.py -o addopts= -v -s --timeout=3600 -k "not device"

Every gate needs Docker. The browser gates need Node and a Playwright Chromium.
The device gate needs ANDROID_HOME, JAVA_HOME, KVM and the emulator image named
in ``ory_device.py``. A missing input fails the gate; it is never skipped.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest
from ory_evidence import (
    active_denial,
    build_ui,
    installed_socketio_version,
    observations,
    require_signed,
    transition,
    wait_disconnect,
    write_scenario,
)
from ory_stack import (
    APP_SERVICE,
    EDGE_HOST,
    MACHINE_SERVICE,
    REPLICA_SERVICE,
    TEMPLATE_ROOT,
    Stack,
    clean_environment,
    executable,
)

STACK_ROOT = Path(__file__).resolve().parent
SHORT_SESSION_SECONDS = 20
LIVE_SESSIONS = 2
# Which replica takes an upgrade is the proxy's choice, so hold enough sockets to reach both.
HELD_SOCKETS = 8
HOLD_SECONDS = 180
ADMISSION_SECONDS = 60
PLAYWRIGHT_CONFIG = """\
import { defineConfig, devices } from '@playwright/test'
import base from './playwright.integration.config'

export default defineConfig({
  ...base,
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        launchOptions: { args: JSON.parse(process.env.ORY_GATE_CHROMIUM_ARGS ?? '[]') },
      },
    },
  ],
})
"""


def _sibling(variable: str) -> Path:
    value = os.environ.get(variable)
    assert value, f"{variable} must name the checked-out sibling template"
    source = Path(value).resolve()
    assert (source / "scripts" / "templatize.sh").is_file(), f"{variable} is missing scripts/templatize.sh"
    return source


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    """One disposable generated stack, removed even when a gate fails."""
    base = os.environ.get("ORY_GATE_WORKDIR")
    workdir = Path(base) / uuid.uuid4().hex[:8] if base else tmp_path_factory.mktemp("ory-gate") / "run"
    try:
        yield Stack.create(workdir)
    finally:
        if (workdir / "stack.json").exists():
            Stack.load(workdir).down()


def _leaf_spki(stack: Stack) -> str:
    """Pin Chromium to this run's listener key, leaving every other certificate checked."""
    openssl = executable("openssl")
    certificate = Path(stack.env["KRATOS_CONFIG_DIR"]) / "ory-edge.pem"
    public = subprocess.run(
        [openssl, "x509", "-in", str(certificate), "-pubkey", "-noout"], capture_output=True, check=True
    ).stdout
    encoded = subprocess.run(
        [openssl, "pkey", "-pubin", "-outform", "der"], input=public, capture_output=True, check=True
    ).stdout
    return base64.b64encode(hashlib.sha256(encoded).digest()).decode()


@pytest.fixture(scope="module")
def web(stack: Stack) -> tuple[Path, dict[str, str]]:
    """The companion built invite-only against the stack, and the environment to drive it."""
    project = build_ui(stack, _sibling("REACT_TEMPLATE_PATH"))
    arguments = [
        f"--host-resolver-rules=MAP {EDGE_HOST} 127.0.0.1",
        f"--ignore-certificate-errors-spki-list={_leaf_spki(stack)}",
    ]
    environment = clean_environment(
        {
            "ORY_GATE_RUN_DIR": str(stack.workdir),
            "ORY_GATE_PYTHON": sys.executable,
            "ORY_GATE_ORIGIN": stack.origin,
            "ORY_GATE_WEB_PROJECT": str(project),
            "ORY_GATE_CHROMIUM_ARGS": json.dumps(arguments),
            "ORY_GATEWAY": "1",
            "ORY_GATEWAY_HARNESS_MODULE": str(STACK_ROOT / "ory_harness.mjs"),
            "FRONTEND_URL": stack.origin,
            "VITE_ORY_SDK_URL": stack.sdk_url,
            "PLAYWRIGHT_BROWSERS_PATH": str(stack.workdir / "playwright-browsers"),
        }
    )
    subprocess.run(
        [executable("npx"), "playwright", "install", "chromium"],
        cwd=project,
        env=environment,
        check=True,
        timeout=900,
    )
    (project / "playwright.gate.config.ts").write_text(PLAYWRIGHT_CONFIG, encoding="utf-8")
    return project, environment


def test_bearer_signing_and_rejected_sessions(stack: Stack) -> None:
    """Expired and unknown sessions get 401; what reaches the app is a verified gateway JWT."""
    password = secrets.token_urlsafe(24)
    user = {"email": f"signed-{secrets.token_hex(6)}@example.com", "password": password}
    created = stack.control("user", user)
    stack.recreate_kratos(session_lifespan=f"{SHORT_SESSION_SECONDS}s")
    try:
        statuses = stack.control("rejected_sessions", user | {"expiry_seconds": SHORT_SESSION_SECONDS + 5})
    finally:
        stack.recreate_kratos(session_lifespan="24h")

    assert statuses == {
        "live_cookie": 200,
        "live_bearer": 200,
        "expired_cookie": 401,
        "expired_bearer": 401,
        "unknown_cookie": 401,
        "unknown_bearer": 401,
    }
    mine = [record for record in observations(stack) if record.get("subject") == created["identity_id"]]
    # One signed request per live credential, and none for a refused one.
    assert len([record for record in mine if record["kind"] == "signing"]) == LIVE_SESSIONS
    print(f"ORY_GATE_SOCKETIO {installed_socketio_version(stack)}")
    for evidence in require_signed(mine):
        assert (evidence["alg"], evidence["iss"], evidence["aud"]) == ("RS256", "http://oathkeeper:4456/", ["api"])
        assert evidence["kid"]
        print(f"ORY_GATE_SIGNING {json.dumps(evidence, sort_keys=True)}")


def test_no_service_log_carries_a_credential_from_a_query(stack: Stack) -> None:
    """Queries and Referers carry logout tokens and recovery codes; no container may log them."""
    user = {"email": f"logs-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    created = stack.control("user", user)
    link = stack.control("recovery_link", {"identity_id": created["identity_id"]})
    services = stack.compose("ps", "--all", "--services", label="services").split()
    before = {
        service: stack.compose("logs", "--no-color", "--no-log-prefix", service, label="logs-before")
        for service in services
    }

    values = cast(list[str], stack.control("credential_queries", user | link)["values"])

    logs = {
        service: stack.compose("logs", "--no-color", "--no-log-prefix", service, label="logs") for service in services
    }
    # Prove this test reached each inspected listener, independent of earlier tests.
    assert logs["ory-edge"].count('"GET /api/users HTTP/') > before["ory-edge"].count('"GET /api/users HTTP/')
    public_before = before[APP_SERVICE] + before[REPLICA_SERVICE]
    public_after = logs[APP_SERVICE] + logs[REPLICA_SERVICE]
    assert public_after.count("GET /users") > public_before.count("GET /users")
    assert logs[MACHINE_SERVICE].count("POST /_admin/internal/check-service HTTP/") > before[MACHINE_SERVICE].count(
        "POST /_admin/internal/check-service HTTP/"
    )
    # Named, not quoted: a failure must not copy a live credential into the test report.
    assert [service for service, log in logs.items() if any(value in log for value in values)] == []


def test_opt_in_operator_listener_uses_shared_image_and_deny_only_route(stack: Stack) -> None:
    """The console profile starts its isolated factory from the same built image."""
    stack.smoke_operator_listener()


def test_an_intervening_operator_transition_voids_the_observed_denial(stack: Stack) -> None:
    """A real restore between a committed denial and its observation is noticed."""
    user = {"email": f"moved-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    subject = stack.control("user", user) | user
    subject = {key: subject[key] for key in ("email", "subject_id", "identity_id")}
    write_scenario(stack, {"run": uuid.uuid4().hex, "since": time.monotonic(), "subjects": {"moved": subject}})
    commit = transition(stack, {"subjectAlias": "moved", "serviceAlias": "api"}, denied=True)
    assert active_denial(stack, str(commit["revision"]))["alias"] == "moved"

    stack.control("transition", subject | {"service": "api", "denied": False})

    with pytest.raises(RuntimeError, match="committed denial changed"):
        active_denial(stack, str(commit["revision"]))


def _await_admissions(stack: Stack, since: float, subject: str, held: Future[dict[str, object]]) -> dict[str, str]:
    """The replica behind each admitted socket, once every held socket is in."""
    deadline = time.monotonic() + ADMISSION_SECONDS
    while True:
        admitted = {
            record["sid"]: str(record["replica"])
            for record in observations(stack, since)
            if record["kind"] == "connect" and record["accepted"] and record["subject"] == subject
        }
        if len(admitted) == HELD_SOCKETS:
            return admitted
        assert not held.done(), f"The held sockets ended early: {held.result()}"
        assert time.monotonic() < deadline, f"Only {len(admitted)} of {HELD_SOCKETS} sockets were admitted"
        time.sleep(1)


def test_a_revocation_evicts_the_subjects_sockets_on_both_replicas(stack: Stack) -> None:
    """One committed denial closes the subject's admitted sockets on each replica in time."""
    name = f"Replicas {secrets.token_hex(4)}"
    user = {"email": f"replicas-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    created = stack.control("user", user | {"organizations": {name: "member"}})
    organization = cast(dict[str, str], created["organizations"])[name]
    subject = user | {key: str(created[key]) for key in ("subject_id", "identity_id")}
    since = time.monotonic()
    write_scenario(stack, {"run": uuid.uuid4().hex, "since": since, "subjects": {"held": subject}})
    target = {"subjectAlias": "held", "serviceAlias": "api"}
    request = user | {"auth": {"org_id": organization}, "sockets": HELD_SOCKETS, "hold_seconds": HOLD_SECONDS}

    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(stack.control, "socket_hold", request)
        replicas = _await_admissions(stack, since, subject["identity_id"], held)
        assert set(replicas.values()) == {"replica-a", "replica-b"}

        revision = str(transition(stack, target, denied=True)["revision"])
        try:
            evidence = wait_disconnect(stack, {"revision": revision, "timeoutMilliseconds": 60_000})
            sids = active_denial(stack, revision)["sids"]
            assert {replicas[sid] for sid in sids} == {"replica-a", "replica-b"}
        finally:
            transition(stack, target, denied=False)
        assert held.result() == {"outcomes": ["disconnected"] * HELD_SOCKETS}
    print(f"ORY_GATE_EVICTION sockets={len(sids)} elapsed_ms={evidence['elapsedMilliseconds']}")


def test_socket_admission_refusals_through_the_proxy(stack: Stack) -> None:
    """Both transports refuse a bad selector, and a wrong-audience verifier has no fallback."""
    name = f"Sockets {secrets.token_hex(4)}"
    user = {"email": f"socket-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    created = stack.control("user", user | {"organizations": {name: "member"}})
    organization = cast(dict[str, str], created["organizations"])[name]
    valid = {"org_id": organization}
    refused = {"missing": None, "malformed": {"org_id": "not-a-uuid"}, "foreign": {"org_id": str(uuid.uuid4())}}
    since = time.monotonic()

    def connect(attempts: dict[str, object], *transports: str) -> dict[str, object]:
        return stack.control("socket_connect", user | {"attempts": attempts, "transports": list(transports)})

    def seen() -> list[dict[str, Any]]:
        return observations(stack, since, (APP_SERVICE,))

    def rooms() -> int:
        return len([r for r in seen() if r["kind"] == "enter" and r["room"].startswith("org:")])

    # Polling needs every request on one replica, and the second shares the service name.
    stack.compose("stop", REPLICA_SERVICE, label="replica-stop")
    try:
        transports = ("websocket", "polling")
        assert connect({"before": valid, **refused, "after": valid}, *transports) == {
            f"{transport}_{case}": "admitted" if case in {"before", "after"} else "denied"
            for transport in transports
            for case in ("before", *refused, "after")
        }
        assert rooms() == 2 * len(transports)

        stack.recreate_application(audience="not-the-gateway-audience")
        try:
            since = time.monotonic()
            payload = valid | {"token": secrets.token_urlsafe(32)}
            assert connect({"wrong-audience": payload}, "websocket") == {"websocket_wrong-audience": "denied"}
            # The proxy's own JWT arrived and is sound; only this application's verifier refused it.
            assert [r["outcome"] for r in seen() if r["kind"] == "signing"] == ["verified"]
            # A refusal at the gateway verifier never reaches the direct-provider one.
            assert [r for r in seen() if r["kind"] == "direct_verify"] == []
            assert rooms() == 0
        finally:
            stack.recreate_application(audience="api")
        assert connect({"restored": valid}, "websocket") == {"websocket_restored": "admitted"}
    finally:
        stack.compose("start", REPLICA_SERVICE, label="replica-start")
        stack.wait_ready()


def test_transport_checks_in_a_real_browser(web: tuple[Path, dict[str, str]]) -> None:
    _, environment = web
    subprocess.run(
        [executable("node"), str(STACK_ROOT / "ory_browser.mjs")],
        cwd=TEMPLATE_ROOT,
        env=environment,
        check=True,
        timeout=900,
    )


def test_companion_react_gateway_scenario(web: tuple[Path, dict[str, str]]) -> None:
    project, environment = web
    subprocess.run(
        [executable("npx"), "playwright", "test", "--config", "playwright.gate.config.ts"],
        cwd=project,
        env=environment,
        check=True,
        timeout=1200,
    )


def test_companion_android_device_scenario(stack: Stack) -> None:
    mobile = _sibling("MOBILE_TEMPLATE_PATH")
    subprocess.run(
        [sys.executable, str(STACK_ROOT / "ory_device.py"), "run", str(stack.workdir), str(mobile)],
        cwd=TEMPLATE_ROOT,
        check=True,
        timeout=3000,
    )
