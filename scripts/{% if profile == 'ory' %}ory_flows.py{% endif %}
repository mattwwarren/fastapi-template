#!/usr/bin/env python3
"""Exercise the generated Ory stack without writing credentials to disk."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPMethod
from http.cookiejar import CookieJar, DefaultCookiePolicy
from importlib import import_module
from typing import NoReturn, cast
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse
from urllib.request import Request as UrlRequest

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from jwt.algorithms import RSAAlgorithm
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

type JsonObject = dict[str, object]
HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NO_CONTENT = 204
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_INTERNAL_SERVER_ERROR = 500
HTTP_REDIRECTS = {302, 303, 307, 308}
MIN_TEST_PASSWORD_LENGTH = 16
EXPECTED_REGISTRATION_IDENTITIES = 3
EXPECTED_APPLICATION_MAPPINGS = 2
API_SERVICE = "api"
USERS_PATH = "/users"
ADMIN_IDENTITIES_PATH = "/admin/identities"
ACTIVE_STATE = "active"
EMAIL_FIELD = "email"
ID_FIELD = "id"
OPERATOR_URL_VARIABLE = "ORY_OPERATOR_DATABASE_URL"
DRIVER_SUFFIX = "+psycopg"
DRIVER_MODULE = "psycopg"
ALREADY_EXISTS_REFUSAL = "already exists"
INCOMPLETE_IDENTITY_REFUSAL = "active, verified and password-enabled"
INACTIVE_STATE = "inactive"
TRAITS_FIELD = "traits"
VALUE_FIELD = "value"
CONFIG_FIELD = "config"
IDENTIFIERS_FIELD = "identifiers"
REDACTED = "<redacted>"
POLICY_FIXTURE_LABEL = "Kratos policy fixture"
LEFTOVER_LABEL = "leftover identity"
PATCH_OP = "op"
PATCH_PATH = "path"
PATCH_REPLACE = "replace"
CREDENTIAL_KIND = "password"
COMPLETED_STATE = "completed"
POLICY_PATH = "/_admin/internal/check-service"
MALFORMED_IDENTITY = "Kratos identity response is malformed"


class OperatorCommand(StrEnum):
    """Operator CLI command names these checks run."""

    ENROLL = "enroll"
    REVOKE = "revoke"
    RESTORE = "restore"
    INVITE = "invite"
    ACTIVATE = "activate"
    REACTIVATE = "reactivate"
    RECOVER = "recover"
    REINVITE = "reinvite"
    ADOPT = "adopt"
    CANCEL = "cancel"
    MAP_USER = "map-user"


@dataclass(frozen=True)
class RegistrationContext:
    admin: httpx.Client
    prefix: str
    previous: list[JsonObject]


@dataclass(frozen=True)
class GatewayIdentity:
    identity_id: str
    email: str
    user_id: str
    organization_id: str
    name: str
    record: JsonObject


MAX_PORT = 65535
KRATOS_PUBLIC = f"https://ory-gateway.test:{os.environ.get('KRATOS_PORT', '8444')}"
KRATOS_ADMIN = "http://kratos:4434"
OATHKEEPER_API = "http://oathkeeper:4456"
OATHKEEPER_PROXY = "http://oathkeeper:4455"
APP_API = "http://127.0.0.1:8000"
RETURN_TO_FORBIDDEN = "self_service_flow_return_to_forbidden"
# Synthetic addresses use example.com: the app's EmailStr rejects the .invalid TLD.
MAILPIT_API = "http://mailpit:8025"
MAIL_DELIVERY_SECONDS = 30


def fail(message: str) -> NoReturn:
    raise SystemExit(message)


def observed_app() -> FastAPI:
    """Build the isolated registration app with non-sensitive upstream evidence."""
    # The package name differs per generated project, so it cannot be a literal import.
    project_slug = os.environ.get("PROJECT_SLUG")
    if not project_slug:
        fail("PROJECT_SLUG is required to build the observed application")
    create_app = cast(Callable[[], FastAPI], import_module(f"{project_slug}.main").create_app)
    application = create_app()

    @application.middleware("http")
    async def observe_gateway_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        raw_headers = request.scope.get("headers", [])
        user_ids = [value for name, value in raw_headers if name.lower() == b"x-user-id"]
        emails = [value for name, value in raw_headers if name.lower() == b"x-email"]
        # Public rules blank the header, so only a value counts as a credential.
        authorization = any(name.lower() == b"authorization" and value for name, value in raw_headers)
        response = await call_next(request)
        response.headers["X-Test-Observer-User-ID-Count"] = str(len(user_ids))
        response.headers["X-Test-Observer-User-ID-Blank"] = str(
            bool(user_ids) and all(not value for value in user_ids)
        ).lower()
        response.headers["X-Test-Observer-Email-Count"] = str(len(emails))
        response.headers["X-Test-Observer-Email-Blank"] = str(
            bool(emails) and all(not value for value in emails)
        ).lower()
        response.headers["X-Test-Observer-Bearer-Present"] = str(authorization).lower()
        return response

    return application


def object_value(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        fail(f"Expected {label} to be an object")
    return value


def json_response(response: httpx.Response, label: str) -> object:
    try:
        return response.json()
    except ValueError:
        fail(f"{label} returned non-JSON HTTP {response.status_code}")


def api_client(base_url: str) -> httpx.Client:
    verify: bool | str = "/etc/ory-config/ory-edge-ca.pem" if base_url == KRATOS_PUBLIC else True
    return httpx.Client(base_url=base_url, verify=verify, timeout=httpx.Timeout(8.0), follow_redirects=False)


def edge_client() -> httpx.Client:
    edge_port = os.environ.get("ORY_EDGE_PORT", "8443")
    if not edge_port.isdecimal() or not 1 <= int(edge_port) <= MAX_PORT:
        fail("The HTTPS edge port is invalid")
    return httpx.Client(
        base_url=f"https://ory-gateway.test:{edge_port}",
        verify="/etc/ory-config/ory-edge-ca.pem",
        timeout=httpx.Timeout(8.0),
        follow_redirects=False,
    )


def version(response: httpx.Response, service: str) -> str:
    if response.status_code != HTTP_OK:
        fail(f"{service} version check returned HTTP {response.status_code}")
    data = object_value(json_response(response, f"{service} version"), f"{service} version")
    value = data.get("version")
    if not isinstance(value, str):
        fail(f"{service} version response omitted version")
    return value


def load_json(path: str, label: str) -> object:
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except OSError, json.JSONDecodeError:
        fail(f"Unable to read validated {label} artifact")


type RuleSignature = tuple[
    str,
    str | None,
    str,
    tuple[str, ...],
    tuple[str, ...],
    str | None,
    tuple[str, ...],
    tuple[str, ...],
    str | None,
]


def handler_names(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        fail(f"{label} handlers are malformed")
    names: list[str] = []
    for raw_handler in value:
        handler = object_value(raw_handler, f"{label} handler")
        name = handler.get("handler")
        if not isinstance(name, str):
            fail(f"{label} handler has no string name")
        names.append(name)
    return tuple(names)


def _one_rule_signature(raw_rule: object, label: str) -> RuleSignature:
    rule = object_value(raw_rule, f"{label} rule")
    rule_id = rule.get(ID_FIELD)
    if not isinstance(rule_id, str):
        fail(f"{label} rule has no string ID")
    match = object_value(rule.get("match"), f"{label} rule match")
    match_url = match.get("url")
    methods = match.get("methods")
    if (
        not isinstance(match_url, str)
        or not isinstance(methods, list)
        or not all(isinstance(method, str) for method in methods)
    ):
        fail(f"{label} rule match is malformed")
    upstream_url = _rule_upstream_url(rule.get("upstream"), label)
    authorizer_map = object_value(rule.get("authorizer"), f"{label} authorizer")
    authorizer_name = authorizer_map.get("handler")
    if authorizer_name is not None and not isinstance(authorizer_name, str):
        fail(f"{label} rule authorizer is malformed")
    policy_payload = _rule_policy_payload(authorizer_map.get(CONFIG_FIELD), label)
    return (
        rule_id,
        upstream_url,
        match_url,
        tuple(methods),
        handler_names(rule.get("authenticators") or [], f"{label} authenticators"),
        authorizer_name,
        handler_names(rule.get("mutators") or [], f"{label} mutators"),
        handler_names(rule.get("errors") or [], f"{label} errors"),
        policy_payload,
    )


def _rule_upstream_url(value: object, label: str) -> str | None:
    if value is None:
        return None
    upstream = object_value(value, f"{label} rule upstream")
    raw_url = upstream.get("url")
    if not isinstance(raw_url, str):
        fail(f"{label} rule upstream URL is malformed")
    return raw_url or None


def _rule_policy_payload(value: object, label: str) -> str | None:
    if value is None:
        return None
    config = object_value(value, f"{label} rule authorizer config")
    raw_payload = config.get("payload")
    if raw_payload is None:
        return None
    if not isinstance(raw_payload, str):
        fail(f"{label} remote authorizer payload is malformed")
    return "\n".join(line.rstrip() for line in raw_payload.strip().splitlines())


def rule_signature(value: object, label: str) -> list[RuleSignature]:
    """Normalize routing and remote-policy payloads for live config comparison."""
    if not isinstance(value, list):
        fail(f"{label} rule inventory is not an array")
    return sorted(_one_rule_signature(rule, label) for rule in value)


def configured_origins(kratos_config: Mapping[str, object]) -> list[str]:
    serve = object_value(kratos_config.get("serve"), "Kratos serve config")
    public_config = object_value(serve.get("public"), "Kratos public config")
    cors = object_value(public_config.get("cors"), "Kratos CORS config")
    origins = cors.get("allowed_origins")
    if not isinstance(origins, list) or not origins or not all(isinstance(origin, str) for origin in origins):
        fail("Validated Kratos config omitted its explicit browser origins")
    return origins


def verify_cors_origins(client: httpx.Client, origins: list[str]) -> None:
    for origin in origins:
        response = client.options(
            "/self-service/login/browser",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        allowed = response.headers.get("access-control-allow-origin") == origin
        credentials = response.headers.get("access-control-allow-credentials") == "true"
        if response.status_code not in {HTTP_OK, HTTP_NO_CONTENT} or not allowed or not credentials:
            fail("Kratos rejected a configured credentialed browser origin")
    untrusted_origin = "http://untrusted.example.invalid"
    rejected = client.options(
        "/self-service/login/browser",
        headers={
            "Origin": untrusted_origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    if rejected.headers.get("access-control-allow-origin") == untrusted_origin:
        fail("Kratos accepted an unconfigured credentialed browser origin")


def verify_browser_returns(origins: list[str]) -> None:
    untrusted_origin = "http://untrusted.example.invalid"
    with api_client(KRATOS_PUBLIC) as client:
        allowed_return = f"{origins[0]}/after-login"
        accepted = client.get("/self-service/login/browser", params={"return_to": allowed_return})
        location = accepted.headers.get("location", "")
        if accepted.status_code not in HTTP_REDIRECTS or "flow=" not in location:
            fail("Kratos rejected a configured browser return destination")
        flow = client.get("/self-service/login/flows", params={"id": flow_id_from_location(location)})
        accepted_flow = object_value(json_response(flow, "Kratos return flow"), "Kratos return flow")
        if accepted_flow.get("return_to") != allowed_return:
            fail("Kratos did not retain the configured browser return destination")
        rejected = client.get(
            "/self-service/login/browser",
            params={"return_to": f"{untrusted_origin}/after-login"},
            headers={"accept": "application/json"},
        )
        payload = json_response(rejected, "Kratos rejected return destination")
        if rejected.status_code != HTTP_BAD_REQUEST or response_error_id(payload) != RETURN_TO_FORBIDDEN:
            fail(
                "Kratos did not reject an unconfigured return destination: "
                f"HTTP {rejected.status_code}, error {response_error_id(payload)}"
            )


def verify_loaded_artifacts(kratos: httpx.Client, oathkeeper: httpx.Client) -> None:
    expected_schema = load_json("/etc/ory-config/identity.schema.json", "identity schema")
    # The admin API redirects schema reads to the public one.
    schema_response = kratos.get("/schemas/default")
    actual_schema = json_response(schema_response, "Kratos default schema")
    if schema_response.status_code != HTTP_OK or actual_schema != expected_schema:
        fail("Kratos default identity schema differs from the extracted schema")
    expected_rules = load_json("/etc/ory-config/access-rules.json", "Oathkeeper rules")
    rules_response = oathkeeper.get("/rules")
    actual_rules = json_response(rules_response, "Oathkeeper rules")
    if rules_response.status_code != HTTP_OK:
        fail(f"Oathkeeper rule inventory returned HTTP {rules_response.status_code}")
    loaded_signature = rule_signature(actual_rules, "loaded")
    if not loaded_signature:
        fail("Oathkeeper loaded zero access rules")
    if loaded_signature != rule_signature(expected_rules, "extracted"):
        fail("Oathkeeper loaded rules differ from the extracted ConfigMap")


def check_ready() -> None:
    with (
        api_client(KRATOS_PUBLIC) as kratos,
        api_client(KRATOS_ADMIN) as admin,
        api_client(OATHKEEPER_API) as oathkeeper,
        api_client(APP_API) as app,
    ):
        for client, path, service in (
            (admin, "/health/ready", "Kratos admin"),
            (app, "/health", "FastAPI"),
        ):
            if client.get(path).status_code != HTTP_OK:
                fail(f"{service} readiness check failed")
        kratos_version = version(admin.get("/version"), "Kratos")
        if kratos_version != "v26.2.0":
            fail(f"Ory version mismatch: Kratos={kratos_version}")
        kratos_config = object_value(load_json("/etc/ory-config/kratos.json", "Kratos config"), "Kratos config")
        origins = configured_origins(kratos_config)
        verify_cors_origins(kratos, origins)
        verify_browser_returns(origins)
        verify_loaded_artifacts(kratos, oathkeeper)
        # After the rule comparison: an empty rule set also fails readiness, less specifically.
        if oathkeeper.get("/health/ready").status_code != HTTP_OK:
            fail("Oathkeeper readiness check failed")
    print(json.dumps({"status": "ready", "kratos": "v26.2.0"}))


def check_oathkeeper_alive() -> None:
    with api_client(OATHKEEPER_API) as oathkeeper:
        if oathkeeper.get("/health/alive").status_code != HTTP_OK:
            fail("Oathkeeper liveness check failed")


def identities(client: httpx.Client) -> list[Mapping[str, object]]:
    response = client.get("/admin/identities", params={"page_size": 500})
    if response.status_code != HTTP_OK:
        fail(f"Kratos identity inventory returned HTTP {response.status_code}")
    value = json_response(response, "Kratos identity inventory")
    if not isinstance(value, list):
        fail("Kratos identity inventory is not an array")
    return [object_value(item, "Kratos identity") for item in value]


def identity_summary(identity: Mapping[str, object]) -> JsonObject:
    identity_id = identity.get("id")
    state = identity.get("state")
    traits = object_value(identity.get("traits"), "identity traits")
    email = traits.get("email")
    if not isinstance(identity_id, str) or not isinstance(state, str) or not isinstance(email, str):
        fail("Kratos identity is missing ID, state, or synthetic email")
    return {"id": identity_id, "email": email, "state": state, "traits": dict(traits)}


def managed_snapshot(client: httpx.Client, prefix: str) -> list[JsonObject]:
    selected = [identity_summary(identity) for identity in identities(client)]
    return sorted(
        (item for item in selected if str(item["email"]).startswith(prefix)),
        key=lambda item: str(item["email"]),
    )


def create_identity(client: httpx.Client, email: str, password: str, name: dict[str, str] | None, state: str) -> str:
    traits: JsonObject = {"email": email}
    if name is not None:
        traits["name"] = name
    payload: JsonObject = {
        "schema_id": "default",
        "state": state,
        "traits": traits,
        "credentials": {"password": {"config": {"password": password}}},
    }
    response = client.post("/admin/identities", json=payload)
    if response.status_code != HTTP_CREATED:
        fail(f"Kratos synthetic identity creation returned HTTP {response.status_code}")
    created = object_value(json_response(response, "Kratos identity creation"), "created identity")
    identity_id = created.get("id")
    if not isinstance(identity_id, str):
        fail("Kratos identity creation omitted the identity ID")
    return identity_id


def response_error_id(payload: object) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    error = payload.get("error")
    if isinstance(error, Mapping) and isinstance(error.get("id"), str):
        return str(error["id"])
    return None


def message_ids(messages: object) -> list[str]:
    if not isinstance(messages, list):
        return []
    return [
        str(message["id"])
        for message in messages
        if isinstance(message, Mapping) and isinstance(message.get("id"), (int, str))
    ]


def flow_messages(payload: object) -> list[str]:
    if not isinstance(payload, Mapping):
        return []
    ui = payload.get("ui")
    if not isinstance(ui, Mapping):
        return []
    ids = message_ids(ui.get("messages", []))
    nodes = ui.get("nodes", [])
    if isinstance(nodes, list):
        for raw_node in nodes:
            if isinstance(raw_node, Mapping):
                ids.extend(message_ids(raw_node.get("messages", [])))
    return ids


def error_message_ids(flow: Mapping[str, object]) -> list[str]:
    ui = object_value(flow.get("ui"), "Kratos flow UI")
    groups = [ui.get("messages")]
    nodes = ui.get("nodes")
    if isinstance(nodes, list):
        groups.extend(node.get("messages") for node in nodes if isinstance(node, Mapping))
    return message_ids(
        [
            message
            for group in groups
            if isinstance(group, list)
            for message in group
            if isinstance(message, Mapping) and message.get("type") == "error"
        ]
    )


def flow_id_from_location(location: str) -> str:
    query = parse_qs(urlparse(location).query)
    flow_ids = query.get("flow")
    if not flow_ids or not flow_ids[0]:
        fail("Kratos browser flow redirect omitted flow ID")
    return flow_ids[0]


def browser_flow(client: httpx.Client, flow_name: str) -> tuple[httpx.Response, Mapping[str, object]]:
    start = client.get(f"/self-service/{flow_name}/browser")
    location = start.headers.get("location")
    if start.status_code not in HTTP_REDIRECTS or location is None:
        return start, object_value(json_response(start, f"Kratos {flow_name} browser initialization"), "flow")
    flow_id = flow_id_from_location(location)
    response = client.get(f"/self-service/{flow_name}/flows", params={"id": flow_id})
    value = json_response(response, f"Kratos {flow_name} flow")
    return response, object_value(value, f"Kratos {flow_name} flow")


def csrf_token(flow: Mapping[str, object]) -> str:
    ui = object_value(flow.get("ui"), "Kratos flow UI")
    nodes = ui.get("nodes")
    if not isinstance(nodes, list):
        fail("Kratos browser flow omitted UI nodes")
    for item in nodes:
        node = object_value(item, "Kratos UI node")
        attributes = object_value(node.get("attributes"), "Kratos UI node attributes")
        if attributes.get("name") == "csrf_token" and isinstance(attributes.get("value"), str):
            return str(attributes["value"])
    fail("Kratos browser flow omitted its CSRF token")


def flow_field_names(flow: Mapping[str, object], label: str) -> set[str]:
    ui = object_value(flow.get("ui"), f"{label} UI")
    nodes = ui.get("nodes")
    if not isinstance(nodes, list):
        fail(f"{label} omitted UI nodes")
    names: set[str] = set()
    for item in nodes:
        node = object_value(item, f"{label} UI node")
        attributes = object_value(node.get("attributes"), f"{label} UI node attributes")
        name = attributes.get("name")
        if isinstance(name, str):
            names.add(name)
    return names


def hidden_traits(flow: Mapping[str, object]) -> dict[str, str]:
    ui = object_value(flow.get("ui"), "Kratos flow UI")
    nodes = ui.get("nodes")
    if not isinstance(nodes, list):
        fail("Kratos flow omitted UI nodes")
    fields: dict[str, str] = {}
    for item in nodes:
        node = object_value(item, "Kratos UI node")
        attributes = object_value(node.get("attributes"), "Kratos UI node attributes")
        name, value = attributes.get("name"), attributes.get("value")
        if isinstance(name, str) and name.startswith("traits.") and isinstance(value, str) and value:
            fields[name] = value
    return fields


def require_flow_fields(flow: Mapping[str, object], required: set[str], label: str) -> None:
    names = flow_field_names(flow, label)
    missing = required - names
    if missing:
        fail(f"{label} omitted required UI fields: {', '.join(sorted(missing))}")


def action_url(flow: Mapping[str, object]) -> str:
    ui = object_value(flow.get("ui"), "Kratos flow UI")
    action = ui.get("action")
    if not isinstance(action, str):
        fail("Kratos browser flow omitted its action URL")
    public_config = object_value(load_json("/etc/ory-config/kratos.json", "Kratos config"), "Kratos config")
    serve = object_value(public_config.get("serve"), "Kratos serve config")
    public = object_value(serve.get("public"), "Kratos public config")
    base_url = public.get("base_url")
    if not isinstance(base_url, str):
        fail("Extracted Kratos config omitted public URL")
    expected = urlparse(base_url)
    resolved = urlparse(urljoin(base_url, action))
    if (resolved.scheme, resolved.netloc) != (expected.scheme, expected.netloc):
        fail("Kratos flow action points outside the configured public service origin")
    internal = urlparse(KRATOS_PUBLIC)
    return urlunparse((internal.scheme, internal.netloc, resolved.path, "", resolved.query, ""))


def submit_flow(client: httpx.Client, flow: Mapping[str, object], fields: dict[str, str]) -> httpx.Response:
    fields["csrf_token"] = csrf_token(flow)
    return client.post(
        action_url(flow),
        data=fields,
        headers={"accept": "application/json"},
    )


def flow_failure(response: httpx.Response, label: str) -> tuple[str, list[str], int]:
    payload = json_response(response, label)
    error_id = response_error_id(payload)
    outcome = f"error:{error_id}" if error_id else f"http:{response.status_code}"
    return outcome, flow_messages(payload), response.status_code


def registration_profile_step(
    client: httpx.Client,
    context: RegistrationContext,
    email: str,
    name: dict[str, str] | None,
) -> Mapping[str, object] | tuple[str, list[str], int]:
    response, flow = browser_flow(client, "registration")
    if response.status_code != HTTP_OK:
        return flow_failure(response, "Kratos registration initialization")
    profile_names = flow_field_names(flow, "Kratos registration profile step")
    require_flow_fields(flow, {"method", "traits.email", "csrf_token"}, "Kratos registration profile step")
    profile_fields = {"method": "profile", "traits.email": email}
    if name is not None:
        if not {"traits.name.first", "traits.name.last"} <= profile_names:
            fail("Kratos registration profile flow omitted optional name fields")
        profile_fields["traits.name.first"] = name.get("first", "")
        profile_fields["traits.name.last"] = name.get("last", "")
    profile_response = submit_flow(client, flow, profile_fields)
    # Kratos answers a successful profile step with HTTP 400 and the next flow.
    if profile_response.status_code != HTTP_BAD_REQUEST:
        return flow_failure(profile_response, "Kratos registration profile step")
    profile_payload = json_response(profile_response, "Kratos registration profile step")
    profile_flow = object_value(profile_payload, "Kratos registration profile flow")
    if (
        "ui" not in profile_flow
        or error_message_ids(profile_flow)
        or "password" not in flow_field_names(profile_flow, "Kratos registration password step")
    ):
        return flow_failure(profile_response, "Kratos registration profile step")
    if "session_token" in profile_flow or "session" in profile_flow:
        fail("Kratos created a session before the password registration step")
    if managed_snapshot(context.admin, context.prefix) != context.previous:
        fail("Kratos created an identity before the password registration step")
    return profile_flow


def registration_step(
    client: httpx.Client,
    context: RegistrationContext,
    email: str,
    password: str,
    name: dict[str, str] | None,
) -> tuple[str, list[str], int]:
    profile_flow = registration_profile_step(client, context, email, name)
    if isinstance(profile_flow, tuple):
        return profile_flow
    require_flow_fields(profile_flow, {"method", "password", "csrf_token"}, "Kratos registration password step")
    password_response = submit_flow(
        client,
        profile_flow,
        # The password step resubmits the traits the flow carries as hidden fields.
        hidden_traits(profile_flow) | {"method": "password", "password": password},
    )
    password_payload = json_response(password_response, "Kratos registration password step")
    if password_response.status_code not in {HTTP_OK, HTTP_CREATED}:
        return flow_failure(password_response, "Kratos registration password step")
    completed = object_value(password_payload, "Kratos registration result")
    session = completed.get("session")
    identity = completed.get("identity")
    if not isinstance(session, Mapping) or not isinstance(identity, Mapping):
        fail("Kratos registration did not return a session and identity")
    identity_id = identity.get("id")
    if not isinstance(identity_id, str):
        fail("Kratos registration omitted its identity ID")
    session_response = client.get("/sessions/whoami")
    session_payload = object_value(
        json_response(session_response, "Kratos registration cookie session"),
        "registration cookie session",
    )
    session_identity = object_value(session_payload.get("identity"), "registration cookie identity")
    if session_response.status_code != HTTP_OK or session_identity.get("id") != identity_id:
        fail("Kratos registration did not establish its browser cookie session")
    return identity_id, [], password_response.status_code


def login(client: httpx.Client, email: str, password: str) -> str:
    response, flow = browser_flow(client, "login")
    if response.status_code != HTTP_OK:
        fail(f"Kratos login flow initialization returned HTTP {response.status_code}")
    require_flow_fields(flow, {"method", "identifier", "password", "csrf_token"}, "Kratos login flow")
    completed_response = submit_flow(
        client,
        flow,
        {"method": "password", "identifier": email, "password": password},
    )
    payload = json_response(completed_response, "Kratos login")
    if completed_response.status_code != HTTP_OK:
        fail(f"Kratos login for synthetic identity returned HTTP {completed_response.status_code}")
    result = object_value(payload, "Kratos login response")
    session = object_value(result.get("session"), "Kratos login session")
    identity = object_value(session.get("identity"), "Kratos login session identity")
    identity_id = identity.get("id")
    if not isinstance(identity_id, str):
        fail("Kratos login response omitted session identity ID")
    session_response = client.get("/sessions/whoami")
    session_payload = object_value(json_response(session_response, "Kratos cookie session"), "Kratos cookie session")
    session_identity = object_value(session_payload.get("identity"), "Kratos cookie session identity")
    if session_response.status_code != HTTP_OK or session_identity.get("id") != identity_id:
        fail("Kratos browser cookie did not identify the logged-in synthetic identity")
    return identity_id


def _session_cookie(client: httpx.Client) -> str:
    value = client.cookies.get("ory_kratos_session")
    if not isinstance(value, str) or not value:
        fail("Kratos login did not return the expected session cookie")
    return value


def assert_host_only_session_cookie(set_cookie_headers: list[str], jar: CookieJar) -> None:
    """The session cookie is Secure, HttpOnly, Lax and host-only, so a sibling never receives it."""
    issued = [header for header in set_cookie_headers if header.startswith("ory_kratos_session=")]
    if not issued:
        fail("Kratos login did not set the session cookie")
    for header in issued:
        attributes: dict[str, str] = {}
        for part in header.split(";")[1:]:
            name, _, value = part.strip().partition("=")
            attributes[name.lower()] = value.lower()
        if not {"secure", "httponly"} <= attributes.keys() or attributes.get("samesite") != "lax":
            fail("The session cookie is not Secure, HttpOnly and SameSite=Lax")
        if "domain" in attributes:
            fail("The session cookie is shared with a parent domain")
    # A browser keeps a cookie without Domain to its host; the jar's default policy does not.
    browser = CookieJar(DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))
    for cookie in jar:
        browser.set_cookie(cookie)
    for host, expected in (("ory-gateway.test", True), ("sibling.ory-gateway.test", False)):
        request = UrlRequest(f"https://{host}/")
        browser.add_cookie_header(request)
        if ("ory_kratos_session=" in (request.get_header("Cookie") or "")) is not expected:
            fail(f"A browser would {'not ' if expected else ''}send the session cookie to {host}")


def verify_session_cookie_scope(email: str, run_password: str) -> None:
    """Check the cookie a real browser login is given."""
    issued: list[str] = []
    with api_client(KRATOS_PUBLIC) as browser:
        browser.event_hooks = {"response": [lambda response: issued.extend(response.headers.get_list("set-cookie"))]}
        login(browser, email, run_password)
        assert_host_only_session_cookie(issued, browser.cookies.jar)


def _gateway_headers(
    cookie: str | None,
    *,
    spoof_identity: bool = False,
    selected_org: str | None = None,
) -> list[tuple[str, str]]:
    headers: list[tuple[str, str]] = []
    if cookie is not None:
        headers.append(("Cookie", f"ory_kratos_session={cookie}"))
    if spoof_identity:
        headers.extend(
            [
                ("X-User-ID", "caller-forged"),
                ("x-user-id", "caller-forged-again"),
                ("X-Email", "forged@example.net"),
                ("x-email", "forged-again@example.net"),
            ]
        )
    if selected_org is not None:
        headers.append(("X-Selected-Org", selected_org))
    return headers


def _assert_gateway_status(response: httpx.Response, expected: set[int], label: str) -> None:
    if (
        response.status_code in HTTP_REDIRECTS
        or response.status_code >= HTTP_INTERNAL_SERVER_ERROR
        or response.status_code not in expected
    ):
        fail(f"Pinned Oathkeeper {label} returned unexpected HTTP {response.status_code}")


def _assert_observer(
    response: httpx.Response,
    *,
    expected_subject: str | None,
    expected_email: str | None,
    bearer_present: bool,
) -> None:
    expected = {
        "x-test-observer-user-id-count": "1",
        "x-test-observer-user-id-blank": str(expected_subject is None).lower(),
        "x-test-observer-email-count": "1",
        "x-test-observer-email-blank": str(expected_email is None).lower(),
        "x-test-observer-bearer-present": str(bearer_present).lower(),
    }
    if any(response.headers.get(name) != value for name, value in expected.items()):
        fail("Pinned Oathkeeper upstream identity observer evidence did not match the expected replacement")


def verify_unmapped_gateway_identity(email: str, run_password: str) -> None:
    with api_client(KRATOS_PUBLIC) as browser, api_client(OATHKEEPER_PROXY) as gateway:
        login(browser, email, run_password)
        response = gateway.get(
            "/users/debug/headers",
            headers=_gateway_headers(_session_cookie(browser)),
        )
        _assert_gateway_status(response, {HTTP_FORBIDDEN}, "unmapped identity refusal")


def disabled_registration(client: httpx.Client, admin: httpx.Client, before: int) -> list[JsonObject]:
    results: list[JsonObject] = []
    for endpoint in ("/self-service/registration/api", "/self-service/registration/browser"):
        response = client.get(endpoint, headers={"accept": "application/json"})
        payload = json_response(response, "disabled Kratos registration flow")
        error_id = response_error_id(payload)
        if response.status_code != HTTP_BAD_REQUEST or error_id != "self_service_flow_disabled":
            fail(f"Disabled Kratos registration returned unexpected structured response at {endpoint}")
        results.append({"endpoint": endpoint, "http": response.status_code, "error_id": error_id})
    if len(identities(admin)) != before:
        fail("Disabled registration created an identity")
    return results


def initialize_contact_flows(client: httpx.Client, email: str) -> list[JsonObject]:
    results: list[JsonObject] = []
    for name in ("recovery", "verification"):
        response, flow = browser_flow(client, name)
        if response.status_code != HTTP_OK or not isinstance(flow.get("id"), str):
            fail(f"Kratos {name} browser flow did not initialize")
        ui = object_value(flow.get("ui"), f"Kratos {name} UI")
        nodes = ui.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            fail(f"Kratos {name} flow did not expose eligible email input")
        input_names: set[str] = set()
        for raw_node in nodes:
            node = object_value(raw_node, f"Kratos {name} UI node")
            attributes = object_value(node.get("attributes"), f"Kratos {name} input attributes")
            field_name = attributes.get("name")
            if isinstance(field_name, str):
                input_names.add(field_name)
        email_field = next((field for field in ("email", "identifier", "traits.email") if field in input_names), None)
        if email_field is None or "method" not in input_names or "csrf_token" not in input_names:
            fail(f"Kratos {name} flow omitted method, CSRF, or eligible email fields")
        submitted = submit_flow(client, flow, {"method": "code", email_field: email})
        payload = json_response(submitted, f"Kratos {name} eligible email flow")
        if submitted.status_code != HTTP_OK:
            fail(f"Kratos {name} rejected an active synthetic email with HTTP {submitted.status_code}")
        if response_error_id(payload) is not None:
            fail(f"Kratos {name} rejected an active synthetic email with a structured error")
        results.append({"flow": name, "http": submitted.status_code, "eligible_email": True})
    return results


def verify_mail_delivery(email: str, expected: int) -> int:
    """Wait for the courier to hand queued messages to the isolated Mailpit."""
    delivered = 0
    deadline = time.monotonic() + MAIL_DELIVERY_SECONDS
    with api_client(MAILPIT_API) as mailpit:
        while time.monotonic() < deadline:
            response = mailpit.get("/api/v1/search", params={"query": f"to:{email}"})
            if response.status_code != HTTP_OK:
                fail(f"Mailpit search returned HTTP {response.status_code}")
            found = object_value(json_response(response, "Mailpit search"), "Mailpit search")
            messages = found.get("messages")
            if not isinstance(messages, list):
                fail("Mailpit search omitted its message list")
            delivered = len(messages)
            if delivered >= expected:
                return delivered
            time.sleep(1)
    fail(f"Mailpit received {delivered} of {expected} recovery and verification messages")


def expected_snapshot() -> list[JsonObject]:
    raw = os.environ.get("ORY_EXPECTED_IDENTITIES")
    if raw is None:
        fail("ORY_EXPECTED_IDENTITIES is required for restart verification")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        fail("ORY_EXPECTED_IDENTITIES is invalid JSON")
    if not isinstance(value, list):
        fail("ORY_EXPECTED_IDENTITIES must be an array")
    return [dict(object_value(item, "expected identity")) for item in value]


def password() -> str:
    value = sys.stdin.read().strip()
    if value is None or len(value) < MIN_TEST_PASSWORD_LENGTH:
        fail("TEST_LOGIN_PASSWORD must be set to an ephemeral password of at least 16 characters")
    return value


def shared_run(prefix: str) -> None:
    run_password = password()
    with api_client(KRATOS_ADMIN) as admin, api_client(KRATOS_PUBLIC) as public:
        check_before = len(identities(admin))
        disabled_results = disabled_registration(public, admin, check_before)
        created: dict[str, str] = {}
        for suffix, name in (
            ("named", {"first": "Synthetic", "last": "Named"}),
            ("no-name", None),
            ("inactive", {"first": "Synthetic", "last": "Inactive"}),
        ):
            email = f"{prefix}-{suffix}@example.com"
            created[suffix] = create_identity(
                admin,
                email,
                run_password,
                name,
                "inactive" if suffix == "inactive" else "active",
            )
        snapshot = managed_snapshot(admin, prefix)
        if {str(item["email"]) for item in snapshot} != {
            f"{prefix}-named@example.com",
            f"{prefix}-no-name@example.com",
            f"{prefix}-inactive@example.com",
        }:
            fail("Kratos shared project identity seed did not match the expected synthetic set")
        if next(item for item in snapshot if item["id"] == created["inactive"])["state"] != "inactive":
            fail("Kratos inactive synthetic identity did not retain inactive state")
        for suffix in ("named", "no-name"):
            email = f"{prefix}-{suffix}@example.com"
            with api_client(KRATOS_PUBLIC) as login_client:
                if login(login_client, email, run_password) != created[suffix]:
                    fail("Kratos login returned a different active identity")
        verify_unmapped_gateway_identity(f"{prefix}-named@example.com", run_password)
        contact_results = initialize_contact_flows(public, f"{prefix}-named@example.com")
        delivered = verify_mail_delivery(f"{prefix}-named@example.com", len(contact_results))
        with api_client(KRATOS_PUBLIC) as inactive_client:
            inactive_response, inactive_flow = browser_flow(inactive_client, "login")
            if inactive_response.status_code != HTTP_OK:
                fail("Kratos inactive-identity login flow failed to initialize")
            require_flow_fields(
                inactive_flow,
                {"method", "identifier", "password", "csrf_token"},
                "inactive login flow",
            )
            inactive_result = submit_flow(
                inactive_client,
                inactive_flow,
                {
                    "method": "password",
                    "identifier": f"{prefix}-inactive@example.com",
                    "password": run_password,
                },
            )
            inactive_payload = json_response(inactive_result, "Kratos inactive-identity login")
            inactive_error = object_value(
                object_value(inactive_payload, "inactive login response").get("error"),
                "inactive login error",
            )
            if (
                inactive_result.status_code != HTTP_UNAUTHORIZED
                or inactive_error.get("message") != "identity is disabled"
                or inactive_error.get("reason") != "This account was disabled."
            ):
                fail("Kratos inactive identity did not return the pinned disabled-identity flow error")
            if inactive_client.get("/sessions/whoami").status_code == HTTP_OK:
                fail("Kratos inactive identity login unexpectedly established a session")
        after = managed_snapshot(admin, prefix)
        if after != snapshot:
            fail("Kratos shared flow checks changed synthetic identity records")
        print(
            json.dumps(
                {
                    "identities": snapshot,
                    "disabled_registration": disabled_results,
                    "contact_flows": contact_results,
                    "delivered_messages": delivered,
                    "inactive_login_http": HTTP_UNAUTHORIZED,
                    "inactive_login_error": inactive_error.get("message"),
                }
            )
        )


def shared_restart(prefix: str) -> None:
    expected = expected_snapshot()
    with api_client(KRATOS_ADMIN) as admin, api_client(KRATOS_PUBLIC) as public:
        actual = managed_snapshot(admin, prefix)
        if actual != expected:
            fail("Kratos identities changed after shared-stack restart")
        named = next((item for item in actual if str(item["email"]).endswith("-named@example.com")), None)
        if named is None or login(public, str(named["email"]), password()) != named["id"]:
            fail("Kratos active identity failed login after shared-stack restart")
        print(json.dumps({"identities": actual, "restart": "persisted"}))


def _redact_identity_traits(identity: JsonObject, alias: str) -> None:
    traits = identity.get(TRAITS_FIELD)
    if isinstance(traits, dict):
        traits[EMAIL_FIELD] = f"policy-{alias}@example.com"
        name = traits.get("name")
        if isinstance(name, dict):
            traits["name"] = {key: REDACTED for key in name}


def _redact_identity_addresses(identity: JsonObject, alias: str) -> None:
    for address_key in ("verifiable_addresses", "recovery_addresses"):
        addresses = identity.get(address_key)
        if isinstance(addresses, list):
            for address in addresses:
                if isinstance(address, dict) and isinstance(address.get(VALUE_FIELD), str):
                    address[VALUE_FIELD] = f"policy-{alias}@example.com"


def _redact_identity_credentials(identity: JsonObject, alias: str) -> None:
    credentials = identity.get("credentials")
    if isinstance(credentials, dict):
        for credential in credentials.values():
            if isinstance(credential, dict):
                identifiers = credential.get(IDENTIFIERS_FIELD)
                if isinstance(identifiers, list):
                    credential[IDENTIFIERS_FIELD] = [f"policy-{alias}@example.com" for _ in identifiers]
                config = credential.get(CONFIG_FIELD)
                if isinstance(config, dict):
                    credential[CONFIG_FIELD] = {key: REDACTED for key in config}


def redacted_identity(identity: Mapping[str, object], alias: str) -> JsonObject:
    """Keep the pinned admin response shape while replacing identity values."""
    redacted = json.loads(json.dumps(identity))
    if not isinstance(redacted, dict):
        fail(MALFORMED_IDENTITY)
    _redact_identity_traits(redacted, alias)
    _redact_identity_addresses(redacted, alias)
    _redact_identity_credentials(redacted, alias)
    redacted[ID_FIELD] = f"00000000-0000-4000-8000-00000000000{alias}"
    return redacted


def capture_policy_fixture(prefix: str) -> None:
    """Capture redacted responses from the pinned Kratos admin endpoint."""
    aliases = {ACTIVE_STATE: "named", "unverified": "no-name", INACTIVE_STATE: INACTIVE_STATE}
    with api_client(KRATOS_ADMIN) as admin:
        inventory = managed_snapshot(admin, prefix)
        result: JsonObject = {}
        for alias, suffix in aliases.items():
            email = f"{prefix}-{suffix}@example.com"
            summary = next((item for item in inventory if item.get(EMAIL_FIELD) == email), None)
            if summary is None or not isinstance(summary.get(ID_FIELD), str):
                fail("Pinned Kratos policy fixture identity is missing")
            response = admin.get(
                f"/admin/identities/{summary[ID_FIELD]}", params={"include_credential": CREDENTIAL_KIND}
            )
            if response.status_code != HTTP_OK:
                fail("Pinned Kratos policy fixture lookup failed")
            identity = object_value(json_response(response, POLICY_FIXTURE_LABEL), POLICY_FIXTURE_LABEL)
            result[alias] = redacted_identity(identity, str(len(result) + 1))
    print(json.dumps(result, sort_keys=True))


def registration_duplicate(prefix: str) -> None:
    run_password = password()
    with api_client(KRATOS_ADMIN) as admin:
        if identities(admin):
            fail("Registration-enabled project did not start with a fresh identity database")
        inactive_email = f"{prefix}-inactive@example.com"
        inactive_id = create_identity(
            admin,
            inactive_email,
            run_password,
            {"first": "Synthetic", "last": "Inactive"},
            "inactive",
        )
        baseline = managed_snapshot(admin, prefix)
        if (
            len(baseline) != 1
            or baseline[0]["id"] != inactive_id
            or baseline[0]["email"] != inactive_email
            or baseline[0]["state"] != "inactive"
        ):
            fail("Registration-enabled project did not retain the isolated inactive identity baseline")
        with api_client(KRATOS_PUBLIC) as duplicate_client:
            duplicate_result, duplicate_messages, duplicate_status = registration_step(
                duplicate_client,
                RegistrationContext(admin, prefix, baseline),
                inactive_email,
                run_password,
                {"first": "Duplicate", "last": "Attempt"},
            )
            if duplicate_result == inactive_id:
                fail("Inactive identity registration unexpectedly created an authenticated session")
            # 4000007: an account with the same identifier exists already.
            if duplicate_status != HTTP_BAD_REQUEST or duplicate_messages != ["4000007"]:
                fail(
                    "Inactive identity registration did not return the pinned duplicate-account error: "
                    f"{duplicate_result}, message IDs {duplicate_messages}"
                )
            if duplicate_client.get("/sessions/whoami").status_code == HTTP_OK:
                fail("Inactive identity registration unexpectedly established a session")
        after_duplicate = managed_snapshot(admin, prefix)
        if after_duplicate != baseline:
            fail("Inactive identity registration changed the isolated baseline identity")
        print(
            json.dumps(
                {
                    "identities": baseline,
                    "inactive_registration_http": duplicate_status,
                    "inactive_registration_error": duplicate_result,
                    "inactive_registration_ui_message_ids": duplicate_messages,
                }
            )
        )


def registration_run(prefix: str) -> None:
    run_password = password()
    with api_client(KRATOS_ADMIN) as admin:
        before = managed_snapshot(admin, prefix)
        inactive_email = f"{prefix}-inactive@example.com"
        if len(before) != 1 or before[0]["email"] != inactive_email or before[0]["state"] != "inactive":
            fail("Registration-enabled project is missing its isolated inactive identity baseline")
        baseline = before
        created: list[JsonObject] = []
        for suffix, name in (("named", {"first": "Synthetic", "last": "Named"}), ("no-name", None)):
            email = f"{prefix}-{suffix}@example.com"
            with api_client(KRATOS_PUBLIC) as registration_client:
                identity_id, messages, _status = registration_step(
                    registration_client,
                    RegistrationContext(admin, prefix, before),
                    email,
                    run_password,
                    name,
                )
            if messages or identity_id.startswith(("http:", "error:")):
                fail(f"Kratos profile-first registration failed for the {suffix} synthetic identity")
            created.append({"id": identity_id, "email": email, "state": "active"})
            before = managed_snapshot(admin, prefix)
        actual = managed_snapshot(admin, prefix)
        expected_traits: dict[str, JsonObject] = {
            inactive_email: dict(object_value(baseline[0].get("traits"), "inactive identity traits")),
            f"{prefix}-named@example.com": {
                "email": f"{prefix}-named@example.com",
                "name": {"first": "Synthetic", "last": "Named"},
            },
            # Observed: the registration flow stores an empty name object when none is given.
            f"{prefix}-no-name@example.com": {"email": f"{prefix}-no-name@example.com", "name": {}},
        }
        expected_states = {
            inactive_email: "inactive",
            f"{prefix}-named@example.com": "active",
            f"{prefix}-no-name@example.com": "active",
        }
        actual_by_email = {str(item["email"]): item for item in actual}
        created_ids = {str(item["id"]) for item in created}
        if set(actual_by_email) != set(expected_traits) or not created_ids.issubset(
            {str(item["id"]) for item in actual}
        ):
            fail("Kratos registration identity inventory differs from expected synthetic records")
        for email, expected_trait in expected_traits.items():
            identity = actual_by_email[email]
            if identity["state"] != expected_states[email] or identity["traits"] != expected_trait:
                # Synthetic traits only; safe to print.
                fail(
                    "Kratos registration changed identity state or traits unexpectedly: "
                    f"{identity['state']} {identity['traits']}"
                )
        if len(actual) != EXPECTED_REGISTRATION_IDENTITIES:
            fail("Kratos registration identity inventory differs from expected synthetic records")
        print(json.dumps({"identities": actual}))


def _expected_gateway_mappings() -> tuple[list[JsonObject], dict[str, JsonObject]]:
    raw_mappings = os.environ.get("ORY_EXPECTED_MAPPINGS")
    if raw_mappings is None:
        fail("ORY_EXPECTED_MAPPINGS is required for pinned gateway verification")
    try:
        mappings_value = json.loads(raw_mappings)
    except json.JSONDecodeError:
        fail("ORY_EXPECTED_MAPPINGS is invalid JSON")
    if not isinstance(mappings_value, list) or len(mappings_value) != EXPECTED_APPLICATION_MAPPINGS:
        fail("ORY_EXPECTED_MAPPINGS must contain both registered application mappings")
    records = [dict(object_value(item, "expected application mapping")) for item in mappings_value]
    by_identity = {str(record.get("kratos_identity_id")): record for record in records}
    if len(by_identity) != EXPECTED_APPLICATION_MAPPINGS:
        fail("Registered application mappings do not identify two distinct Kratos subjects")
    return records, by_identity


def _assert_public_gateway_routes(gateway: httpx.Client) -> None:
    for path in ("/health", "/ping", "/docs", "/openapi.json"):
        response = gateway.get(path, headers=_gateway_headers(None, spoof_identity=True))
        _assert_gateway_status(response, {HTTP_OK}, f"public {path}")
        _assert_observer(
            response,
            expected_subject=None,
            expected_email=None,
            bearer_present=False,
        )
    for label, headers in (
        ("anonymous", []),
        ("invalid-cookie", [("Cookie", "ory_kratos_session=invalid-session")]),
    ):
        response = gateway.get("/users", headers=headers)
        _assert_gateway_status(response, {HTTP_UNAUTHORIZED, HTTP_FORBIDDEN}, f"protected {label}")
    # Every path that no public rule names is denied, listed by a router or not.
    for path, expected in (("/metrics", HTTP_FORBIDDEN), ("/unconfigured", HTTP_NOT_FOUND)):
        response = gateway.get(path)
        _assert_gateway_status(response, {expected}, f"closed {path}")


def _assert_https_edge_routes() -> None:
    """Exercise the loopback TLS edge, CORS boundary and credential rejection."""
    edge_port = os.environ.get("ORY_EDGE_PORT", "8443")
    origin = f"https://ory-gateway.test:{edge_port}"
    with edge_client() as gateway:
        public = gateway.get(
            "/api/health",
            headers=[
                ("Origin", origin),
                ("X-User-ID", "untrusted-user"),
                ("X-Email", "untrusted@example.invalid"),
            ],
        )
        _assert_gateway_status(public, {HTTP_OK}, "HTTPS public route")
        _assert_observer(public, expected_subject=None, expected_email=None, bearer_present=False)

        for path, expected in (
            ("/api/metrics", HTTP_FORBIDDEN),
            ("/api/_admin/internal/check-service", HTTP_FORBIDDEN),
            ("/api/unconfigured", HTTP_NOT_FOUND),
            ("/api/users", HTTP_UNAUTHORIZED),
        ):
            response = gateway.get(path, headers={"Origin": origin})
            _assert_gateway_status(response, {expected}, f"HTTPS protected route {path}")

        approved = gateway.options(
            "/api/users",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type,x-selected-org",
            },
        )
        _assert_gateway_status(approved, {HTTP_NO_CONTENT}, "approved preflight")
        if approved.headers.get("access-control-allow-origin") != origin:
            fail("HTTPS edge preflight did not preserve its exact trusted origin")

        rejected_origin = gateway.get("/api/health", headers={"Origin": "https://sibling.ory-gateway.test"})
        _assert_gateway_status(rejected_origin, {HTTP_FORBIDDEN}, "untrusted origin")
        rejected_preflight = gateway.options(
            "/api/users",
            headers={
                "Origin": "https://sibling.ory-gateway.test",
                "Access-Control-Request-Method": "GET",
            },
        )
        _assert_gateway_status(rejected_preflight, {HTTP_FORBIDDEN}, "untrusted preflight")

        for label, headers in (
            (
                "mixed credentials",
                [("Origin", origin), ("Cookie", "ory_kratos_session=opaque"), ("Authorization", "Bearer opaque")],
            ),
            (
                "duplicate authorization",
                [("Origin", origin), ("Authorization", "Bearer a"), ("Authorization", "Bearer b")],
            ),
            ("unsupported session header", [("Origin", origin), ("X-Session-Token", "opaque")]),
        ):
            refused = gateway.get("/api/users", headers=headers)
            _assert_gateway_status(refused, {HTTP_FORBIDDEN}, f"HTTPS {label}")


def _named_gateway_identity(identities_expected: list[JsonObject]) -> JsonObject:
    named = next(
        (item for item in identities_expected if str(item.get("email", "")).endswith("-named@example.com")),
        None,
    )
    if named is None:
        fail("Pinned gateway verification did not receive the named registered identity")
    return named


def _gateway_session_cookie(identity_id: str, email: str, run_password: str) -> str:
    with api_client(KRATOS_PUBLIC) as browser:
        if login(browser, email, run_password) != identity_id:
            fail("Pinned gateway login returned an unexpected Kratos subject")
        whoami_response = browser.get("/sessions/whoami")
        if whoami_response.status_code != HTTP_OK:
            fail("Kratos session introspection failed after pinned gateway login")
        whoami = object_value(json_response(whoami_response, "Kratos session identity"), "Kratos session")
        whoami_identity = object_value(whoami.get("identity"), "Kratos session identity")
        traits = object_value(whoami_identity.get("traits"), "Kratos session traits")
        if whoami_identity.get("id") != identity_id or traits.get("email") != email:
            fail("Pinned gateway login did not match the verified Kratos session identity")
        return _session_cookie(browser)


def native_login(kratos: httpx.Client, email: str, password: str) -> tuple[str, str, str]:
    """Sign in as a native client; return the opaque session token, session ID and identity ID."""
    started = kratos.get("/self-service/login/api", headers={"accept": "application/json"})
    flow = object_value(json_response(started, "Kratos native login flow"), "Kratos native login flow")
    login_response = kratos.post(
        "/self-service/login",
        params={"flow": str(flow.get("id"))},
        headers={"accept": "application/json"},
        json={"method": "password", "identifier": email, "password": password},
    )
    if login_response.status_code != HTTP_OK:
        fail("Kratos native login did not return a successful session")
    login_payload = object_value(json_response(login_response, "Kratos native login"), "Kratos native login")
    session_token = login_payload.get("session_token")
    session = object_value(login_payload.get("session"), "Kratos native session")
    session_id = session.get("id")
    identity_id = object_value(session.get("identity"), "Kratos native identity").get("id")
    if (
        not isinstance(session_token, str)
        or not session_token
        or not isinstance(session_id, str)
        or not isinstance(identity_id, str)
    ):
        fail("Kratos native login omitted its opaque session token or identity")
    return session_token, session_id, identity_id


def _exercise_native_bearer_session(identity: GatewayIdentity, run_password: str) -> None:
    """Validate an opaque native session at whoami, then revoke that exact session."""
    with api_client(KRATOS_PUBLIC) as kratos, api_client(KRATOS_ADMIN) as admin, edge_client() as gateway:
        session_token, session_id, identity_id = native_login(kratos, identity.email, run_password)
        if identity_id != identity.identity_id:
            fail("Kratos native login returned an unexpected identity")

        whoami = kratos.get("/sessions/whoami", headers={"X-Session-Token": session_token})
        whoami_payload = object_value(json_response(whoami, "Kratos native whoami"), "Kratos native whoami")
        whoami_identity = object_value(whoami_payload.get("identity"), "Kratos native whoami identity")
        if whoami.status_code != HTTP_OK or whoami_identity.get("id") != identity.identity_id:
            fail("Kratos whoami did not validate the native session token")

        origin = f"https://ory-gateway.test:{os.environ.get('ORY_EDGE_PORT', '8443')}"
        accepted = gateway.get(
            "/api/users",
            headers={
                "Origin": origin,
                "Authorization": f"Bearer {session_token}",
                "X-Selected-Org": identity.organization_id,
            },
        )
        _assert_gateway_status(accepted, {HTTP_OK}, "native bearer session")
        _assert_observer(
            accepted,
            expected_subject=identity.identity_id,
            expected_email=identity.email,
            bearer_present=True,
        )

        unknown = gateway.get(
            "/api/users", headers={"Origin": origin, "Authorization": f"Bearer {secrets.token_urlsafe(32)}"}
        )
        _assert_gateway_status(unknown, {HTTP_UNAUTHORIZED}, "unknown native bearer session")

        revoked = admin.delete(f"/admin/sessions/{session_id}")
        _assert_gateway_status(revoked, {HTTP_NO_CONTENT}, "native session revocation")
        rejected_whoami = kratos.get("/sessions/whoami", headers={"X-Session-Token": session_token})
        if rejected_whoami.status_code != HTTP_UNAUTHORIZED:
            fail("Kratos whoami accepted a revoked native session")
        rejected_gateway = gateway.get(
            "/api/users",
            headers={
                "Origin": origin,
                "Authorization": f"Bearer {session_token}",
                "X-Selected-Org": identity.organization_id,
            },
        )
        _assert_gateway_status(rejected_gateway, {HTTP_UNAUTHORIZED}, "revoked native bearer session")


def _gateway_identity_mapping(
    identity: JsonObject,
    prefix: str,
    by_identity: dict[str, JsonObject],
) -> GatewayIdentity:
    identity_id = str(identity.get("id"))
    email = str(identity.get("email"))
    if not email.startswith(f"{prefix}-"):
        fail("Pinned gateway verification received an identity outside the current test prefix")
    record = by_identity.get(identity_id)
    if record is None or str(record.get("kratos_identity_id")) != identity_id:
        fail("Registered Kratos identity has no matching application database mapping")
    entries = record.get("mapping")
    if not isinstance(entries, list) or len(entries) != 1:
        fail("Registered identity must map to exactly one application user and organization")
    mapping_record = object_value(entries[0], "identity application mapping")
    user_id = str(mapping_record.get("user_id"))
    organization_id = str(mapping_record.get("organization_id"))
    name = record.get("user_name")
    if not isinstance(name, str):
        fail("Registered application mapping omitted its expected profile name")
    return GatewayIdentity(identity_id, email, user_id, organization_id, name, record)


def _assert_gateway_admin_routes(
    gateway: httpx.Client,
    named_identity: JsonObject,
    admin_cookie: str,
) -> None:
    for method in ("GET", "POST"):
        response = gateway.request(
            method,
            POLICY_PATH,
            headers=_gateway_headers(admin_cookie),
            json={"subject": str(named_identity[ID_FIELD]), "service_id": API_SERVICE}
            if method == HTTPMethod.POST
            else None,
        )
        _assert_gateway_status(response, {HTTP_FORBIDDEN}, f"administrative {method}")


def _assert_gateway_identity_headers(
    gateway: httpx.Client,
    cookie: str,
    identity: GatewayIdentity,
) -> None:
    debug = gateway.get("/users/debug/headers", headers=_gateway_headers(cookie))
    _assert_gateway_status(debug, {HTTP_OK}, "mapped debug headers")
    _assert_observer(debug, expected_subject=identity.identity_id, expected_email=identity.email, bearer_present=True)
    if debug.json() != {"x_user_id": identity.identity_id, "x_email": identity.email}:
        fail("FastAPI debug endpoint did not receive the mapped Kratos identity")

    spoofed = gateway.get(
        "/users/debug/headers",
        headers=_gateway_headers(cookie, spoof_identity=True),
    )
    _assert_gateway_status(spoofed, {HTTP_OK}, "spoofed debug headers")
    _assert_observer(
        spoofed,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )
    if spoofed.json() != {"x_user_id": identity.identity_id, "x_email": identity.email}:
        fail("Pinned Oathkeeper did not replace duplicate caller identity headers")

    empty_selector = gateway.get(
        "/users/debug/headers",
        headers=_gateway_headers(cookie, selected_org=""),
    )
    _assert_gateway_status(empty_selector, {HTTP_OK}, "empty organization selector")
    _assert_observer(
        empty_selector,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )
    selected = gateway.get(
        "/users/debug/headers",
        headers=_gateway_headers(cookie, selected_org=identity.organization_id),
    )
    _assert_gateway_status(selected, {HTTP_OK}, "member organization selector")
    _assert_observer(
        selected,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )


def _assert_gateway_user_collection(gateway: httpx.Client, cookie: str, identity: GatewayIdentity) -> None:
    listed_without_spoof = gateway.get("/users", headers=_gateway_headers(cookie))
    _assert_gateway_status(listed_without_spoof, {HTTP_OK}, "mapped user collection without spoofing")
    _assert_observer(
        listed_without_spoof,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )
    listed = gateway.get("/users", headers=_gateway_headers(cookie, spoof_identity=True))
    _assert_gateway_status(listed, {HTTP_OK}, "mapped user collection")
    _assert_observer(listed, expected_subject=identity.identity_id, expected_email=identity.email, bearer_present=True)


def _assert_gateway_profile_updates(
    gateway: httpx.Client,
    cookie: str,
    identity: GatewayIdentity,
    records: list[JsonObject],
) -> str:
    own_patch = gateway.patch(
        f"/users/{identity.user_id}",
        headers=_gateway_headers(cookie),
        json={"name": identity.name},
    )
    _assert_gateway_status(own_patch, {HTTP_OK}, "unchanged self profile update")
    _assert_observer(
        own_patch,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )
    other_record = next(item for item in records if item is not identity.record)
    other_entries = other_record.get("mapping")
    if not isinstance(other_entries, list) or len(other_entries) != 1:
        fail("The other registered identity must have exactly one application mapping")
    other_mapping = object_value(other_entries[0], "other identity application mapping")
    other_user_id_value = other_mapping.get("user_id")
    other_organization_id_value = other_mapping.get("organization_id")
    if not isinstance(other_user_id_value, str) or not isinstance(other_organization_id_value, str):
        fail("The other application mapping omitted its user or organization ID")
    foreign_patch = gateway.patch(
        f"/users/{other_user_id_value}",
        headers=_gateway_headers(cookie),
        json={"name": identity.name},
    )
    _assert_gateway_status(foreign_patch, {HTTP_FORBIDDEN}, "foreign profile update")
    _assert_observer(
        foreign_patch,
        expected_subject=identity.identity_id,
        expected_email=identity.email,
        bearer_present=True,
    )
    return other_organization_id_value


def _assert_gateway_nonmember_selectors(
    gateway: httpx.Client,
    cookie: str,
    identity: GatewayIdentity,
    other_organization_id: str,
) -> None:
    if other_organization_id == identity.organization_id:
        fail("Registered identities must have separate organizations for the selector refusal check")
    nonmember = gateway.get(
        "/users/debug/headers",
        headers=_gateway_headers(cookie, selected_org=other_organization_id),
    )
    _assert_gateway_status(nonmember, {HTTP_FORBIDDEN}, "selected nonmember organization")
    malformed = gateway.get(
        "/users/debug/headers",
        headers=_gateway_headers(cookie, selected_org="not-a-uuid"),
    )
    # The gateway no longer reads the selector, so the application answers it.
    _assert_gateway_status(malformed, {HTTP_BAD_REQUEST}, "malformed organization selector")


def _operator(*argv: str, refusal: str | None = None) -> JsonObject:
    """Run the private operator CLI under the harness's personal database login."""
    database_url = os.environ.get(OPERATOR_URL_VARIABLE)
    project_slug = os.environ.get("PROJECT_SLUG")
    if not database_url or not project_slug:
        fail("The pinned gateway check needs an operator database login")
    os.environ["GATEWAY_OPERATOR_DATABASE_URL"] = database_url
    # Run as a script, this file's directory is on the path but the project root is not.
    if os.getcwd() not in sys.path:
        sys.path.append(os.getcwd())
    command = import_module(f"{project_slug}.gateway_operator")
    entry = cast(Callable[[], int], command.main)
    output, errors = io.StringIO(), io.StringIO()
    previous_argv = sys.argv
    sys.argv = ["gateway_operator", *argv]
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = entry()
    finally:
        sys.argv = previous_argv
    if refusal is not None:
        if code == 0 or refusal not in errors.getvalue():
            fail(f"Operator {argv[0]} was not refused for the expected reason")
        return {}
    if code != 0:
        fail(f"Operator {argv[0]} failed: {errors.getvalue().strip().splitlines()[-1:]}")
    return dict(object_value(json.loads(output.getvalue().strip().splitlines()[-1]), "operator result"))


def _verify_address(admin: httpx.Client, identity_id: str) -> None:
    """Stand in for the invitee's email verification, which other checks exercise."""
    response = admin.patch(
        f"/admin/identities/{identity_id}",
        json=[
            {PATCH_OP: PATCH_REPLACE, PATCH_PATH: "/verifiable_addresses/0/verified", VALUE_FIELD: True},
            {PATCH_OP: PATCH_REPLACE, PATCH_PATH: "/verifiable_addresses/0/status", VALUE_FIELD: COMPLETED_STATE},
        ],
    )
    if response.status_code != HTTP_OK:
        fail(f"Kratos refused the harness address verification with HTTP {response.status_code}")


def _adopt_gateway_identities(by_identity: dict[str, JsonObject], cookie: str, named_id: str) -> None:
    """A signed-in identity has no access until an operator adopts exactly it."""
    with api_client(OATHKEEPER_PROXY) as gateway:
        denied = gateway.get(USERS_PATH, headers=_gateway_headers(cookie))
        _assert_gateway_status(denied, {HTTP_FORBIDDEN}, "identity without a gateway subject")
    _operator(OperatorCommand.ENROLL, API_SERVICE)
    _operator(OperatorCommand.ADOPT, named_id, refusal=INCOMPLETE_IDENTITY_REFUSAL)
    with api_client(KRATOS_ADMIN) as admin:
        for identity_id in by_identity:
            _verify_address(admin, identity_id)
    for identity_id in by_identity:
        if _operator(OperatorCommand.ADOPT, identity_id).get("status") != ACTIVE_STATE:
            fail("Operator adopt did not activate a real Kratos identity")
    _operator(OperatorCommand.ADOPT, named_id, refusal=ALREADY_EXISTS_REFUSAL)


def _unresolved_subject_id(email: str) -> str:
    psycopg = import_module(DRIVER_MODULE)
    database_url = os.environ[OPERATOR_URL_VARIABLE].replace(DRIVER_SUFFIX, "")
    with psycopg.connect(database_url) as connection:
        row = connection.execute("SELECT id FROM gateway_subject WHERE invited_email = %s", (email,)).fetchone()
    if row is None:
        fail("The refused invitation left no gateway subject to cancel")
    return str(row[0])


def _exercise_unresolved_invitations(prefix: str, adopted_email: str) -> None:
    """Cancel invitations Kratos refused, deleting only an empty leftover identity."""
    orphan_email = f"{prefix}-orphan@example.com"
    with api_client(KRATOS_ADMIN) as admin:
        created = admin.post(
            ADMIN_IDENTITIES_PATH, json={"schema_id": "default", TRAITS_FIELD: {EMAIL_FIELD: orphan_email}}
        )
        if created.status_code != HTTP_CREATED:
            fail("Could not create the harness leftover identity")
        orphan_id = str(object_value(json_response(created, LEFTOVER_LABEL), LEFTOVER_LABEL).get(ID_FIELD))
        _operator(OperatorCommand.INVITE, orphan_email, refusal="create_identity failed")
        subject_id = _unresolved_subject_id(orphan_email)
        _operator(OperatorCommand.CANCEL, subject_id, "--delete-orphan", orphan_id)
        if admin.get(f"/admin/identities/{orphan_id}").status_code != HTTP_NOT_FOUND:
            fail("Operator cancel did not delete the leftover identity")
    _operator(OperatorCommand.INVITE, adopted_email, refusal=ALREADY_EXISTS_REFUSAL)


def gateway_run(prefix: str) -> None:
    run_password = password()
    identities_expected = expected_snapshot()
    records, by_identity = _expected_gateway_mappings()

    with api_client(OATHKEEPER_PROXY) as gateway:
        _assert_public_gateway_routes(gateway)
    _assert_https_edge_routes()

    named_identity = _named_gateway_identity(identities_expected)
    verify_session_cookie_scope(str(named_identity["email"]), run_password)
    with api_client(KRATOS_PUBLIC) as admin_browser:
        login(admin_browser, str(named_identity["email"]), run_password)
        admin_cookie = _session_cookie(admin_browser)
    _adopt_gateway_identities(by_identity, admin_cookie, str(named_identity[ID_FIELD]))
    _exercise_unresolved_invitations(prefix, str(named_identity[EMAIL_FIELD]))
    with api_client(OATHKEEPER_PROXY) as gateway:
        _assert_gateway_admin_routes(gateway, named_identity, admin_cookie)
        # The inventory also holds the inactive baseline, which has no application user.
        for expected_identity in (item for item in identities_expected if str(item.get("id")) in by_identity):
            identity = _gateway_identity_mapping(expected_identity, prefix, by_identity)
            cookie = _gateway_session_cookie(identity.identity_id, identity.email, run_password)
            _assert_gateway_identity_headers(gateway, cookie, identity)
            _assert_gateway_user_collection(gateway, cookie, identity)
            _exercise_native_bearer_session(identity, run_password)
            other_organization_id = _assert_gateway_profile_updates(gateway, cookie, identity, records)
            _assert_gateway_nonmember_selectors(gateway, cookie, identity, other_organization_id)

    print(json.dumps({"gateway": "pinned-v26.2.0", "public_rules": 4, "mapped_identities": 2, "spoof_checks": 2}))


def registration_restart(prefix: str) -> None:
    expected = expected_snapshot()
    with api_client(KRATOS_ADMIN) as admin, api_client(KRATOS_PUBLIC) as public:
        actual = managed_snapshot(admin, prefix)
        if actual != expected:
            fail("Kratos registration identities changed after isolated restart")
        named = next((item for item in actual if str(item["email"]).endswith("-named@example.com")), None)
        if named is None or login(public, str(named["email"]), password()) != named["id"]:
            fail("Kratos registered identity failed login after isolated restart")
        print(json.dumps({"identities": actual, "restart": "persisted"}))


def generate_jwks() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = dict(object_value(RSAAlgorithm.to_jwk(private_key, as_dict=True), "RSA JWK"))
    jwk.update({"kid": "generated-ory-validation", "alg": "RS256", "use": "sig"})
    print(json.dumps({"keys": [jwk]}, separators=(",", ":")))


PREFIXED_MODES: dict[str, Callable[[str], None]] = {
    "shared": shared_run,
    "shared-restart": shared_restart,
    "policy-fixture": capture_policy_fixture,
    "registration-duplicate": registration_duplicate,
    "registration": registration_run,
    "gateway": gateway_run,
    "registration-restart": registration_restart,
}
PLAIN_MODES: dict[str, Callable[[], None]] = {
    "jwks": generate_jwks,
    "ready": check_ready,
    "oathkeeper-alive": check_oathkeeper_alive,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=(*PLAIN_MODES, *PREFIXED_MODES))
    parser.add_argument("--prefix", default=os.environ.get("ORY_TEST_PREFIX", ""))
    args = parser.parse_args()
    if args.mode in PLAIN_MODES:
        PLAIN_MODES[args.mode]()
        return
    if not args.prefix or "@" in args.prefix:
        fail("A synthetic ORY_TEST_PREFIX is required")
    PREFIXED_MODES[args.mode](args.prefix)


if __name__ == "__main__":
    main()
