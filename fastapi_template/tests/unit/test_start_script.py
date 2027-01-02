"""Tests for the container startup script and Uvicorn proxy trust."""

from __future__ import annotations

import os
import shlex
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from starlette.types import ASGIApp
from uvicorn._types import ASGI3Application
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware


def _run_start_script(
    tmp_path: Path,
    forwarded_allow_ips: str | None,
    arguments: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Capture the arguments passed by start.sh to Uvicorn.

    start.sh execs the container image's Uvicorn by absolute path, so this runs
    a copy of the script with only that path replaced by an argument printer.
    """
    uvicorn_stub = tmp_path / "uvicorn"
    uvicorn_stub.write_text("#!/bin/sh\nprintf '<%s>\\n' \"$@\"\n", encoding="utf-8")
    uvicorn_stub.chmod(uvicorn_stub.stat().st_mode | 0o100)

    child_env = os.environ.copy()
    child_env["HOST"] = "127.0.0.1"
    child_env["PORT"] = "9001"
    child_env["PROJECT_SLUG"] = "example_api"
    child_env.pop("FORWARDED_ALLOW_IPS", None)
    if forwarded_allow_ips is not None:
        child_env["FORWARDED_ALLOW_IPS"] = forwarded_allow_ips

    project_root = next(
        (parent for parent in Path(__file__).resolve().parents if (parent / "scripts" / "start.sh").is_file()),
        None,
    )
    assert project_root is not None, "Could not find project root containing scripts/start.sh"
    script = (project_root / "scripts" / "start.sh").read_text(encoding="utf-8")
    image_command = "exec /app/.venv/bin/uvicorn "
    assert image_command in script, "start.sh must exec the image's Uvicorn by absolute path"
    script_copy = tmp_path / "start.sh"
    script_copy.write_text(
        script.replace(image_command, f"exec {shlex.quote(str(uvicorn_stub))} "),
        encoding="utf-8",
    )
    return subprocess.run(
        ["/bin/sh", str(script_copy), *arguments],
        cwd=project_root,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _start_script_arguments(
    tmp_path: Path,
    forwarded_allow_ips: str | None,
    target: str | None = None,
) -> list[str]:
    arguments = () if target is None else (target,)
    result = _run_start_script(tmp_path, forwarded_allow_ips, arguments)
    assert result.returncode == 0, f"start.sh failed:\n{result.stderr}"

    lines = result.stdout.splitlines()
    assert all(line.startswith("<") and line.endswith(">") for line in lines), result.stdout
    return [line[1:-1] for line in lines]


@pytest.mark.parametrize(
    ("forwarded_allow_ips", "expected_allow_ips"),
    [
        pytest.param(None, "10.42.0.0/16", id="default-pod-network"),
        pytest.param("", "", id="empty-disables-trust"),
        pytest.param("192.0.2.4, 198.51.100.0/24", "192.0.2.4, 198.51.100.0/24", id="custom"),
    ],
)
def test_start_script_passes_proxy_options_and_allowlist(
    tmp_path: Path,
    forwarded_allow_ips: str | None,
    expected_allow_ips: str,
) -> None:
    """Preserve startup arguments and pass the configured allowlist as one value."""
    arguments = _start_script_arguments(tmp_path, forwarded_allow_ips)

    assert arguments.count("--proxy-headers") == 1
    assert arguments.count("--forwarded-allow-ips") == 1
    assert arguments == [
        "example_api.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        "9001",
        "--proxy-headers",
        "--forwarded-allow-ips",
        expected_allow_ips,
        "--log-config",
        "example_api/core/logging.yaml",
    ]


# COPIER:PROFILE-INTEGRATION-BEGIN
def test_start_script_selects_operator_factory(tmp_path: Path) -> None:
    arguments = _start_script_arguments(tmp_path, None, "operator")
    assert arguments == [
        "example_api.operator_api:create_operator_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        "9001",
        "--proxy-headers",
        "--forwarded-allow-ips",
        "10.42.0.0/16",
        "--log-config",
        "example_api/core/logging.yaml",
    ]


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-ORY-BEGIN
def test_start_script_selects_machine_factory(tmp_path: Path) -> None:
    arguments = _start_script_arguments(tmp_path, None, "machine")
    assert arguments[:3] == [
        "example_api.machine_api:create_machine_app",
        "--factory",
        "--host",
    ]


# COPIER:PROFILE-ORY-END
@pytest.mark.parametrize("arguments", [("unknown",), ("operator", "extra")])
def test_start_script_rejects_unknown_or_extra_arguments(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    result = _run_start_script(tmp_path, None, arguments)
    assert result.returncode == 2
    assert result.stdout == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("forwarded_allow_ips", "peer", "forwarded_host", "expected_host"),
    [
        pytest.param(None, "10.42.1.7", "203.0.113.9", "203.0.113.9", id="default-trusted"),
        pytest.param(None, "10.43.1.7", "203.0.113.9", "10.43.1.7", id="default-untrusted"),
        pytest.param(
            "192.0.2.4, 198.51.100.0/24",
            "192.0.2.4",
            "203.0.113.9",
            "203.0.113.9",
            id="custom-ip-trusted",
        ),
        pytest.param(
            "192.0.2.4, 198.51.100.0/24",
            "198.51.100.8",
            "203.0.113.9",
            "203.0.113.9",
            id="custom-cidr-trusted",
        ),
        pytest.param(
            "192.0.2.4, 198.51.100.0/24",
            "10.42.1.7",
            "203.0.113.9",
            "10.42.1.7",
            id="custom-untrusted",
        ),
        pytest.param("", "10.42.1.7", "203.0.113.9", "10.42.1.7", id="empty-untrusted"),
        pytest.param(None, "10.42.1.7", None, "10.42.1.7", id="trusted-without-header"),
    ],
)
async def test_proxy_headers_only_change_client_for_trusted_peers(
    tmp_path: Path,
    forwarded_allow_ips: str | None,
    peer: str,
    forwarded_host: str | None,
    expected_host: str,
) -> None:
    """Use Uvicorn's middleware to verify the effective allowlist."""
    arguments = _start_script_arguments(tmp_path, forwarded_allow_ips)
    allowlist = arguments[arguments.index("--forwarded-allow-ips") + 1]

    app = FastAPI()

    @app.get("/")
    async def client_address(request: Request) -> dict[str, str]:
        assert request.client is not None
        return {"client_host": request.client.host}

    app_with_proxy_headers = ProxyHeadersMiddleware(cast(ASGI3Application, app), trusted_hosts=allowlist)
    headers = {"X-Forwarded-For": forwarded_host} if forwarded_host is not None else {}
    async with AsyncClient(
        transport=ASGITransport(app=cast(ASGIApp, app_with_proxy_headers), client=(peer, 1234)),
        base_url="http://test",
    ) as client:
        response = await client.get("/", headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"client_host": expected_host}
