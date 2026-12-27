#!/usr/bin/env python3
"""Exercise the private gateway-policy boundary in the pinned Ory stack."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from collections.abc import Mapping
from http import HTTPMethod, HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NoReturn, cast

import httpx

APP_API = "http://127.0.0.1:8000"
OATHKEEPER_API = "http://oathkeeper:4456"
OATHKEEPER_PROXY = "http://oathkeeper:4455"
POLICY_PATH = "/_admin/internal/check-service"
POLICY_HEADER = "X-Gateway-Policy"
API_SERVICE = "api"
HTTP_RULE_ID = "authenticated:api"
SOCKET_RULE_ID = "authenticated:api-socket"
RECEIPTS_PATH = "/receipts"
RECEIPTS_FIELD = "receipts"
DEFAULT_ROLE = "member"
POLICY_CALLER_VARIABLE = "GATEWAY_POLICY_TOKEN"
MALFORMED_RULE = "Oathkeeper policy rule entry was malformed"
RESPONDER_MODE = "responder"
SERVICE_ID_FIELD = "service_id"
SUBJECT_FIELD = "subject"
# Every request must match exactly one rule: Oathkeeper answers 500 when two match.
PROXY_ROUTES = (
    (HTTPMethod.GET, "/health", HTTPStatus.OK),
    (HTTPMethod.GET, "/ping", HTTPStatus.OK),
    (HTTPMethod.GET, "/openapi.json", HTTPStatus.OK),
    (HTTPMethod.GET, POLICY_PATH, HTTPStatus.FORBIDDEN),
    (HTTPMethod.POST, POLICY_PATH, HTTPStatus.FORBIDDEN),
    (HTTPMethod.GET, "/metrics", HTTPStatus.FORBIDDEN),
    (HTTPMethod.GET, "/metrics/", HTTPStatus.FORBIDDEN),
    (HTTPMethod.GET, "/users", HTTPStatus.UNAUTHORIZED),
    (HTTPMethod.GET, "/healthz-extra", HTTPStatus.UNAUTHORIZED),
    (HTTPMethod.GET, "/ws/socket.io/?EIO=4&transport=polling", HTTPStatus.UNAUTHORIZED),
)
SUBJECT_ID = "00000000-0000-4000-8000-000000000157"


def fail(message: str) -> NoReturn:
    raise SystemExit(message)


def _policy_rule_payload(rule: object) -> tuple[str, str] | None:
    if not isinstance(rule, Mapping):
        fail(MALFORMED_RULE)
    rule_data = cast(Mapping[str, object], rule)
    rule_id_value = rule_data.get("id")
    if not isinstance(rule_id_value, str):
        fail(MALFORMED_RULE)
    rule_id: str = rule_id_value
    if rule_id not in {HTTP_RULE_ID, SOCKET_RULE_ID}:
        return None
    authorizer = rule_data.get("authorizer")
    config = authorizer.get("config") if isinstance(authorizer, Mapping) else None
    rule_payload = config.get("payload") if isinstance(config, Mapping) else None
    if not isinstance(rule_payload, str):
        fail("Oathkeeper policy rule omitted its remote payload")
    return rule_id, rule_payload


def _loaded_policy_payloads() -> list[tuple[str, str]]:
    with httpx.Client(base_url=OATHKEEPER_API, timeout=5.0) as client:
        response = client.get("/rules")
    if response.status_code != HTTPStatus.OK:
        fail("Oathkeeper policy rule inventory was unavailable")
    payload: object = response.json()
    if not isinstance(payload, list):
        fail("Oathkeeper policy rule inventory was malformed")
    result = [parsed for rule in cast(list[object], payload) if (parsed := _policy_rule_payload(rule)) is not None]
    if {rule_id for rule_id, _payload in result} != {HTTP_RULE_ID, SOCKET_RULE_ID}:
        fail("Oathkeeper policy rule inventory is incomplete")
    if any(".Subject" not in payload or '"service_id": "api"' not in payload for _, payload in result):
        fail("Oathkeeper policy rules must bind verified subject to literal api service")
    if result[0][1] != result[1][1]:
        fail("HTTP and Socket.IO policy rules must use the same fixed payload")
    return result


def verify_proxy_routes() -> None:
    """Send anonymous requests through the proxy and require one rule for each."""
    with httpx.Client(base_url=OATHKEEPER_PROXY, timeout=5.0) as client:
        for method, path, expected in PROXY_ROUTES:
            status_code = client.request(method, path).status_code
            if status_code != expected:
                fail(f"Gateway {method} {path} returned {status_code}, expected {expected.value}")


def verify_policy_contract() -> None:
    token = os.environ.get(POLICY_CALLER_VARIABLE, "")
    if not token:
        fail("Gateway policy token is unavailable to the policy host")
    rules = _loaded_policy_payloads()
    body = {SUBJECT_FIELD: SUBJECT_ID, SERVICE_ID_FIELD: API_SERVICE}
    with httpx.Client(base_url=APP_API, timeout=5.0) as client:
        missing_header = client.post(POLICY_PATH, json=body)
        duplicate_header = client.post(
            POLICY_PATH,
            json=body,
            headers=[(POLICY_HEADER, token), (POLICY_HEADER, token)],
        )
        spoofed_identity = client.post(
            POLICY_PATH,
            json=body,
            headers={
                POLICY_HEADER: token,
                "X-User-ID": SUBJECT_ID,
                "X-User-Role": DEFAULT_ROLE,
                "X-Service-ID": API_SERVICE,
            },
        )
        forged_selector = client.post(
            POLICY_PATH,
            json={**body, "role": DEFAULT_ROLE},
            headers={POLICY_HEADER: token},
        )
    if missing_header.status_code != HTTPStatus.FORBIDDEN or duplicate_header.status_code != HTTPStatus.FORBIDDEN:
        fail("Private policy route accepted a missing or duplicate caller credential")
    if spoofed_identity.status_code != HTTPStatus.FORBIDDEN:
        fail("Client identity headers changed a missing-policy denial")
    if forged_selector.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
        fail("Private policy route accepted a client-selected role")
    responses = (missing_header, duplicate_header, spoofed_identity, forged_selector)
    if token in "".join(response.text for response in responses):
        fail("Private policy error response exposed the caller token")
    print(
        json.dumps(
            {
                "status": "policy-denied-by-default",
                "missing_header": missing_header.status_code,
                "duplicate_header": duplicate_header.status_code,
                "spoofed_identity": spoofed_identity.status_code,
                "forged_selector": forged_selector.status_code,
                "loaded_policy_rules": [rule_id for rule_id, _payload in rules],
            },
            sort_keys=True,
        )
    )


class _ReceiptHandler(BaseHTTPRequestHandler):
    """A second protected upstream with no database or Ory access of its own."""

    received = 0
    lock = threading.Lock()

    def do_GET(self) -> None:
        with self.lock:
            proxied = self.path != RECEIPTS_PATH
            if proxied:
                _ReceiptHandler.received += 1
            response: dict[str, object] = {RECEIPTS_FIELD: _ReceiptHandler.received}
            if proxied:
                authorization_values = self.headers.get_all("Authorization") or []
                cookie_values = self.headers.get_all("Cookie") or []
                response.update(
                    {
                        "authorization_nonempty": any(authorization_values),
                        "cookie_nonempty": any(cookie_values),
                        "user_id_present": bool(self.headers.get("X-User-ID")),
                        "email_present": bool(self.headers.get("X-Email")),
                    }
                )
            body = json.dumps(response).encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return None


def serve_responder() -> None:
    # Bind the container's own address on the disposable Compose network.
    address = socket.gethostbyname(socket.gethostname())
    ThreadingHTTPServer((address, 9000), _ReceiptHandler).serve_forever()


def main() -> None:
    if sys.argv[1:] == [RESPONDER_MODE]:
        serve_responder()
    verify_proxy_routes()
    verify_policy_contract()


if __name__ == "__main__":
    main()
