"""The evidence collector rejects evidence that does not prove what it claims.

Needs no Docker: a stub stack serves synthetic observation records, edge log
lines and committed policy snapshots to the collector the live gates use.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import ory_evidence
import pytest
from ory_evidence import (
    EVENT_NAME,
    MARKER_FIELD,
    REVISION_STAMP,
    SCENARIO_FILE,
    SERVER_DISCONNECT,
    _collect,
    _require_isolated,
    _Timeline,
    provenance,
    require_signed,
    require_socketio_version,
    transition,
    wait_disconnect,
)
from ory_stack import APP_SERVICE, Stack

ORG_A = "organization-a"
ORG_B = "organization-b"
ROOM = f"org:{ORG_A}"
REVISION = "api-pair-r1-run"
PAIR = 1
START_SECONDS = 100.0


class StubStack:
    """Answer the collector's compose and control calls from fixed data."""

    def __init__(
        self,
        workdir: Path,
        records: list[dict[str, Any]],
        *,
        snapshots: list[dict[str, object]] | None = None,
        edge: list[str] | None = None,
    ) -> None:
        self.workdir = workdir
        self.records = records
        self.snapshots = snapshots or [{"denied": True, "revision": PAIR}]
        self.edge = edge or []
        self.commands: list[str] = []
        self.committed: dict[str, object] = {}

    def compose(self, *arguments: str, label: str) -> str:
        if label == "edge-log":
            return "\n".join(self.edge)
        assert label == "observations"
        # Every synthetic record is served once, by the first replica's file.
        return "\n".join(json.dumps(item) for item in self.records) if arguments[2] == APP_SERVICE else ""

    def control(self, command: str, _payload: Mapping[str, object]) -> dict[str, object]:
        self.commands.append(command)
        if command == "transition":
            return self.committed
        assert command == "snapshot"
        return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]


def _record(kind: str, at: float, replica: str = "replica-a", **fields: object) -> dict[str, Any]:
    return {"kind": kind, "at": at, "replica": replica, **fields}


def _scenario(**extra: object) -> dict[str, Any]:
    return {
        "organizations": {"org-a": {"id": ORG_A}, "org-b": {"id": ORG_B}},
        "published": {},
        "events": {},
        "since": 0.0,
        "edge_lines": 0,
        **extra,
    }


def _stack(stub: StubStack, scenario: dict[str, Any]) -> Stack:
    (stub.workdir / SCENARIO_FILE).write_text(json.dumps(scenario), encoding="utf-8")
    return cast(Stack, stub)


def _denial(**extra: object) -> dict[str, Any]:
    denial = {
        "revision": REVISION,
        "pair": PAIR,
        "start": round(START_SECONDS * 1000),
        "uncertainty": 10,
        "sids": ["sid-1"],
        "alias": "invitee",
        "service": "api",
    }
    return _scenario(denial=denial | extra, subjects={"invitee": {}})


def _left(at: float = 101.0) -> dict[str, Any]:
    return _record("leave", at, sid="sid-1", room=ROOM)


def _closed(at: float = 101.0, reason: str = SERVER_DISCONNECT) -> dict[str, Any]:
    return _record("disconnect", at, sid="sid-1", reason=reason)


def _evicting(reason: str = "policy_changed", sid: str = "sid-1", at: float = 101.0) -> dict[str, Any]:
    return _record("eviction", at, sid=sid, reason=reason)


def _wait(
    tmp_path: Path,
    records: list[dict[str, Any]],
    scenario: dict[str, Any],
    *,
    snapshots: list[dict[str, object]] | None = None,
) -> dict[str, Any]:
    stack = _stack(StubStack(tmp_path, records, snapshots=snapshots), scenario)
    return wait_disconnect(stack, {"revision": REVISION, "timeoutMilliseconds": 0})


def test_a_server_eviction_with_room_removal_is_accepted(tmp_path: Path) -> None:
    result = _wait(tmp_path, [_evicting(), _left(), _closed()], _denial())

    assert (result["elapsedMilliseconds"], result["serverInitiated"]) == (1000, True)


@pytest.mark.parametrize(
    "records",
    [
        [_closed()],
        [_left()],
        [_left(), _closed(reason="client disconnect")],
        [_left(99.0), _closed(99.0)],
    ],
    ids=["no-room-removal", "no-termination", "client-disconnect", "before-the-commit"],
)
def test_incomplete_termination_evidence_is_refused(tmp_path: Path, records: list[dict[str, Any]]) -> None:
    with pytest.raises(RuntimeError, match="not disconnected in time"):
        _wait(tmp_path, records, _denial())


@pytest.mark.parametrize(
    "evictions",
    [
        [_evicting("authority_unavailable")],
        [_evicting("renewal_expired")],
        [_evicting("renewal_expired"), _evicting()],
        [_evicting(at=99.0)],
        [],
    ],
    ids=["authority-unavailable", "renewal-expired", "mixed", "before-the-commit", "unrecorded"],
)
def test_an_eviction_that_did_not_read_the_revocation_is_refused(
    tmp_path: Path, evictions: list[dict[str, Any]]
) -> None:
    with pytest.raises(RuntimeError, match="not evicted for the policy change"):
        _wait(tmp_path, [*evictions, _left(), _closed()], _denial())


def _evicted(sid: str, replica: str, at: float) -> list[dict[str, Any]]:
    return [
        _record("eviction", at, replica, sid=sid, reason="policy_changed"),
        _record("leave", at, replica, sid=sid, room=ROOM),
        _record("disconnect", at, replica, sid=sid, reason=SERVER_DISCONNECT),
    ]


def test_a_socket_that_one_replica_keeps_is_refused(tmp_path: Path) -> None:
    records = _evicted("sid-1", "replica-a", 101.0)

    with pytest.raises(RuntimeError, match="not disconnected in time"):
        _wait(tmp_path, records, _denial(sids=["sid-1", "sid-2"]))


def test_the_slower_replica_sets_the_eviction_deadline(tmp_path: Path) -> None:
    records = _evicted("sid-1", "replica-a", 101.0) + _evicted("sid-2", "replica-b", 161.0)

    with pytest.raises(RuntimeError, match="deadline was exceeded"):
        _wait(tmp_path, records, _denial(sids=["sid-1", "sid-2"]))


def test_an_eviction_with_no_admitted_socket_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="No admitted socket"):
        _wait(tmp_path, [_left(), _closed()], _denial(sids=[]))


def test_a_deadline_exceeded_only_through_uncertainty_is_refused(tmp_path: Path) -> None:
    records = [_evicting(at=159.995), _left(159.995), _closed(159.995)]

    with pytest.raises(RuntimeError, match="deadline was exceeded"):
        _wait(tmp_path, records, _denial())


@pytest.mark.parametrize(
    "snapshots",
    [
        [{"denied": False, "revision": PAIR + 1}],
        [{"denied": True, "revision": PAIR + 2}],
        [{"denied": True, "revision": PAIR - 1}],
        # The pair was right when the wait began and moved while it ran.
        [{"denied": True, "revision": PAIR}, {"denied": False, "revision": PAIR + 1}],
    ],
    ids=["restored", "revoked-again", "unchanged-revision", "moved-during-the-wait"],
)
def test_a_pair_that_no_longer_matches_the_commit_is_refused(
    tmp_path: Path, snapshots: list[dict[str, object]]
) -> None:
    with pytest.raises(RuntimeError, match="committed denial changed"):
        _wait(tmp_path, [_evicting(), _left(), _closed()], _denial(), snapshots=snapshots)


def test_a_revision_from_another_run_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="Only the active committed denial"):
        _wait(tmp_path, [_left(), _closed()], _denial(revision="api-pair-r1-another-run"))


def test_only_sockets_closed_before_the_commit_bracket_are_left_out_of_a_denial(tmp_path: Path) -> None:
    records = [
        _record("connect", 50.0, sid=sid, subject="identity", organization=ORG_A, accepted=True)
        for sid in ("closed-before", "evicted-by-the-denial")
    ]
    records.append(_record("disconnect", 100.9, sid="closed-before", reason="client disconnect"))
    # Recorded after the bracket opened and before the collector read it back.
    records.append(_record("disconnect", 101.05, sid="evicted-by-the-denial", reason=SERVER_DISCONNECT))
    stub = StubStack(tmp_path, records)
    stub.committed = _committed(revision=PAIR)
    scenario = _scenario(run="run", subjects={"invitee": {"identity_id": "identity"}})

    transition(_stack(stub, scenario), {"subjectAlias": "invitee", "serviceAlias": "api"}, denied=True)

    saved = json.loads((tmp_path / SCENARIO_FILE).read_text(encoding="utf-8"))
    assert saved["denial"]["sids"] == ["evicted-by-the-denial"]


def _restore(stub: StubStack, subject: str = "invitee") -> dict[str, Any]:
    denial = _denial(subject_revision=1, service_revision=1)
    denial["run"] = "run"
    denial["subjects"]["other"] = {}
    return transition(_stack(stub, denial), {"subjectAlias": subject, "serviceAlias": "api"}, denied=False)


def _committed(**extra: object) -> dict[str, object]:
    commit: dict[str, object] = {"started": 101.0, "finished": 101.1, "revision": PAIR + 1}
    return commit | {"subject_revision": 1, "service_revision": 1} | extra


def test_the_owned_denial_is_restored(tmp_path: Path) -> None:
    stub = StubStack(tmp_path, [])
    stub.committed = _committed()

    assert _restore(stub)["revision"].startswith(f"api-pair-r{PAIR + 1}-")
    assert stub.commands == ["snapshot", "transition"]


@pytest.mark.parametrize(
    "snapshot",
    [{"denied": False, "revision": PAIR + 1}, {"denied": True, "revision": PAIR + 2}],
    ids=["already-restored", "revoked-again"],
)
def test_a_moved_pair_is_never_restored_over(tmp_path: Path, snapshot: dict[str, object]) -> None:
    stub = StubStack(tmp_path, [], snapshots=[snapshot])

    with pytest.raises(RuntimeError, match="committed denial changed"):
        _restore(stub)
    assert "transition" not in stub.commands


def test_a_restore_of_another_pair_is_refused_before_it_commits(tmp_path: Path) -> None:
    stub = StubStack(tmp_path, [])

    with pytest.raises(RuntimeError, match="Only the denied pair"):
        _restore(stub, subject="other")
    assert "transition" not in stub.commands


@pytest.mark.parametrize(
    "moved",
    [{"revision": PAIR + 3}, {"subject_revision": 2}, {"service_revision": 2}],
    ids=["pair", "subject", "service"],
)
def test_a_restore_that_lands_on_moved_revisions_is_refused(tmp_path: Path, moved: dict[str, object]) -> None:
    stub = StubStack(tmp_path, [])
    stub.committed = _committed(**moved)

    with pytest.raises(RuntimeError, match="did not commit the next revision"):
        _restore(stub)


def _session(**extra: object) -> dict[str, object]:
    session: dict[str, object] = {"subject": "subject", "issuer": "issuer", "user_id": "user", "org_id": ORG_A}
    return session | extra


def _connect(**extra: object) -> dict[str, Any]:
    fields: dict[str, object] = {
        "sid": "sid-1",
        "subject": "subject",
        "issuer": "issuer",
        "organization": ORG_A,
        "accepted": True,
    }
    fields["session"] = _session(org_id=extra.get("organization", ORG_A))
    return _record("connect", 10.0) | fields | extra


def _admitted_scenario(**extra: object) -> dict[str, Any]:
    return _scenario(users={"subject": "user"}, **extra)


def _admission(records: list[dict[str, Any]]) -> dict[str, Any]:
    events = _Timeline(records, _admitted_scenario()).events()
    return next(event for event in events.values() if event["connectionAlias"] != "none")


def _upgrade(at: float = 9.0, replica: str = "replica-a") -> dict[str, Any]:
    return _record("upgrade", at, replica, subject="subject")


def _entered(room: str = ROOM, sid: str = "sid-1") -> dict[str, Any]:
    return _record("enter", 10.0, sid=sid, room=room)


def test_an_admission_is_joined_from_its_own_records() -> None:
    event = _admission([_upgrade(), _entered(), _connect()])

    assert (event["namespaceOutcome"], event["upgradeStatus"], event["admittedOrganizationId"]) == (
        "admitted",
        101,
        ORG_A,
    )


@pytest.mark.parametrize(
    "room_records",
    [[], [_entered(room=f"org:{ORG_B}")], [_entered(sid="sid-2")]],
    ids=["missing", "other-organization", "other-socket"],
)
def test_an_admission_without_its_room_is_not_admitted(room_records: list[dict[str, Any]]) -> None:
    event = _admission([_upgrade(), *room_records, _connect()])

    assert (event["namespaceOutcome"], event["admittedOrganizationId"]) == ("denied", None)


@pytest.mark.parametrize(
    "upgrade",
    [_upgrade(replica="replica-b"), _upgrade(at=11.0), _record("upgrade", 9.0, subject="someone-else")],
    ids=["other-replica", "out-of-order", "other-subject"],
)
def test_an_upgrade_that_is_not_this_connections_is_not_joined(upgrade: dict[str, Any]) -> None:
    assert _admission([upgrade, _entered(), _connect()])["upgradeStatus"] is None


@pytest.mark.parametrize(
    "session",
    [
        _session(subject="someone-else"),
        _session(issuer="another-issuer"),
        _session(user_id="another-user"),
        _session(org_id=ORG_B),
        {},
        None,
    ],
    ids=["subject", "issuer", "application-user", "organization", "empty", "unread"],
)
def test_an_admission_whose_saved_session_disagrees_is_refused(session: dict[str, object] | None) -> None:
    with pytest.raises(RuntimeError, match="saved session"):
        _admission([_upgrade(), _entered(), _connect(session=session)])


def test_an_admission_of_an_unprovisioned_identity_is_refused() -> None:
    with pytest.raises(RuntimeError, match="saved session"):
        _Timeline([_entered(), _connect()], _scenario(users={})).events()


def test_a_refused_connection_needs_no_saved_session() -> None:
    event = _admission([_upgrade(), _connect(accepted=False, session=None)])

    assert (event["namespaceOutcome"], event["admittedOrganizationId"]) == ("denied", None)


def test_a_duplicated_observation_yields_one_event() -> None:
    assert len(_Timeline([_connect(), _connect()], _admitted_scenario()).events()) == 1


def _delivery(sid: str, marker: str) -> dict[str, Any]:
    return _record("delivery", 11.0, sid=sid, event=EVENT_NAME, payload={MARKER_FIELD: marker})


def test_an_event_delivered_outside_its_organization_is_refused() -> None:
    scenario = _scenario(published={"marker": "marker", "organization:marker": ORG_A})
    inside = [_connect(), _delivery("sid-1", "marker")]
    _require_isolated(inside, scenario)

    outside = [_connect(sid="sid-2", organization=ORG_B), _delivery("sid-2", "marker")]
    with pytest.raises(RuntimeError, match="crossed organizations"):
        _require_isolated(outside, scenario)


# Captured from the pinned edge in a running stack; each request carried a query the line must not show.
CAPTURED = {
    "http1": "172.24.0.1:42640 [28/Dec/2026:04:36:41.986] browser_https~ oathkeeper/oathkeeper "
    '0/0/1/2/3 401 223 - - ---- 1/1/0/0/0 0/0 "GET /api/users HTTP/1.1"',
    "http2": "172.24.0.1:42644 [28/Dec/2026:04:36:42.008] browser_https~ oathkeeper/oathkeeper "
    '1/0/0/1/2 401 223 - - ---- 1/1/0/0/0 0/0 "GET /api/users HTTP/2.0"',
}


@pytest.mark.parametrize("line", CAPTURED.values(), ids=CAPTURED)
def test_a_refusal_the_edge_logged_is_signed_out_evidence(tmp_path: Path, line: str) -> None:
    events = _collect(_stack(StubStack(tmp_path, [], edge=[line]), _scenario()))

    assert [(event["policyDecisionClass"], event["httpStatus"]) for event in events] == [("signed_out", 401)]


def test_earlier_tests_on_the_same_stack_are_not_this_runs_evidence(tmp_path: Path) -> None:
    refused = '0/0/0/1/1 401 120 - - ---- 1/1/0/0/0 0/0 "GET /api/organizations HTTP/1.1"'
    earlier = _record("policy", 1.0, subject="subject", service="api", status=403)
    stub = StubStack(tmp_path, [earlier], edge=[refused])

    assert _collect(_stack(stub, _scenario(since=5.0, edge_lines=1))) == []
    assert {event["policyDecisionClass"] for event in _collect(_stack(stub, _scenario()))} == {
        "service_denied",
        "signed_out",
    }


def _signing(**extra: object) -> dict[str, Any]:
    fields: dict[str, object] = {
        "alg": "RS256",
        "kid": "key",
        "iss": "issuer",
        "aud": ["api"],
        "outcome": "verified",
        "subject": "subject",
        "subject_matches": True,
        "session_credential": False,
    }
    return _record("signing", 1.0) | fields | extra


def test_signing_evidence_is_reported_without_the_subject() -> None:
    assert require_signed([_signing(), _signing()]) == [
        {"alg": "RS256", "aud": ["api"], "iss": "issuer", "kid": "key", "outcome": "verified"}
    ]


@pytest.mark.parametrize(
    "bad",
    [{"outcome": "DecodeError"}, {"subject_matches": False}, {"session_credential": True}],
    ids=["unverified", "mismatched-subject", "raw-session"],
)
def test_an_unverified_or_raw_upstream_credential_is_refused(bad: dict[str, object]) -> None:
    with pytest.raises(RuntimeError, match="unverified or raw credential"):
        require_signed([_signing(), _signing(**bad)])


@pytest.mark.parametrize("version", ["5.16.9", "5.18.0", "6.0.0", ""])
def test_a_socketio_version_outside_the_cap_is_refused(version: str) -> None:
    with pytest.raises(RuntimeError, match="outside the retained cap"):
        require_socketio_version(version)


@pytest.mark.parametrize(
    "served",
    [b"b" * 40, b"<!doctype html><title>gate</title>"],
    ids=["another-revision", "unstamped-build"],
)
def test_a_frontend_served_from_another_revision_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: bytes
) -> None:
    build = {"files": [REVISION_STAMP], "pinned": {"frontendSourceRevision": "a" * 40}, "installed": {}}
    (tmp_path / "ui-build.json").write_text(json.dumps(build), encoding="utf-8")
    monkeypatch.setattr(ory_evidence, "_served", lambda _stack, _name: served)

    with pytest.raises(RuntimeError, match="not built from the candidate revision"):
        provenance(_stack(StubStack(tmp_path, []), _scenario()))
