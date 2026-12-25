#!/usr/bin/env python3
"""Exercise the generated Ory stack without writing credentials to disk."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

type JsonObject = dict[str, object]
HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NO_CONTENT = 204
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_REDIRECTS = {302, 303, 307, 308}
MIN_TEST_PASSWORD_LENGTH = 16
EXPECTED_REGISTRATION_IDENTITIES = 3


@dataclass(frozen=True)
class RegistrationContext:
    admin: httpx.Client
    prefix: str
    previous: list[JsonObject]


KRATOS_PUBLIC = "http://kratos:4433"
KRATOS_ADMIN = "http://kratos:4434"
OATHKEEPER_API = "http://oathkeeper:4456"
APP_API = "http://127.0.0.1:8000"
RETURN_TO_FORBIDDEN = "self_service_flow_return_to_forbidden"
# Synthetic addresses use example.com: the app's EmailStr rejects the .invalid TLD.
MAILPIT_API = "http://mailpit:8025"
MAIL_DELIVERY_SECONDS = 30


def fail(message: str) -> NoReturn:
    raise SystemExit(message)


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
    return httpx.Client(base_url=base_url, timeout=httpx.Timeout(8.0), follow_redirects=False)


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
    rule_id = rule.get("id")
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
    policy_payload = _rule_policy_payload(authorizer_map.get("config"), label)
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
    traits = identity.get("traits")
    if isinstance(traits, dict):
        traits["email"] = f"policy-{alias}@example.com"
        name = traits.get("name")
        if isinstance(name, dict):
            traits["name"] = {key: "<redacted>" for key in name}


def _redact_identity_addresses(identity: JsonObject, alias: str) -> None:
    for address_key in ("verifiable_addresses", "recovery_addresses"):
        addresses = identity.get(address_key)
        if isinstance(addresses, list):
            for address in addresses:
                if isinstance(address, dict) and isinstance(address.get("value"), str):
                    address["value"] = f"policy-{alias}@example.com"


def _redact_identity_credentials(identity: JsonObject, alias: str) -> None:
    credentials = identity.get("credentials")
    if isinstance(credentials, dict):
        for credential in credentials.values():
            if isinstance(credential, dict):
                identifiers = credential.get("identifiers")
                if isinstance(identifiers, list):
                    credential["identifiers"] = [f"policy-{alias}@example.com" for _ in identifiers]
                config = credential.get("config")
                if isinstance(config, dict):
                    credential["config"] = {key: "<redacted>" for key in config}


def redacted_identity(identity: Mapping[str, object], alias: str) -> JsonObject:
    """Keep the pinned admin response shape while replacing identity values."""
    redacted = json.loads(json.dumps(identity))
    if not isinstance(redacted, dict):
        fail("Kratos identity response is malformed")
    _redact_identity_traits(redacted, alias)
    _redact_identity_addresses(redacted, alias)
    _redact_identity_credentials(redacted, alias)
    redacted["id"] = f"00000000-0000-4000-8000-00000000000{alias}"
    return redacted


def capture_policy_fixture(prefix: str) -> None:
    """Capture redacted responses from the pinned Kratos admin endpoint."""
    aliases = {"active": "named", "unverified": "no-name", "inactive": "inactive"}
    with api_client(KRATOS_ADMIN) as admin:
        inventory = managed_snapshot(admin, prefix)
        result: JsonObject = {}
        for alias, suffix in aliases.items():
            email = f"{prefix}-{suffix}@example.com"
            summary = next((item for item in inventory if item.get("email") == email), None)
            if summary is None or not isinstance(summary.get("id"), str):
                fail("Pinned Kratos policy fixture identity is missing")
            response = admin.get(f"/admin/identities/{summary['id']}", params={"include_credential": "password"})
            if response.status_code != HTTP_OK:
                fail("Pinned Kratos policy fixture lookup failed")
            identity = object_value(json_response(response, "Kratos policy fixture"), "Kratos policy fixture")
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=(
            "jwks",
            "ready",
            "oathkeeper-alive",
            "shared",
            "shared-restart",
            "policy-fixture",
            "registration-duplicate",
            "registration",
            "registration-restart",
        ),
    )
    parser.add_argument("--prefix", default=os.environ.get("ORY_TEST_PREFIX", ""))
    args = parser.parse_args()
    if args.mode == "jwks":
        generate_jwks()
        return
    if args.mode == "ready":
        check_ready()
        return
    if args.mode == "oathkeeper-alive":
        check_oathkeeper_alive()
        return
    if not args.prefix or "@" in args.prefix:
        fail("A synthetic ORY_TEST_PREFIX is required")
    if args.mode == "shared":
        shared_run(args.prefix)
    elif args.mode == "shared-restart":
        shared_restart(args.prefix)
    elif args.mode == "policy-fixture":
        capture_policy_fixture(args.prefix)
    elif args.mode == "registration-duplicate":
        registration_duplicate(args.prefix)
    elif args.mode == "registration":
        registration_run(args.prefix)
    else:
        registration_restart(args.prefix)


if __name__ == "__main__":
    main()
