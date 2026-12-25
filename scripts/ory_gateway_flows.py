#!/usr/bin/env python3
"""Drive the invitation and service-policy lifecycle through the pinned Ory stack."""

from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import cast
from uuid import uuid4

import httpx
from ory_flows import (
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_UNAUTHORIZED,
    KRATOS_PUBLIC,
    MAIL_DELIVERY_SECONDS,
    MAILPIT_API,
    OATHKEEPER_PROXY,
    _operator,
    _session_cookie,
    action_url,
    api_client,
    browser_flow,
    fail,
    flow_id_from_location,
    json_response,
    load_json,
    login,
    object_value,
    password,
    submit_flow,
)

REPORTS_API = "http://reports:9000"
SOCKET_HANDSHAKE = "/ws/socket.io/?EIO=4&transport=polling"
SOCKET_UPGRADE = "/ws/socket.io/?EIO=4&transport=websocket"
HTTP_LOCATION_CHANGE = 422
# Long enough to redeem, set a password and verify before the invitation lapses.
SHORT_INVITATION_SECONDS = 25


@dataclass(frozen=True)
class Invitation:
    email: str
    subject_id: str
    identity_id: str
    recovery_link: str
    recovery_code: str


def invitee_email(prefix: str) -> str:
    # Outside the run prefix, so the registration identity inventory stays unchanged.
    return f"invitee-{prefix}@example.com"


def _text(result: dict[str, object], key: str) -> str:
    value = result.get(key)
    if not isinstance(value, str) or not value:
        fail(f"Operator result omitted {key}")
    return value


def _invite(email: str, *extra: str) -> Invitation:
    result = _operator("invite", email, *extra)
    return Invitation(
        email,
        _text(result, "subject_id"),
        _text(result, "identity_id"),
        _text(result, "recovery_link"),
        _text(result, "recovery_code"),
    )


def _database(query: str, parameters: tuple[str, ...]) -> list[tuple[object, ...]]:
    psycopg = import_module("psycopg")
    database_url = os.environ["ORY_OPERATOR_DATABASE_URL"].replace("+psycopg", "")
    with psycopg.connect(database_url) as connection:
        cursor = connection.execute(query, parameters)
        return cast(list[tuple[object, ...]], cursor.fetchall() if cursor.description else [])


def _require_configured_page(location: str, flow_name: str) -> None:
    """Delivered and redirected links must stay on the configured UI page for the flow."""
    node: object = load_json("/etc/ory-config/kratos.json", "Kratos config")
    for key in ("selfservice", "flows", flow_name):
        node = object_value(node, "Kratos config").get(key)
    ui_url = object_value(node, "Kratos flow config").get("ui_url")
    if not isinstance(ui_url, str) or location.split("?", 1)[0] != ui_url:
        fail(f"The {flow_name} link does not point at the configured UI page")


def _redeem(browser: httpx.Client, recovery_link: str, recovery_code: str) -> bool:
    """Redeem an operator-delivered code; report whether it produced a session."""
    _require_configured_page(recovery_link, "recovery")
    flow_id = flow_id_from_location(recovery_link)
    response = browser.get("/self-service/recovery/flows", params={"id": flow_id})
    if response.status_code != HTTP_OK:
        return False
    flow = object_value(json_response(response, "recovery flow"), "recovery flow")
    # An admin-created recovery flow carries no CSRF node.
    submitted = browser.post(
        action_url(flow),
        data={"method": "code", "code": recovery_code},
        headers={"accept": "application/json"},
    )
    if submitted.status_code != HTTP_LOCATION_CHANGE:
        return False
    redirect = object_value(json_response(submitted, "recovery result"), "recovery result")
    settings_url = redirect.get("redirect_browser_to")
    if not isinstance(settings_url, str):
        fail("Kratos recovery did not continue to the settings flow")
    _require_configured_page(settings_url, "settings")
    browser.headers["X-Harness-Settings-Flow"] = flow_id_from_location(settings_url)
    return browser.get("/sessions/whoami").status_code == HTTP_OK


def _set_password(browser: httpx.Client, value: str) -> None:
    flow_id = browser.headers.pop("X-Harness-Settings-Flow")
    response = browser.get("/self-service/settings/flows", params={"id": flow_id})
    flow = object_value(json_response(response, "settings flow"), "settings flow")
    if submit_flow(browser, flow, {"method": "password", "password": value}).status_code != HTTP_OK:
        fail("Kratos refused the invitee's password")


def _accept_invitation(invitation: Invitation, value: str) -> str:
    """Redeem the code, set a password and return the invitee's session cookie."""
    with api_client(KRATOS_PUBLIC) as browser:
        if not _redeem(browser, invitation.recovery_link, invitation.recovery_code):
            fail("The delivered recovery code did not produce a session")
        _set_password(browser, value)
        cookie = _session_cookie(browser)
    with api_client(KRATOS_PUBLIC) as other:
        if _redeem(other, invitation.recovery_link, invitation.recovery_code):
            fail("A redeemed recovery code was accepted again from another cookie jar")
    return cookie


def _mailed_code(email: str, flow_id: str) -> str:
    deadline = time.monotonic() + MAIL_DELIVERY_SECONDS
    with api_client(MAILPIT_API) as mailpit:
        while time.monotonic() < deadline:
            found = mailpit.get("/api/v1/search", params={"query": f"to:{email}"}).json()
            for summary in found.get("messages") or []:
                body = str(mailpit.get(f"/api/v1/message/{summary['ID']}").json().get("Text", ""))
                if f"flow={flow_id}" in body and "code=" in body:
                    return body.split("code=", 1)[1].split("&", 1)[0]
            time.sleep(1)
    message = "Mailpit did not receive the verification code"
    raise SystemExit(message)


def _verify_email(email: str) -> None:
    with api_client(KRATOS_PUBLIC) as browser:
        _response, flow = browser_flow(browser, "verification")
        flow_id = flow.get("id")
        if not isinstance(flow_id, str):
            fail("Kratos verification flow omitted its ID")
        sent = submit_flow(browser, flow, {"method": "code", "email": email})
        if sent.status_code != HTTP_OK:
            fail("Kratos did not send the verification code")
        flow = object_value(json_response(sent, "verification flow"), "verification flow")
        done = submit_flow(browser, flow, {"method": "code", "code": _mailed_code(email, flow_id)})
        state = object_value(json_response(done, "verification result"), "verification result").get("state")
        if done.status_code != HTTP_OK or state != "passed_challenge":
            fail("Kratos did not verify the invitee's address")


def _receipts() -> int:
    with api_client(REPORTS_API) as reports:
        return int(reports.get("/receipts").json()["receipts"])


def _expect(cookie: str, path: str, expected: int, label: str, extra: dict[str, str] | None = None) -> None:
    headers = {"Cookie": f"ory_kratos_session={cookie}", **(extra or {})}
    with api_client(OATHKEEPER_PROXY) as gateway:
        status = gateway.get(path, headers=headers).status_code
    if status != expected:
        fail(f"{label}: GET {path} returned {status}, expected {expected}")


def _expect_reports(cookie: str, expected: int, label: str) -> None:
    """A second upstream receives exactly the requests its own service admits."""
    before = _receipts()
    _expect(cookie, "/reports", expected, label)
    if _receipts() - before != (1 if expected == HTTP_OK else 0):
        fail(f"{label}: the second upstream receipt count did not match the decision")


def _expect_api_denied(cookie: str, label: str) -> None:
    _expect(cookie, "/users", HTTP_FORBIDDEN, label)
    _expect(cookie, SOCKET_HANDSHAKE, HTTP_FORBIDDEN, f"{label} polling handshake")
    upgrade = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13"}
    upgrade["Sec-WebSocket-Key"] = "dGhlIHNhbXBsZSBub25jZQ=="
    _expect(cookie, SOCKET_UPGRADE, HTTP_FORBIDDEN, f"{label} upgrade", upgrade)
    forged = {"X-Service-ID": "reports", "X-User-Role": "member", "X-Selected-Org": str(uuid4())}
    _expect(cookie, "/users", HTTP_FORBIDDEN, f"{label} with forged selectors", forged)


def _refuse_shared_application_login() -> None:
    operator_url = os.environ["ORY_OPERATOR_DATABASE_URL"]
    os.environ["ORY_OPERATOR_DATABASE_URL"] = os.environ["DATABASE_URL"]
    try:
        _operator("enroll", "reports", refusal="gateway operator operation failed")
    finally:
        os.environ["ORY_OPERATOR_DATABASE_URL"] = operator_url
    if _database("SELECT 1 FROM gateway_service WHERE service_id = %s", ("reports",)):
        fail("The shared application login enrolled a service")


def _invite_and_activate(prefix: str, run_password: str) -> tuple[Invitation, str]:
    invitation = _invite(invitee_email(prefix))
    cookie = _accept_invitation(invitation, run_password)
    _expect(cookie, "/users", HTTP_FORBIDDEN, "pending invitee")
    _expect_reports(cookie, HTTP_FORBIDDEN, "pending invitee")
    _operator("reinvite", invitation.subject_id, refusal="retry after")
    _operator("activate", invitation.subject_id, refusal="active, verified and password-enabled")
    _expect(cookie, "/users", HTTP_FORBIDDEN, "unverified invitee")
    _verify_email(invitation.email)
    _expect(cookie, "/users", HTTP_FORBIDDEN, "verified but inactive invitee")
    _operator("activate", invitation.subject_id)
    # No registration hook ran: only the explicit mapping may create an application user.
    if _database("SELECT 1 FROM app_user WHERE email = %s", (invitation.email,)):
        fail("Invitation or activation created an application user")
    _operator("map-user", invitation.subject_id)
    _expect(cookie, "/users", HTTP_OK, "activated invitee")
    _expect(cookie, SOCKET_HANDSHAKE, HTTP_OK, "activated invitee handshake")
    return invitation, cookie


def _exercise_service_denies(invitation: Invitation, cookie: str) -> None:
    _expect_reports(cookie, HTTP_OK, "second service")
    _operator("revoke", "api", invitation.subject_id)
    _expect_api_denied(cookie, "revoked api")
    _expect_reports(cookie, HTTP_OK, "second service despite the api deny")
    _operator("restore", "api", invitation.subject_id)
    _expect(cookie, "/users", HTTP_OK, "restored api")
    _expect(cookie, SOCKET_HANDSHAKE, HTTP_OK, "restored api handshake")
    _operator("revoke", "reports", invitation.subject_id)
    _expect_reports(cookie, HTTP_FORBIDDEN, "revoked second service")
    _expect(cookie, "/users", HTTP_OK, "api despite the second-service deny")


def _exercise_recovery(invitation: Invitation, cookie: str, run_password: str) -> None:
    _operator("recover", invitation.subject_id, refusal="retry after")
    _expect(cookie, "/users", HTTP_OK, "refused recovery")
    # The harness cannot wait out the hour, so it moves the recorded bound instead.
    expire_codes = (
        "UPDATE gateway_remote_intent SET reconciliation_metadata = jsonb_set("
        "reconciliation_metadata::jsonb, '{code_redeemable_until}', '\"2000-01-01T00:00:00+00:00\"')::json "
        "WHERE subject_id = %s AND reconciliation_metadata::jsonb ? 'code_redeemable_until'"
    )
    _database(expire_codes, (invitation.subject_id,))
    _operator("recover", invitation.subject_id)
    # No login in between, so this recovery finds no session to revoke.
    _database(expire_codes, (invitation.subject_id,))
    result = _operator("recover", invitation.subject_id)
    with api_client(KRATOS_PUBLIC) as stale:
        stale.cookies.set("ory_kratos_session", cookie)
        if stale.get("/sessions/whoami").status_code != HTTP_UNAUTHORIZED:
            fail("Recovery left an earlier session alive")
    _expect(cookie, "/users", HTTP_UNAUTHORIZED, "session revoked by recovery")
    with api_client(KRATOS_PUBLIC) as browser:
        if not _redeem(browser, _text(result, "recovery_link"), _text(result, "recovery_code")):
            fail("The recovery code did not produce a session")
        recovering_cookie = _session_cookie(browser)
        _expect(recovering_cookie, "/users", HTTP_FORBIDDEN, "recovered but not yet reactivated")
    _operator("reactivate", invitation.subject_id)
    _expect(recovering_cookie, "/users", HTTP_UNAUTHORIZED, "session opened before reactivation")
    with api_client(KRATOS_PUBLIC) as browser:
        login(browser, invitation.email, run_password)
        _expect(_session_cookie(browser), "/users", HTTP_OK, "reactivated account")


def _exercise_expiry(prefix: str, run_password: str) -> None:
    expires_at = datetime.now(UTC) + timedelta(seconds=SHORT_INVITATION_SECONDS)
    invitation = _invite(f"expiring-{prefix}@example.com", "--expires-at", expires_at.isoformat())
    cookie = _accept_invitation(invitation, run_password)
    _verify_email(invitation.email)
    time.sleep(max(0.0, (expires_at - datetime.now(UTC)).total_seconds()) + 1)
    _operator("activate", invitation.subject_id, refusal="invitation is expired")
    _expect(cookie, "/users", HTTP_FORBIDDEN, "expired invitation")


def lifecycle(prefix: str) -> None:
    run_password = password()
    _refuse_shared_application_login()
    _operator("enroll", "api")
    _operator("enroll", "reports")
    invitation, cookie = _invite_and_activate(prefix, run_password)
    _exercise_service_denies(invitation, cookie)
    _exercise_recovery(invitation, cookie, run_password)
    _exercise_expiry(prefix, run_password)
    print(json.dumps({"invitation": "activated", "second_service": "isolated", "recovery": "revoked-sessions"}))


def admitted(prefix: str) -> None:
    """Check the api decision for the activated invitee against ORY_EXPECTED_STATUS.

    The second service keeps its deny. While the policy store is out of reach the
    gateway answers 500 for every protected service and forwards nothing.
    """
    expected = int(os.environ["ORY_EXPECTED_STATUS"])
    with api_client(KRATOS_PUBLIC) as browser:
        login(browser, invitee_email(prefix), password())
        cookie = _session_cookie(browser)
    _expect(cookie, "/users", expected, "activated invitee")
    reports = HTTP_FORBIDDEN if expected == HTTP_OK else expected
    _expect_reports(cookie, reports, "second service")
    print(json.dumps({"api": expected, "reports": reports}))


MODES = {"lifecycle": lifecycle, "admitted": admitted}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=tuple(MODES))
    args = parser.parse_args()
    prefix = os.environ.get("ORY_TEST_PREFIX", "")
    if not prefix:
        fail("A synthetic ORY_TEST_PREFIX is required")
    MODES[args.mode](prefix)


if __name__ == "__main__":
    main()
