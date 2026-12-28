"""The private static UI server logs no query string. Needs Docker and curl.

Runs the pinned nginx image with the configuration ``compose.kratos.yaml`` gives it.
The edge forwards UI queries, which carry recovery and verification codes.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml
from ory_stack import TEMPLATE_ROOT, executable, free_port, run

SENTINEL = "query-sentinel-9a1d"
REFERER = f"https://ory-gateway.test/recovery?code={SENTINEL}-referer"


def _logs(container: str) -> str:
    completed = subprocess.run(
        [executable("docker"), "logs", container], capture_output=True, text=True, timeout=60, check=True
    )
    # nginx writes its access log to stdout and its error log to stderr.
    return completed.stdout + completed.stderr


@pytest.mark.parametrize(
    ("shell", "status"),
    [(True, "200"), (False, "500")],
    ids=["served", "no-application-shell"],
)
def test_the_static_ui_logs_the_path_without_its_query(tmp_path: Path, shell: bool, status: str) -> None:
    compose = yaml.safe_load((TEMPLATE_ROOT / "compose.kratos.yaml").read_text(encoding="utf-8"))
    configuration = tmp_path / "default.conf"
    # Compose reads "$$" as a literal dollar.
    configuration.write_text(compose["configs"]["ory-ui-nginx"]["content"].replace("$$", "$"), encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir(mode=0o755)
    if shell:
        (root / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    name, port = f"ory-ui-test-{uuid.uuid4().hex[:10]}", free_port()
    command = ["docker", "run", "--detach", "--name", name, "--publish", f"127.0.0.1:{port}:80"]
    command += ["--volume", f"{configuration}:/etc/nginx/conf.d/default.conf:ro"]
    command += ["--volume", f"{root}:/usr/share/nginx/html:ro", compose["services"]["ory-ui"]["image"]]
    run(command, cwd=tmp_path, label="ui-run")
    try:
        request = [executable("curl"), "--silent", "--show-error", "--output", "/dev/null"]
        request += ["--retry", "20", "--retry-all-errors", "--retry-delay", "1", "--write-out", "%{http_code}"]
        request += ["--header", f"Referer: {REFERER}", f"http://127.0.0.1:{port}/recovery?flow=f&code={SENTINEL}"]
        assert run(request, cwd=tmp_path, label="ui-request") == status
        line = f'"GET /recovery HTTP/1.1" {status}'
        deadline = time.monotonic() + 10
        while line not in (logged := _logs(name)):
            assert time.monotonic() < deadline, f"No access log line carries {line}: {logged}"
            time.sleep(0.2)
        # The error log is written while the request runs, so it is complete once the access line is.
        assert SENTINEL not in logged
    finally:
        run(["docker", "rm", "--force", name], cwd=tmp_path, label="ui-remove")
