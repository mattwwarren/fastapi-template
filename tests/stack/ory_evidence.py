"""Private collector and scenario controls behind the React gateway harness.

``python tests/stack/ory_evidence.py <run directory>`` reads one JSON request
from standard input and prints one ``GATE_RESULT`` line. Events are built only
from what the edge and the application replicas recorded. Nothing is inferred
from a requested action or an expected fixture result.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ory_stack import (
    APP_SERVICE,
    MACHINE_SERVICE,
    OBSERVATION_FILE,
    REPLICA_SERVICE,
    TEMPLATE_ROOT,
    Stack,
    clean_environment,
    executable,
    run,
)

SCENARIO_FILE = "scenario.json"
EVENT_NAME = "resource:updated"
MARKER_FIELD = "gate_marker"
DELIVERY_SECONDS = 2.0
EVICTION_MILLISECONDS = 60_000
SOCKETIO_PACKAGE = "python-socketio"
SOCKETIO_FLOOR, SOCKETIO_CAP = (5, 17, 0), (5, 18, 0)
ABSENT = "none"
API_SERVICE = "api"
HTTP_DENIED = 403
HTTP_UNAUTHORIZED = 401
UPGRADED = 101
SDK_PACKAGE = "@ory/client-fetch"
SDK_VERSION = "1.22.66"
GENERATE_REACT = (
    "copier",
    "copy",
    "--defaults",
    "--trust",
    "--data=project_name=Gate Web",
    "--data=auth_provider=ory",
    "--data=ory_hosted_ui=false",
    "--data=use_mocks=false",
)
# Written beside the built UI, so the served copy says which tree it was built from.
REVISION_STAMP = "gate-revision.txt"
SERVER_DISCONNECT = "server disconnect"
# The watcher disconnects the same way for an outage or a stale renewal; only this reason read the deny.
REVOKED_REASON = "policy_changed"
ORGANIZATION_ALIASES = ("org-a", "org-b", "nonmember")
PRIVATE_CLIENT_MARKERS = (
    "/_admin/platform/v1/me",
    "/_admin/internal/check-service",
    "/_admin/webhooks/kratos/registration",
    "checkOperatorAccess",
    "GatewayServiceCheck",
    "KratosRegistrationPayload",
    "KratosIdentity",
    "KratosIdentityTraits",
    "admin-internal",
    "admin-webhooks",
    "operator-access",
    "X-Gateway-Policy",
    "X-Kratos-Registration",
    "x-gateway-policy",
    "x-kratos-registration",
    "GATEWAY_POLICY_TOKEN",
    "KRATOS_REGISTRATION_TOKEN",
)
PROBES = {
    "http": "/api/memberships",
    "service": "/api/users",
    "tenant": "/api/memberships",
    "event": "/api/memberships",
}
# The edge logs the path alone, so HTTP/2's absolute request URL never reaches this line.
EDGE_STATUS = re.compile(r'(?:\+?-?\d+/){4}\+?-?\d+ (\d{3}) .*"(?:GET|POST|PATCH|DELETE) (/api\S*) ')
EDGE_TIMESTAMP = re.compile(r"\[(\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2}\.\d{3})\]")


def _scenario(stack: Stack) -> dict[str, Any]:
    return dict(json.loads((stack.workdir / SCENARIO_FILE).read_text(encoding="utf-8")))


def write_scenario(stack: Stack, scenario: dict[str, Any]) -> None:
    path = stack.workdir / SCENARIO_FILE
    path.touch(mode=0o600)
    path.write_text(json.dumps(scenario), encoding="utf-8")


def observations(
    stack: Stack,
    since: float = 0.0,
    services: tuple[str, ...] = (APP_SERVICE, REPLICA_SERVICE, MACHINE_SERVICE),
) -> list[dict[str, Any]]:
    """Public replica and machine records on one monotonic timeline, from ``since`` on."""
    records: list[dict[str, Any]] = []
    for service in services:
        output = stack.compose(
            "exec", "-T", service, "sh", "-c", f"cat {OBSERVATION_FILE} 2>/dev/null || true", label="observations"
        )
        records.extend(json.loads(line) for line in output.splitlines() if line.strip())
    return sorted((record for record in records if record["at"] >= since), key=lambda record: record["at"])


def _edge_log(stack: Stack) -> list[str]:
    return stack.compose("logs", "--no-color", "--no-log-prefix", "ory-edge", label="edge-log").splitlines()


def _wall_to_monotonic_offset() -> float:
    """Map HAProxy's UTC wall timestamps to the observer's shared host monotonic clock."""
    return time.monotonic() - time.time()


def _user(
    stack: Stack, password: str, organizations: dict[str, str | None], scenario: dict[str, Any]
) -> dict[str, Any]:
    """Invite, verify, activate and map an invitee whose code is still unredeemed."""
    email = f"gate-{secrets.token_hex(6)}@example.com"
    named = {scenario["organizations"][alias]["name"]: role for alias, role in organizations.items()}
    created = stack.control("user", {"email": email, "password": password, "organizations": named})
    return {"email": email, "password": password, **created}


def _invitee(stack: Stack, password: str, organizations: dict[str, str], scenario: dict[str, Any]) -> dict[str, Any]:
    email = f"gate-{secrets.token_hex(6)}@example.com"
    invitation = stack.control("invite", {"email": email})
    named = {scenario["organizations"][alias]["name"]: role for alias, role in organizations.items()}
    finished = stack.control("finish", {"email": email, "organizations": named, **invitation})
    return {"email": email, "password": password, **invitation, **finished}


def _handoff(user: dict[str, Any]) -> dict[str, str]:
    return {"entryUrl": str(user["recovery_link"]), "recoveryCode": str(user["recovery_code"])}


def provision(stack: Stack) -> dict[str, Any]:
    """Create the run's organizations, invitations and identities."""
    suffix = secrets.token_hex(4)
    scenario: dict[str, Any] = {
        "organizations": {alias: {"name": f"Gate {alias} {suffix}"} for alias in ORGANIZATION_ALIASES},
        "events": {},
        "published": {},
        "run": uuid.uuid4().hex,
        # Earlier tests share the stack: neither their records nor their edge lines are this run's.
        "since": time.monotonic(),
        "edge_lines": len(_edge_log(stack)),
    }
    password = secrets.token_urlsafe(24)
    link_password = secrets.token_urlsafe(24)
    member = {"org-a": "member", "org-b": "member"}
    # The nonmember organization must exist without any membership for these users.
    service_denied = _user(stack, secrets.token_urlsafe(24), {"org-a": "member", "nonmember": None}, scenario)
    nonmember_id = service_denied["organizations"][scenario["organizations"]["nonmember"]["name"]]
    stack.control(
        "transition",
        {key: service_denied[key] for key in ("email", "subject_id", "identity_id")}
        | {"service": API_SERVICE, "denied": True},
    )
    invitee = _invitee(stack, password, member, scenario)
    link = _invitee(stack, link_password, {"org-a": "member"}, scenario)
    link_url = stack.control("recovery_link", {"identity_id": link["identity_id"]})["recovery_link"]
    replacement = _invitee(stack, password, {"org-a": "member"}, scenario)
    changed = _invitee(stack, password, {"org-a": "member"}, scenario)
    used = _invitee(stack, secrets.token_urlsafe(24), {"org-a": "member"}, scenario)
    stack.control(
        "redeem",
        {
            key: used[key]
            for key in ("email", "subject_id", "identity_id", "password", "recovery_link", "recovery_code")
        },
    )
    transport = _user(stack, secrets.token_urlsafe(24), {"org-a": "admin", "org-b": "member"}, scenario)
    disabled = {"email": f"gate-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    stack.control("disabled", disabled)
    for alias in ("org-a", "org-b"):
        scenario["organizations"][alias]["id"] = invitee["organizations"][scenario["organizations"][alias]["name"]]
    scenario["organizations"]["nonmember"]["id"] = nonmember_id
    # Committed application rows, so a saved session is checked against something it did not supply.
    scenario["users"] = {
        user["identity_id"]: user["user_id"]
        for user in (service_denied, invitee, link, replacement, changed, used, transport)
    }
    scenario["subjects"] = {
        alias: {key: user[key] for key in ("email", "subject_id", "identity_id")}
        for alias, user in (("invitee", invitee), ("link-invitee", link), ("service-denied", service_denied))
    }
    write_scenario(stack, scenario)
    credentials = ("email", "password")
    return {
        "codeHandoff": _handoff(invitee),
        "linkHandoff": {"entryUrl": str(link_url)},
        "replacementHandoff": _handoff(replacement),
        "changedSelectionHandoff": _handoff(changed),
        "replayHandoff": _handoff(used),
        "invitee": {key: invitee[key] for key in credentials},
        "linkInvitee": {key: link[key] for key in credentials},
        "disabledIdentity": disabled,
        "serviceDeniedIdentity": {key: service_denied[key] for key in credentials},
        "identityAliases": {
            "invitee": "invitee",
            "linkInvitee": "link-invitee",
            "serviceDenied": "service-denied",
            "disabled": "disabled",
        },
        "organizations": scenario["organizations"],
        "probes": PROBES,
        "serviceAlias": API_SERVICE,
        "transportIdentity": {key: transport[key] for key in (*credentials, "user_id")},
    }


class _Timeline:
    """Join one snapshot of records into the companion's event shape."""

    def __init__(self, records: list[dict[str, Any]], scenario: dict[str, Any]) -> None:
        self.records = records
        self.aliases = {item["id"]: alias for alias, item in scenario["organizations"].items()}
        self.markers = set(scenario["published"].values())
        self.users: dict[str, str] = scenario.get("users", {})
        self.connections: dict[str, str] = {}
        self.replicas: dict[str, str] = {}

    def _latest(self, kind: str, before: float | None = None, **match: object) -> dict[str, Any] | None:
        for index in range(len(self.records) - 1, -1, -1):
            record = self.records[index]
            if record["kind"] != kind or (before is not None and record["at"] > before):
                continue
            if all(record.get(key) == value for key, value in match.items()):
                return record
        return None

    def delivered(self, sid: str) -> list[dict[str, Any]]:
        return [
            record
            for record in self.records
            if record["kind"] == "delivery"
            and record["sid"] == sid
            and record["event"] == EVENT_NAME
            and (record.get("payload") or {}).get(MARKER_FIELD) in self.markers
        ]

    def _event(self, **fields: object) -> dict[str, Any]:
        defaults: dict[str, object] = {
            "serviceAlias": API_SERVICE,
            "organizationAlias": ABSENT,
            "connectionAlias": ABSENT,
            "replicaAlias": ABSENT,
            "httpStatus": None,
            "upgradeStatus": None,
            "namespaceOutcome": "not_attempted",
            "eventDelivery": "not_applicable",
            "admittedOrganizationId": None,
        }
        return defaults | fields

    def _require_saved_session(self, record: dict[str, Any]) -> None:
        """An accepted socket's saved session must name exactly who was verified and what was asked for."""
        expected = {
            "subject": record["subject"],
            "issuer": record["issuer"],
            "user_id": self.users.get(record["subject"]),
            "org_id": record["organization"],
        }
        saved = record["session"] or {}
        wrong = [name for name, value in expected.items() if value is None or saved.get(name) != value]
        if wrong:
            msg = f"An admitted socket's saved session does not corroborate its {', '.join(wrong)}"
            raise RuntimeError(msg)

    def _connect(self, record: dict[str, Any]) -> dict[str, Any]:
        subject, organization, sid = record["subject"], record["organization"], record["sid"]
        accepted = bool(record["accepted"])
        if accepted:
            self._require_saved_session(record)
        alias = self.aliases.get(organization, ABSENT)
        http = self._latest("http", subject=subject, organization=organization)
        upgrade = self._latest("upgrade", before=record["at"], subject=subject, replica=record["replica"])
        policy = self._latest("policy", before=record["at"], subject=subject)
        if accepted:
            decision = "allow"
        elif policy is not None and policy["status"] == HTTP_DENIED:
            decision = "service_denied"
        else:
            decision = "tenant_denied"
        room = self._latest("enter", sid=sid, room=f"org:{organization}")
        return self._event(
            organizationAlias=alias,
            connectionAlias=self.connections.setdefault(sid, f"conn-{len(self.connections) + 1}"),
            replicaAlias=record["replica"],
            httpStatus=http["status"] if http else None,
            upgradeStatus=UPGRADED if upgrade else None,
            namespaceOutcome="admitted" if accepted and room else "denied",
            policyDecisionClass=decision,
            eventDelivery="delivered" if self.delivered(sid) else "not_delivered",
            admittedOrganizationId=organization if accepted and room else None,
        )

    def events(self) -> dict[str, dict[str, Any]]:
        built: dict[str, dict[str, Any]] = {}
        for record in self.records:
            key = f"{record['kind']}:{record['replica']}:{record['at']}"
            if record["kind"] == "connect":
                built[key] = self._connect(record)
            elif record["kind"] == "policy" and record["status"] == HTTP_DENIED:
                built[key] = self._event(
                    serviceAlias=record["service"], httpStatus=record["status"], policyDecisionClass="service_denied"
                )
        return built


def _signed_out(stack: Stack, skip: int) -> dict[str, tuple[float, dict[str, Any]]]:
    """The edge is the only witness of a request refused before it reached the application."""
    built: dict[str, tuple[float, dict[str, Any]]] = {}
    wall_to_monotonic_offset = _wall_to_monotonic_offset()
    for line in _edge_log(stack)[skip:]:
        match = EDGE_STATUS.search(line)
        if match is None or int(match.group(1)) != HTTP_UNAUTHORIZED:
            continue
        timestamp_match = EDGE_TIMESTAMP.search(line)
        if timestamp_match is None:
            observed_at = time.monotonic()
        else:
            try:
                wall_time = datetime.strptime(timestamp_match.group(1), "%d/%b/%Y:%H:%M:%S.%f").replace(tzinfo=UTC)
            except ValueError as error:
                msg = "An edge refusal has an invalid observed timestamp"
                raise RuntimeError(msg) from error
            observed_at = wall_time.timestamp() + wall_to_monotonic_offset
        event = _Timeline([], {"organizations": {}, "published": {}})._event(
            httpStatus=int(match.group(1)), policyDecisionClass="signed_out"
        )
        built[f"edge:{len(built)}"] = (observed_at, event)
    return built


def _publish(stack: Stack, scenario: dict[str, Any]) -> None:
    """Send one worker event to every organization holding a not-yet-probed socket."""
    records = observations(stack, scenario["since"])
    closed = {record["sid"] for record in records if record["kind"] == "disconnect"}
    waiting = {
        record["organization"]
        for record in records
        if record["kind"] == "connect"
        and record["accepted"]
        and record["sid"] not in closed
        and not _Timeline(records, scenario).delivered(record["sid"])
    }
    for organization in sorted(waiting):
        marker = uuid.uuid4().hex
        scenario["published"][marker] = marker
        stack.control(
            "publish",
            {"event": EVENT_NAME, "payload": {MARKER_FIELD: marker}, "organization_id": organization},
        )
        scenario["published"][f"organization:{marker}"] = organization
    if waiting:
        time.sleep(DELIVERY_SECONDS)


def _require_isolated(records: list[dict[str, Any]], scenario: dict[str, Any]) -> None:
    """No socket may receive an event published to an organization it did not join."""
    joined = {record["sid"]: record["organization"] for record in records if record["kind"] == "connect"}
    for record in records:
        if record["kind"] != "delivery" or record["event"] != EVENT_NAME:
            continue
        marker = (record.get("payload") or {}).get(MARKER_FIELD)
        target = scenario["published"].get(f"organization:{marker}")
        if target is not None and joined.get(record["sid"]) != target:
            msg = "A worker event crossed organizations"
            raise RuntimeError(msg)


def require_signed(records: list[dict[str, Any]]) -> list[dict[str, object]]:
    """Refuse any unverified or raw credential upstream; return the redacted evidence."""
    signed = [record for record in records if record["kind"] == "signing"]
    for record in signed:
        if record["outcome"] != "verified" or not record["subject_matches"] or record["session_credential"]:
            msg = f"A protected request carried an unverified or raw credential: {record['outcome']}"
            raise RuntimeError(msg)
    fields = ("alg", "kid", "iss", "aud", "outcome")
    distinct = {json.dumps({name: record[name] for name in fields}, sort_keys=True) for record in signed}
    return [dict(json.loads(item)) for item in sorted(distinct)]


def _collect(stack: Stack) -> list[dict[str, Any]]:
    scenario = _scenario(stack)
    _publish(stack, scenario)
    records = observations(stack, scenario["since"])
    _require_isolated(records, scenario)
    require_signed(records)
    timeline_events = _Timeline(records, scenario).events()
    current = [(float(key.rsplit(":", 1)[1]), key, event) for key, event in timeline_events.items()]
    current.extend(
        (observed_at, key, event) for key, (observed_at, event) in _signed_out(stack, scenario["edge_lines"]).items()
    )
    current.sort(key=lambda item: item[0])
    stored: dict[str, Any] = scenario["events"]
    next_sequence = len(stored) + 1
    for _observed_at, key, event in current:
        if key in stored:
            sequence = stored[key]["sequence"]
        else:
            sequence = next_sequence
            next_sequence += 1
        stored[key] = {**event, "sequence": sequence}
    write_scenario(stack, scenario)
    return sorted(stored.values(), key=lambda event: event["sequence"])


def events(stack: Stack, request: dict[str, Any]) -> list[dict[str, Any]]:
    after = int(request.get("after") or 0)
    return [event for event in _collect(stack) if event["sequence"] > after]


def transition(stack: Stack, request: dict[str, Any], *, denied: bool) -> dict[str, Any]:
    scenario = _scenario(stack)
    subject = scenario["subjects"][request["subjectAlias"]]
    service = request["serviceAlias"]
    held = None
    if not denied and "denial" in scenario:
        # Why: a restore must never overwrite a pair the committed denial no longer owns.
        held = active_denial(stack, scenario["denial"]["revision"])
        if (request["subjectAlias"], service) != (held["alias"], held["service"]):
            msg = "Only the denied pair can be restored"
            raise RuntimeError(msg)
    result = stack.control("transition", subject | {"service": service, "denied": denied})
    if held is not None and (
        result["revision"] != held["pair"] + 1
        or result["subject_revision"] != held["subject_revision"]
        or result["service_revision"] != held["service_revision"]
    ):
        msg = "The restore did not commit the next revision of the denied pair"
        raise RuntimeError(msg)
    revision = f"{service}-pair-r{result['revision']}-{scenario['run']}"
    # The commit lies inside the bracket; its start bounds elapsed time from above.
    started = round(float(str(result["started"])) * 1000)
    uncertainty = round(float(str(result["finished"])) * 1000) - started
    if denied:
        records = observations(stack, scenario["since"])
        # Only a socket gone before the bracket opened; the denial's own evictions are its evidence.
        closed = {
            record["sid"]
            for record in records
            if record["kind"] == "disconnect" and record["at"] < float(str(result["started"]))
        }
        admitted = [
            record["sid"]
            for record in records
            if record["kind"] == "connect"
            and record["accepted"]
            and record["subject"] == subject["identity_id"]
            and record["sid"] not in closed
        ]
        scenario["denial"] = {
            "revision": revision,
            "pair": result["revision"],
            "subject_revision": result["subject_revision"],
            "service_revision": result["service_revision"],
            "start": started,
            "uncertainty": uncertainty,
            "sids": admitted,
            "alias": request["subjectAlias"],
            "service": service,
        }
    else:
        scenario.pop("denial", None)
    write_scenario(stack, scenario)
    return {
        "revision": revision,
        "effectiveCommitTime": started,
        "timeline": "monotonic",
        "uncertaintyMilliseconds": uncertainty,
    }


def active_denial(stack: Stack, revision: str) -> dict[str, Any]:
    scenario = _scenario(stack)
    denial = scenario.get("denial")
    if not denial or denial["revision"] != revision:
        msg = "Only the active committed denial can be observed"
        raise RuntimeError(msg)
    snapshot = stack.control("snapshot", scenario["subjects"][denial["alias"]] | {"service": denial["service"]})
    if not snapshot["denied"] or snapshot["revision"] != denial["pair"]:
        msg = "The committed denial changed while it was being observed"
        raise RuntimeError(msg)
    return dict(denial)


def wait_disconnect(stack: Stack, request: dict[str, Any]) -> dict[str, Any]:
    denial = active_denial(stack, request["revision"])
    if not denial["sids"]:
        msg = "No admitted socket existed when the denial committed"
        raise RuntimeError(msg)
    deadline = time.monotonic() + request["timeoutMilliseconds"] / 1000
    start = denial["start"] / 1000
    while True:
        records = [record for record in observations(stack) if record["at"] >= start]
        left = {record["sid"] for record in records if record["kind"] == "leave"}
        closed = {
            record["sid"]: record
            for record in records
            if record["kind"] == "disconnect" and record["reason"] == SERVER_DISCONNECT
        }
        if all(sid in left and sid in closed for sid in denial["sids"]):
            break
        if time.monotonic() > deadline:
            msg = "The revoked sockets were not disconnected in time"
            raise RuntimeError(msg)
        time.sleep(1)
    evictions = [record for record in records if record["kind"] == "eviction"]
    if any({item["reason"] for item in evictions if item["sid"] == sid} != {REVOKED_REASON} for sid in denial["sids"]):
        msg = "A revoked socket was not evicted for the policy change"
        raise RuntimeError(msg)
    active_denial(stack, request["revision"])
    stop = round(max(closed[sid]["at"] for sid in denial["sids"]) * 1000)
    if stop - denial["start"] + denial["uncertainty"] > EVICTION_MILLISECONDS:
        msg = "The eviction deadline was exceeded once timing uncertainty is counted"
        raise RuntimeError(msg)
    return {
        "revision": denial["revision"],
        "timeline": "monotonic",
        "start": denial["start"],
        "stop": stop,
        "elapsedMilliseconds": stop - denial["start"],
        "uncertaintyMilliseconds": denial["uncertainty"],
        "serverInitiated": True,
        "roomRemovalCorrelated": all(sid in left for sid in denial["sids"]),
        "connectionTerminationCorrelated": all(sid in closed for sid in denial["sids"]),
    }


def observe_denied(stack: Stack, request: dict[str, Any]) -> list[dict[str, Any]]:
    active_denial(stack, request["revision"])
    seen = {event["sequence"] for event in _collect(stack)}
    time.sleep(request["durationMilliseconds"] / 1000)
    observed = [event for event in _collect(stack) if event["sequence"] not in seen]
    active_denial(stack, request["revision"])
    return observed


def _image_id(reference: str, cwd: Path) -> str:
    return run(["docker", "image", "inspect", "--format", "{{.Id}}", reference], cwd=cwd, label="image").strip()


def _container(stack: Stack, service: str, template: str) -> str:
    identifier = stack.compose("ps", "--quiet", service, label="ps").strip()
    return run(["docker", "inspect", "--format", template, identifier], cwd=stack.api, label="inspect").strip()


def _lock_integrity(lockfile: Path) -> str:
    packages = json.loads(lockfile.read_text(encoding="utf-8"))["packages"]
    return str(packages[f"node_modules/{SDK_PACKAGE}"]["integrity"])


def assert_public_customer_artifacts(public_spec: object, generated_types: Path, dist: Path) -> None:
    """Reject private operations and components from Ory's generated customer artifacts."""
    encoded_spec = json.dumps(public_spec, sort_keys=True)
    assert all(marker not in encoded_spec for marker in PRIVATE_CLIENT_MARKERS)
    assert isinstance(public_spec, dict)
    paths = public_spec.get("paths")
    assert isinstance(paths, dict)
    assert all(not str(path).startswith("/_admin") for path in paths)
    assert "/users" in paths

    assert generated_types.is_file()
    generated_content = generated_types.read_text(encoding="utf-8")
    users_path = re.search(r'(?m)^\s*["\']/users["\']\s*:\s*\{', generated_content)
    assert users_path is not None, "Generated Ory customer types omitted the public /users path"
    following_paths = re.search(r'(?m)^\s*["\']/[^"\']+["\']\s*:\s*\{', generated_content[users_path.end() :])
    users_block = (
        generated_content[users_path.end() : users_path.end() + following_paths.start()]
        if following_paths
        else generated_content[users_path.end() :]
    )
    assert re.search(r"(?m)^\s*get\s*:", users_block), "Generated Ory customer types omitted GET /users"
    artifacts = [
        generated_types,
        *[path for path in dist.rglob("*") if path.is_file() and path.suffix in {".js", ".mjs", ".map"}],
    ]
    assert len(artifacts) > 1, "React build emitted no inspectable JavaScript assets"
    for path in artifacts:
        content = path.read_text(encoding="utf-8")
        assert all(marker not in content for marker in PRIVATE_CLIENT_MARKERS), path


def build_ui(stack: Stack, react_source: Path) -> Path:
    """Generate the companion, build it invite-only against this stack and serve it.

    Returns the generated project. The source checkout is cloned, never changed.
    """
    clone = stack.workdir / "react-source"
    template = stack.workdir / "react-template"
    project = stack.workdir / "react"
    environment = clean_environment()
    candidate = run(["git", "rev-parse", "HEAD"], cwd=react_source, label="react-candidate").strip()
    run(["git", "clone", "--quiet", str(react_source), str(clone)], cwd=stack.workdir, label="clone-react")
    run(["bash", "scripts/templatize.sh", str(template)], cwd=clone, env=environment, label="templatize-react")
    run(
        [*GENERATE_REACT, str(template), str(project)],
        cwd=stack.workdir,
        env=environment,
        label="generate-react",
    )
    run(["npm", "install", "--no-audit", "--no-fund"], cwd=project, env=environment, label="npm-install")
    settings = {
        "VITE_AUTH_PROVIDER": "ory",
        "VITE_ORY_HOSTED_UI": "false",
        "VITE_ORY_SDK_URL": stack.sdk_url,
        "VITE_ORY_REGISTRATION_ENABLED": "false",
        "VITE_API_URL": "/api",
        "VITE_WS_URL": stack.origin,
        "VITE_USE_MOCKS": "false",
    }
    run(["bash", "scripts/export-openapi.sh"], cwd=stack.api, env=environment, label="export-public-openapi")
    public_spec_path = stack.workdir / "specs" / "openapi.json"
    public_spec: object = json.loads(public_spec_path.read_text(encoding="utf-8"))
    assert isinstance(public_spec, dict)
    paths = public_spec.get("paths")
    assert isinstance(paths, dict)
    assert all(not str(path).startswith("/_admin") for path in paths)
    assert "/users" in paths
    generated_types = project / "src" / "api" / "generated" / "types.ts"
    run(
        ["npm", "run", "generate:types"],
        cwd=project,
        env=clean_environment({"OPENAPI_FILE": "../specs/openapi.json"}),
        label="generate-public-api-types",
    )
    run(["npm", "run", "build"], cwd=project, env=clean_environment(settings), label="build-react")
    assert_public_customer_artifacts(public_spec, generated_types, project / "dist")
    built = run(["git", "rev-parse", "HEAD"], cwd=clone, label="react-revision")
    (project / "dist" / REVISION_STAMP).write_text(built, encoding="utf-8")
    served = Path(stack.env["ORY_UI_ROOT"])
    shutil.copytree(project / "dist", served, dirs_exist_ok=True)
    files = sorted(str(item.relative_to(project / "dist")) for item in (project / "dist").rglob("*") if item.is_file())
    digest = hashlib.sha256()
    for name in files:
        digest.update(name.encode() + b"\0" + (project / "dist" / name).read_bytes())
    installed_sdk = json.loads((project / "node_modules" / SDK_PACKAGE / "package.json").read_text(encoding="utf-8"))
    record: dict[str, Any] = {
        "files": files,
        "pinned": {
            "frontendSourceRevision": candidate,
            "frontendArtifactIdentity": f"sha256:{digest.hexdigest()}",
            "sdkVersion": SDK_VERSION,
            "lockIntegrity": _lock_integrity(clone / "package-lock.json"),
            "backendSourceRevision": run(["git", "rev-parse", "HEAD"], cwd=TEMPLATE_ROOT, label="revision").strip(),
        },
        "installed": {
            "sdkVersion": str(installed_sdk["version"]).removeprefix("v"),
            "lockIntegrity": _lock_integrity(project / "package-lock.json"),
        },
    }
    record["pinned"]["policySourceRevision"] = record["pinned"]["backendSourceRevision"]
    (stack.workdir / "ui-build.json").write_text(json.dumps(record), encoding="utf-8")
    return project


def require_socketio_version(version: str) -> str:
    """The running image honours the retained ``>=5.17.0,<5.18`` cap."""
    release = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if release is None or not SOCKETIO_FLOOR <= tuple(int(part) for part in release.groups()) < SOCKETIO_CAP:
        msg = f"The installed {SOCKETIO_PACKAGE} {version} is outside the retained cap"
        raise RuntimeError(msg)
    return version


def installed_socketio_version(stack: Stack) -> str:
    script = f"import importlib.metadata as m; print(m.version('{SOCKETIO_PACKAGE}'))"
    output = stack.compose("exec", "-T", APP_SERVICE, "/app/.venv/bin/python", "-c", script, label="socketio-version")
    return require_socketio_version(output.strip())


def _served(stack: Stack, name: str) -> bytes:
    """One frontend file as the edge serves it."""
    return subprocess.run(
        [
            executable("curl"),
            "--silent",
            "--show-error",
            "--fail",
            "--cacert",
            str(stack.ca_file),
            "--resolve",
            f"ory-gateway.test:{stack.edge_port}:127.0.0.1",
            f"{stack.origin}/{name}",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout


def provenance(stack: Stack) -> dict[str, Any]:
    """Pair what preparation recorded with what the running stack serves."""
    build = json.loads((stack.workdir / "ui-build.json").read_text(encoding="utf-8"))
    frontend_revision = _served(stack, REVISION_STAMP).decode(errors="replace").strip()
    if frontend_revision != build["pinned"]["frontendSourceRevision"]:
        msg = "The served frontend was not built from the candidate revision"
        raise RuntimeError(msg)
    digest = hashlib.sha256()
    for name in build["files"]:
        digest.update(name.encode() + b"\0" + _served(stack, name))
    compose = stack.compose("config", "--format", "json", label="config")
    services = json.loads(compose)["services"]
    backend_revision = _container(stack, APP_SERVICE, '{{index .Config.Labels "gate.revision"}}')
    replica_revision = _container(stack, REPLICA_SERVICE, '{{index .Config.Labels "gate.revision"}}')
    policy_revision = _container(stack, MACHINE_SERVICE, '{{index .Config.Labels "gate.revision"}}')
    pinned = dict(build["pinned"])
    observed = dict(build["installed"])
    observed["frontendSourceRevision"] = frontend_revision
    observed["frontendArtifactIdentity"] = f"sha256:{digest.hexdigest()}"
    observed["backendSourceRevision"] = backend_revision
    observed["replicaSourceRevision"] = replica_revision
    observed["policySourceRevision"] = policy_revision
    expected_listener_image = _image_id(stack.env["FASTAPI_IMAGE"], stack.api)
    running_listener_images = {
        APP_SERVICE: _container(stack, APP_SERVICE, "{{.Image}}"),
        REPLICA_SERVICE: _container(stack, REPLICA_SERVICE, "{{.Image}}"),
        MACHINE_SERVICE: _container(stack, MACHINE_SERVICE, "{{.Image}}"),
    }
    if set(running_listener_images.values()) != {expected_listener_image}:
        msg = "The public replicas and machine listener do not run the candidate image"
        raise RuntimeError(msg)
    for name, service in (("backend", APP_SERVICE), ("replica", REPLICA_SERVICE), ("policy", MACHINE_SERVICE)):
        pinned[f"{name}ImageDigest"] = expected_listener_image
        observed[f"{name}ImageDigest"] = running_listener_images[service]
    for service in ("kratos", "oathkeeper"):
        pinned[f"{service}ImageDigest"] = _image_id(services[service]["image"], stack.api)
        observed[f"{service}ImageDigest"] = _container(stack, service, "{{.Image}}")
        output = stack.compose("exec", "-T", service, service, "version", label=f"{service}-version")
        found = re.search(r"Version:\s+(\S+)", output)
        observed[f"{service}Version"] = found.group(1) if found else ""
    observed["socketioVersion"] = installed_socketio_version(stack)
    return {"pinned": pinned, "observed": observed}


OPERATIONS: dict[str, Callable[[Stack, dict[str, Any]], object]] = {
    "provision": lambda stack, _request: provision(stack),
    "provenance": lambda stack, _request: provenance(stack),
    "events": events,
    "deny": lambda stack, request: transition(stack, request, denied=True),
    "restore": lambda stack, request: transition(stack, request, denied=False),
    "wait_disconnect": wait_disconnect,
    "kratos_stop": lambda stack, _request: stack.stop_kratos(),
    "kratos_start": lambda stack, _request: stack.start_kratos(),
    "observe_denied": observe_denied,
}


def main() -> None:
    stack = Stack.load(Path(sys.argv[1]))
    request = json.load(sys.stdin)
    print(f"GATE_RESULT {json.dumps(OPERATIONS[request['operation']](stack, request))}")


if __name__ == "__main__":
    main()
