"""The real HTTPS edge logs no query string, over HTTP/1.1 and HTTP/2.

Needs Docker and curl. Runs the pinned HAProxy image with ``scripts/ory-edge.cfg``
in front of stand-in backends that refuse every request.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from ory_evidence import EDGE_STATUS
from ory_stack import EDGE_HOST, TEMPLATE_ROOT, executable, free_port, run

SENTINEL = "query-sentinel-5f2c"
PROTOCOLS = {"--http1.1": ("1.1", "HTTP/1.1"), "--http2": ("2", "HTTP/2.0")}
# Path sent to each listener, and the path its log line must carry.
EDGE_REQUESTS = {
    f"/api/users?logout_token={SENTINEL}": "/api/users",
    f"/api?code={SENTINEL}": "/api",
    f"/api/memberships?session_token={SENTINEL}": "/api/memberships",
    f"/verification?code={SENTINEL}": "/verification",
}
KRATOS_REQUESTS = {
    f"/self-service/recovery?flow=flow&code={SENTINEL}": "/self-service/recovery",
    f"/self-service/logout?token={SENTINEL}": "/self-service/logout",
}
STAND_IN = """\
defaults
    mode http
    timeout connect 5s
    timeout client 5s
    timeout server 5s
frontend refuse
    bind :80
    bind :4433
    bind :4455
    http-request return status 401 hdr X-Seen-Referer %[req.fhdr(Referer)]
"""


@dataclass
class Edge:
    container: str
    edge_port: int
    kratos_port: int
    certificate: Path
    workdir: Path

    def log(self) -> list[str]:
        return run(["docker", "logs", self.container], cwd=self.workdir, label="edge-log").splitlines()

    def request(self, protocol: str, port: int, path: str) -> str:
        """Send one request and return the HTTP version that carried it."""
        command = [executable("curl"), protocol, "--silent", "--show-error", "--output", "/dev/null"]
        command += ["--retry", "20", "--retry-all-errors", "--retry-delay", "1", "--write-out", "%{http_version}"]
        command += ["--cacert", str(self.certificate), "--resolve", f"{EDGE_HOST}:{port}:127.0.0.1"]
        return run([*command, f"https://{EDGE_HOST}:{port}{path}"], cwd=self.workdir, label="edge-request")


def _certificate(workdir: Path) -> tuple[Path, Path]:
    certificate, key, listener = workdir / "ca.pem", workdir / "key.pem", workdir / "listener.pem"
    command = [executable("openssl"), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
    command += ["-keyout", str(key), "-out", str(certificate), "-subj", f"/CN={EDGE_HOST}"]
    run([*command, "-addext", f"subjectAltName=DNS:{EDGE_HOST}"], cwd=workdir, label="certificate")
    listener.write_text(certificate.read_text(encoding="utf-8") + key.read_text(encoding="utf-8"), encoding="utf-8")
    return certificate, listener


@pytest.fixture(scope="module")
def edge(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Edge]:
    workdir = tmp_path_factory.mktemp("ory-edge")
    compose = yaml.safe_load((TEMPLATE_ROOT / "compose.kratos.yaml").read_text(encoding="utf-8"))
    image = compose["services"]["ory-edge"]["image"]
    edge_port, kratos_port = free_port(), free_port()
    certificate, listener = _certificate(workdir)
    configuration = (TEMPLATE_ROOT / "scripts/ory-edge.cfg").read_text(encoding="utf-8")
    for marker, value in (
        ("__ORY_EDGE_PORT__", str(edge_port)),
        ("__KRATOS_PORT__", str(kratos_port)),
        ("__TRUSTED_ORIGINS__", f"https://{EDGE_HOST}:{edge_port}"),
    ):
        configuration = configuration.replace(marker, value)
    (workdir / "edge.cfg").write_text(configuration, encoding="utf-8")
    (workdir / "stand-in.cfg").write_text(STAND_IN, encoding="utf-8")
    name = f"ory-edge-test-{uuid.uuid4().hex[:10]}"
    stand_in = f"{name}-stand-in"

    def docker(*arguments: str) -> str:
        return run(["docker", *arguments], cwd=workdir, label=f"docker-{arguments[0]}")

    mount = "/usr/local/etc/haproxy/haproxy.cfg:ro"
    created: list[tuple[str, ...]] = []
    try:
        docker("network", "create", name)
        created.append(("network", "rm", name))
        aliases = [part for alias in ("oathkeeper", "kratos", "ory-ui") for part in ("--network-alias", alias)]
        docker(
            "create", "--name", stand_in, "--network", name, *aliases, "-v", f"{workdir}/stand-in.cfg:{mount}", image
        )
        created.append(("rm", "--force", stand_in))
        docker("start", stand_in)
        ports = [part for port in (edge_port, kratos_port) for part in ("-p", f"127.0.0.1:{port}:{port}")]
        volumes = ["-v", f"{workdir}/edge.cfg:{mount}"]
        volumes += ["-v", f"{listener}:/usr/local/etc/haproxy/certs/ory-edge.pem:ro"]
        docker("create", "--name", name, "--user", "root", "--network", name, *ports, *volumes, image)
        created.append(("rm", "--force", name))
        docker("start", name)
        yield Edge(name, edge_port, kratos_port, certificate, workdir)
    finally:
        for removal in reversed(created):
            docker(*removal)


def _logged(edge: Edge, start: int, request: str) -> str:
    """The log line for ``request``; HAProxy writes it shortly after the response."""
    deadline = time.monotonic() + 10
    while not (found := [line for line in edge.log()[start:] if request in line]):
        assert time.monotonic() < deadline, f"No edge log line carries {request}: {edge.log()[start:]}"
        time.sleep(0.2)
    return found[0]


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    ("listener", "target", "logged"),
    [("edge_port", target, logged) for target, logged in EDGE_REQUESTS.items()]
    + [("kratos_port", target, logged) for target, logged in KRATOS_REQUESTS.items()],
)
def test_the_edge_logs_the_path_without_its_query(
    edge: Edge, protocol: str, listener: str, target: str, logged: str
) -> None:
    version, spelled = PROTOCOLS[protocol]
    start = len(edge.log())

    assert edge.request(protocol, getattr(edge, listener), target) == version
    line = _logged(edge, start, f'"GET {logged} {spelled}"')

    assert SENTINEL not in "\n".join(edge.log())
    if logged.startswith("/api"):
        match = EDGE_STATUS.search(line)
        assert match is not None, line
        assert match.group(2) == logged


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("listener", ["edge_port", "kratos_port"])
def test_the_edge_forwards_a_referer_without_its_query(edge: Edge, protocol: str, listener: str) -> None:
    # Kratos and Oathkeeper log request headers, and their redaction leaves Referer whole.
    page = f"https://{EDGE_HOST}:{edge.edge_port}/recovery"
    command = [executable("curl"), protocol, "--silent", "--show-error", "--output", "/dev/null"]
    command += ["--retry", "20", "--retry-all-errors", "--retry-delay", "1"]
    command += ["--write-out", "%header{x-seen-referer}", "--header", f"Referer: {page}?code={SENTINEL}"]
    port = getattr(edge, listener)
    command += ["--cacert", str(edge.certificate), "--resolve", f"{EDGE_HOST}:{port}:127.0.0.1"]

    seen = run([*command, f"https://{EDGE_HOST}:{port}/api/users"], cwd=edge.workdir, label="edge-request")

    assert seen == page
