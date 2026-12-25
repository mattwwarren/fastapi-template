#!/usr/bin/env bash
set -euo pipefail

RUN_COMPOSE=false
if [[ "${1:-}" == "--run" ]]; then
  RUN_COMPOSE=true
  shift
  if [[ $# -eq 0 ]]; then
    echo "Usage: scripts/prepare-kratos.sh --run <compose arguments>" >&2
    exit 2
  fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
KRATOS_CONFIG_DIR="${KRATOS_CONFIG_DIR:-$PROJECT_ROOT/build/kratos}"
case "$KRATOS_CONFIG_DIR" in
  /*) ;;
  ./* | ../*) KRATOS_CONFIG_DIR="$PROJECT_ROOT/$KRATOS_CONFIG_DIR" ;;
  *)
    echo "KRATOS_CONFIG_DIR must be absolute or start with ./ or ../" >&2
    exit 2
    ;;
esac
# Symlinked ancestors (macOS /tmp) are fine; the directory and outputs are not.
KRATOS_CONFIG_DIR="${KRATOS_CONFIG_DIR%/}"
if [[ -L "$KRATOS_CONFIG_DIR" || ( -e "$KRATOS_CONFIG_DIR" && ! -d "$KRATOS_CONFIG_DIR" ) ]]; then
  echo "KRATOS_CONFIG_DIR must be a real directory, not a symlink or file" >&2
  exit 2
fi
mkdir -p "$KRATOS_CONFIG_DIR"
chmod 755 "$KRATOS_CONFIG_DIR"
export PROJECT_ROOT KRATOS_CONFIG_DIR
export KRATOS_LAUNCH_MODE="$RUN_COMPOSE"

uv run --no-project --with pyyaml python - <<'PY'
import base64
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

import yaml

root = Path(os.environ["PROJECT_ROOT"])
config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])


def mapping(value: object, description: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise SystemExit(f"Expected {description} to be a mapping")
    return value


required_runtime_inputs = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "SECRETS_COOKIE",
    "SECRETS_CIPHER",
    "OATHKEEPER_JWKS",
)
missing_runtime_inputs = [name for name in required_runtime_inputs if not os.environ.get(name)]
if missing_runtime_inputs:
    raise SystemExit(f"Missing required runtime input(s): {', '.join(missing_runtime_inputs)}")
if os.environ.get("KRATOS_LAUNCH_MODE") == "true":
    policy_token = os.environ.get("GATEWAY_POLICY_TOKEN", "")
    if len(policy_token) < 32 or policy_token.strip().lower() in {"changeme", "replace-me", "secret", "token"}:
        raise SystemExit("GATEWAY_POLICY_TOKEN must contain at least 32 non-placeholder characters")
    # The token is substituted into a quoted YAML scalar, so nothing in it may need escaping.
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", policy_token):
        raise SystemExit("GATEWAY_POLICY_TOKEN must use only RFC 3986 unreserved characters")
for name in ("POSTGRES_USER", "POSTGRES_PASSWORD"):
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", os.environ[name]):
        raise SystemExit(f"{name} must use RFC 3986 unreserved characters for the generated DSN")
if len(os.environ["SECRETS_COOKIE"]) < 32:
    raise SystemExit("SECRETS_COOKIE must contain at least 32 characters")
if len(os.environ["SECRETS_CIPHER"]) != 32:
    raise SystemExit("SECRETS_CIPHER must contain exactly 32 characters")
try:
    jwks = json.loads(os.environ["OATHKEEPER_JWKS"])
except json.JSONDecodeError as error:
    raise SystemExit("OATHKEEPER_JWKS must contain a private JWKS JSON object") from error
jwk_set = mapping(jwks, "OATHKEEPER_JWKS")
keys = jwk_set.get("keys")
if not isinstance(keys, list) or not keys or not any(
    isinstance(key, Mapping) and isinstance(key.get("d"), str) for key in keys
):
    raise SystemExit("OATHKEEPER_JWKS must contain at least one private signing key")

port = os.environ.get("KRATOS_PORT", "4433")
if not port.isdecimal() or not 1 <= int(port) <= 65535:
    raise SystemExit("KRATOS_PORT must be an integer from 1 to 65535")


# Copier renders this file, so the Go template opening braces are never written literally.
def go_action(body: str) -> str:
    return "{" "{ " + body + " }}"


def load_config_map(path: Path, expected_name: str) -> dict[str, str]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise SystemExit(f"Invalid ConfigMap YAML: {path.relative_to(root)}") from error
    config_map = mapping(document, f"ConfigMap {path.name}")
    metadata = mapping(config_map.get("metadata"), "ConfigMap metadata")
    data = mapping(config_map.get("data"), "ConfigMap data")
    if config_map.get("kind") != "ConfigMap" or metadata.get("name") != expected_name:
        raise SystemExit(f"Invalid ConfigMap identity: {path.relative_to(root)}")
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in data.items()):
        raise SystemExit(f"ConfigMap data must contain only string values: {path.relative_to(root)}")
    return dict(data)


def parse_yaml(contents: str, description: str) -> Mapping[str, object]:
    try:
        parsed = yaml.safe_load(contents)
    except yaml.YAMLError as error:
        raise SystemExit(f"Invalid {description} YAML") from error
    return mapping(parsed, description)


def write_output(path: Path, contents: str, mode: int = 0o644) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit(f"Output must be a regular file: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, mode)
    except OSError as error:
        raise SystemExit(f"Unable to create safe output file: {path.name}") from error
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(contents)
    path.chmod(mode)


kratos_data = load_config_map(root / "k8s/kratos-config.yaml", "kratos-config")
kratos_source = kratos_data.get("kratos.yaml")
if not isinstance(kratos_source, str):
    raise SystemExit("Kratos ConfigMap is missing kratos.yaml")
kratos_config = parse_yaml(kratos_source, "Kratos configuration")
if kratos_config.get("version") != "v26.2.0":
    raise SystemExit("Kratos ConfigMap must contain a v26.2.0 kratos.yaml")
if "dsn" in kratos_config or "secrets" in kratos_config:
    raise SystemExit("Kratos DSN and secrets must come from runtime environment settings")
if "env://" in kratos_source:
    raise SystemExit("Kratos ConfigMap must not contain literal environment-secret URIs")

selfservice = mapping(kratos_config.get("selfservice"), "Kratos selfservice configuration")
flows = mapping(selfservice.get("flows"), "Kratos selfservice flows")
registration = mapping(flows.get("registration"), "Kratos registration flow")
if registration.get("enabled") is not False or registration.get("style") != "profile_first":
    raise SystemExit("Shared Kratos configuration must disable profile-first registration")
methods = mapping(selfservice.get("methods"), "Kratos selfservice methods")
password_method = mapping(methods.get("password"), "Kratos password method")
if password_method.get("enabled") is not True:
    raise SystemExit("Kratos password login must remain enabled")
for flow_name in ("recovery", "verification"):
    contact_flow = mapping(flows.get(flow_name), f"Kratos {flow_name} flow")
    if contact_flow.get("enabled") is not True:
        raise SystemExit(f"Kratos {flow_name} must remain enabled")
registration_after = mapping(registration.get("after"), "Kratos registration after hooks")
password_after = mapping(registration_after.get("password"), "Kratos password hooks")
hooks = password_after.get("hooks")
if not isinstance(hooks, list) or not all(isinstance(hook, Mapping) for hook in hooks):
    raise SystemExit("Kratos password registration hooks must be a list of mappings")
webhooks = [hook for hook in hooks if hook.get("hook") == "web_hook"]
session_hooks = [hook for hook in hooks if hook.get("hook") == "session"]
if len(webhooks) != 1 or len(session_hooks) != 1:
    raise SystemExit("Expected one password registration web_hook and one session hook")
if hooks.index(webhooks[0]) >= hooks.index(session_hooks[0]):
    raise SystemExit("Password registration web_hook must precede the session hook")
webhook = mapping(webhooks[0].get("config"), "password registration web_hook config")
if (
    webhook.get("method") != "POST"
    or webhook.get("url")
    != "http://fastapi-template:8000/_admin/webhooks/kratos/registration"
):
    raise SystemExit("Password registration web_hook method or URL does not match the API")
body = webhook.get("body")
if not isinstance(body, str) or not body.startswith("base64://"):
    raise SystemExit("Password registration web_hook body must use base64://")
try:
    jsonnet_source = base64.b64decode(body.removeprefix("base64://"), validate=True).decode("utf-8")
except (ValueError, UnicodeDecodeError) as error:
    raise SystemExit("Password registration web_hook body is not strict base64 UTF-8") from error
if not jsonnet_source.strip():
    raise SystemExit("Password registration web_hook body is empty")

serve = mapping(kratos_config.get("serve"), "Kratos serve configuration")
public = mapping(serve.get("public"), "Kratos public serve configuration")
if public.get("base_url") != "http://localhost:4433/":
    raise SystemExit("Kratos must retain its loopback development public URL")
cors = mapping(public.get("cors"), "Kratos CORS configuration")
origins = cors.get("allowed_origins")
if (
    cors.get("enabled") is not True
    or cors.get("allow_credentials") is not True
    or not isinstance(origins, list)
    or not origins
    or not all(isinstance(origin, str) and origin != "*" for origin in origins)
):
    raise SystemExit("Kratos must use explicit credentialed browser origins")
if selfservice.get("allowed_return_urls") != origins:
    raise SystemExit("Kratos browser return allowlist must match its trusted origins")
default_return = selfservice.get("default_browser_return_url")
if default_return != f"{origins[0]}/":
    raise SystemExit("Kratos default browser return must use the primary trusted origin")
primary_origin = urlparse(str(origins[0]))
if primary_origin.scheme not in {"http", "https"} or not primary_origin.netloc:
    raise SystemExit("Kratos primary browser origin is malformed")
ui_urls = {
    "error": f"{origins[0]}/error",
    "settings": f"{origins[0]}/settings",
    "recovery": f"{origins[0]}/recovery",
    "verification": f"{origins[0]}/verification",
    "login": f"{origins[0]}/login",
    "registration": f"{origins[0]}/registration",
}
for flow_name, expected_url in ui_urls.items():
    flow = mapping(flows.get(flow_name), f"Kratos {flow_name} flow")
    if flow.get("ui_url") != expected_url:
        raise SystemExit(f"Kratos {flow_name} UI URL does not match its primary origin")
logout = mapping(flows.get("logout"), "Kratos logout flow")
logout_after = mapping(logout.get("after"), "Kratos logout after configuration")
if logout_after.get("default_browser_return_url") != f"{origins[0]}/login":
    raise SystemExit("Kratos logout must return to the primary login page")
session = mapping(kratos_config.get("session"), "Kratos session configuration")
cookie = mapping(session.get("cookie"), "Kratos cookie")
# v26.2.0 has no boolean session.cookie.secure key; `serve --dev` drops the Secure flag.
if "domain" in cookie or "secure" in cookie:
    raise SystemExit("Local Kratos cookies must be host-only with no secure override")
if cookie.get("same_site") != "Lax":
    raise SystemExit("Local Kratos cookies must retain the Lax same-site policy")
courier = mapping(kratos_config.get("courier"), "Kratos courier configuration")
smtp = mapping(courier.get("smtp"), "Kratos SMTP configuration")
if smtp.get("connection_uri") != "smtp://mailpit:1025/?disable_starttls=true":
    raise SystemExit("Kratos courier must use the isolated private Mailpit service")

identity_data = load_config_map(
    root / "k8s/kratos-identity-schema.yaml", "kratos-identity-schema"
)
identity_schema_source = identity_data.get("identity.schema.json")
if not isinstance(identity_schema_source, str):
    raise SystemExit("Identity schema ConfigMap is missing identity.schema.json")
try:
    identity_schema = json.loads(identity_schema_source)
except json.JSONDecodeError as error:
    raise SystemExit("Identity schema ConfigMap contains invalid JSON") from error
schema = mapping(identity_schema, "identity schema")
identity_config = mapping(kratos_config.get("identity"), "Kratos identity configuration")
schemas = identity_config.get("schemas")
if identity_config.get("default_schema_id") != "default" or not isinstance(schemas, list) or len(schemas) != 1:
    raise SystemExit("Kratos must retain one default identity schema")
schema_entry = mapping(schemas[0], "Kratos identity schema entry")
if schema_entry.get("id") != "default" or schema_entry.get("url") != "file:///etc/config/identity.schema.json":
    raise SystemExit("Kratos must load the default identity schema from its mounted file")
traits_root = mapping(schema.get("properties"), "identity properties")
traits = mapping(traits_root.get("traits"), "identity traits schema")
trait_properties = mapping(traits.get("properties"), "identity trait properties")
email = mapping(trait_properties.get("email"), "identity email trait")
email_extensions = mapping(email.get("ory.sh/kratos"), "identity email extensions")
credentials = mapping(email_extensions.get("credentials"), "identity email credentials")
password_credential = mapping(credentials.get("password"), "identity password credential")
if password_credential.get("identifier") is not True:
    raise SystemExit("Identity email must remain the password identifier")
if email_extensions.get("recovery") != {"via": "email"}:
    raise SystemExit("Identity email must remain the recovery address")
if email_extensions.get("verification") != {"via": "email"}:
    raise SystemExit("Identity email must remain the verification address")
required_traits = traits.get("required")
if not isinstance(required_traits, list) or "email" not in required_traits:
    raise SystemExit("Identity schema must require email")
name = mapping(trait_properties.get("name"), "optional identity name trait")
if "name" in required_traits or name.get("type") != "object":
    raise SystemExit("Identity name must remain optional and structured")

oathkeeper_data = load_config_map(root / "k8s/oathkeeper-config.yaml", "oathkeeper-config")
oathkeeper_source = oathkeeper_data.get("config.yaml")
if not isinstance(oathkeeper_source, str):
    raise SystemExit("Oathkeeper ConfigMap is missing config.yaml")
oathkeeper_config = parse_yaml(oathkeeper_source, "Oathkeeper configuration")
serve_config = mapping(oathkeeper_config.get("serve"), "Oathkeeper serve configuration")
proxy = mapping(serve_config.get("proxy"), "Oathkeeper proxy configuration")
api = mapping(serve_config.get("api"), "Oathkeeper API configuration")
if proxy.get("port") != 4455 or api.get("port") != 4456:
    raise SystemExit("Oathkeeper must expose its private proxy and API ports")
access_rules_config = mapping(oathkeeper_config.get("access_rules"), "Oathkeeper access rules configuration")
if access_rules_config.get("matching_strategy") != "regexp":
    raise SystemExit("Oathkeeper access rules must use regexp matching to keep rules disjoint")
if access_rules_config.get("repositories") != ["file:///etc/config/access-rules.yaml"]:
    raise SystemExit("Oathkeeper must load the mounted access-rules.yaml")
authenticators = mapping(oathkeeper_config.get("authenticators"), "Oathkeeper authenticators")
cookie_session = mapping(authenticators.get("cookie_session"), "Oathkeeper cookie_session")
cookie_session_config = mapping(cookie_session.get("config"), "Oathkeeper cookie_session config")
if cookie_session_config.get("check_session_url") != "http://kratos:4433/sessions/whoami":
    raise SystemExit("Oathkeeper must check sessions through the private Kratos service")
if (
    cookie_session_config.get("force_method") != "GET"
    or cookie_session_config.get("preserve_path") is not True
    or cookie_session_config.get("preserve_query") is not True
):
    raise SystemExit("Oathkeeper session checks must use GET and preserve the protected request path and query")
authorizers = mapping(oathkeeper_config.get("authorizers"), "Oathkeeper authorizers")
remote = mapping(authorizers.get("remote_json"), "Oathkeeper remote_json authorizer")
remote_config = mapping(remote.get("config"), "Oathkeeper remote_json config")
if remote_config.get("remote") != "http://fastapi-template:8000/_admin/internal/check-service":
    raise SystemExit("Oathkeeper policy endpoint must target the private API service")
if remote_config.get("payload") != "{}":
    raise SystemExit("Oathkeeper remote_json must retain its required empty global payload")
remote_headers = mapping(remote_config.get("headers"), "Oathkeeper remote_json headers")
policy_placeholder = "__GATEWAY_POLICY_TOKEN__"
if remote_headers.get("X-Gateway-Policy") != policy_placeholder or oathkeeper_source.count(policy_placeholder) != 1:
    raise SystemExit("Oathkeeper must use one runtime-only gateway policy token placeholder")
if remote_config.get("forward_response_headers_to_upstream") != []:
    raise SystemExit("Oathkeeper must not forward policy response headers")
subject_json = go_action("print .Subject | toJson")
mutators = mapping(oathkeeper_config.get("mutators"), "Oathkeeper mutators")
id_token = mapping(mutators.get("id_token"), "Oathkeeper id_token mutator")
id_token_config = mapping(id_token.get("config"), "Oathkeeper id_token config")
if id_token_config.get("jwks_url") != "file:///run/secrets/jwks.json":
    raise SystemExit("Oathkeeper signing key must use the runtime secret mount")
claims = id_token_config.get("claims")
if (
    not isinstance(claims, str)
    or f'"sub": {subject_json}' not in claims
    or '"aud": ["api"]' not in claims
    or f'"email": {go_action("print .Extra.identity.traits.email | toJson")}' not in claims
    or "org_id" in claims
    or f'"name": {go_action("with .Extra.identity.traits.name")}' not in claims
):
    raise SystemExit("Oathkeeper JWT claims must JSON-encode session values and preserve the audience")

rules_data = load_config_map(root / "k8s/oathkeeper-rules.yaml", "oathkeeper-rules")
rules_source = rules_data.get("access-rules.yaml")
if not isinstance(rules_source, str):
    raise SystemExit("Oathkeeper rules ConfigMap is missing access-rules.yaml")
try:
    parsed_rules = yaml.safe_load(rules_source)
except yaml.YAMLError as error:
    raise SystemExit("Oathkeeper access rules contain invalid YAML") from error
if not isinstance(parsed_rules, list) or not parsed_rules:
    raise SystemExit("Oathkeeper access rules must be a non-empty list")
expected_rule_ids = {
    "public:health",
    "public:ping",
    "public:docs",
    "public:openapi",
    "admin:block-external",
    "internal:block-metrics",
    "authenticated:api",
    "authenticated:api-socket",
}
rule_ids = [rule.get("id") for rule in parsed_rules if isinstance(rule, Mapping)]
if (
    len(rule_ids) != len(parsed_rules)
    or not all(isinstance(rule_id, str) for rule_id in rule_ids)
    or set(rule_ids) != expected_rule_ids
    or len(set(rule_ids)) != len(rule_ids)
):
    raise SystemExit("Oathkeeper rules must contain the complete unique reference rule inventory")
rules_by_id = {rule["id"]: mapping(rule, "Oathkeeper access rule") for rule in parsed_rules}
for rule in parsed_rules:
    rule_map = mapping(rule, "Oathkeeper access rule")
    upstream = rule_map.get("upstream")
    if upstream is not None:
        upstream_url = mapping(upstream, "Oathkeeper upstream").get("url")
        if upstream_url != "http://fastapi-template:8000":
            raise SystemExit("Oathkeeper upstream must use the private API service port")
    for name, configured in (
        ("authenticator", authenticators),
        ("authorizer", authorizers),
        ("mutator", mutators),
    ):
        if name == "authorizer":
            authorizer = rule_map.get("authorizer")
            handlers = [authorizer] if authorizer is not None else []
        else:
            handlers = rule_map.get(f"{name}s")
        if not isinstance(handlers, list):
            raise SystemExit(f"Oathkeeper rule {name} handlers must be a list")
        for handler in handlers:
            handler_map = mapping(handler, f"Oathkeeper {name} handler")
            key = handler_map.get("handler")
            if not isinstance(key, str) or key not in configured:
                raise SystemExit(f"Oathkeeper rule refers to an unknown {name} handler")
            if mapping(configured[key], f"Oathkeeper {name} definition").get("enabled") is not True:
                raise SystemExit(f"Oathkeeper {name} handler is disabled")
protected_rules = {
    "authenticated:api",
    "authenticated:api-socket",
}
for rule in parsed_rules:
    rule_map = mapping(rule, "Oathkeeper access rule")
    if rule_map.get("id") not in protected_rules:
        continue
    authorizer = mapping(rule_map.get("authorizer"), "Oathkeeper policy authorizer")
    config = mapping(authorizer.get("config"), "Oathkeeper rule policy config")
    payload = config.get("payload")
    if (
        authorizer.get("handler") != "remote_json"
        or not isinstance(payload, str)
        or f'"subject": {subject_json}' not in payload
        or '"service_id": "api"' not in payload
        or any(selector in payload for selector in ("X-Selected-Org", "X-User-ID", "X-Service-ID"))
    ):
        raise SystemExit("Protected Oathkeeper rules must bind verified subject to fixed api service")
    if payload != mapping(
        next(item for item in parsed_rules if item["id"] == "authenticated:api"),
        "API Oathkeeper rule",
    )["authorizer"]["config"]["payload"]:
        raise SystemExit("Protected Oathkeeper rules must use one service policy payload")
admin_rule = next(rule for rule in parsed_rules if rule["id"] == "admin:block-external")
if mapping(admin_rule.get("authorizer"), "Oathkeeper admin authorizer").get("handler") != "deny":
    raise SystemExit("Oathkeeper administrative deny rule must stay enabled")
metrics_rule = next(rule for rule in parsed_rules if rule["id"] == "internal:block-metrics")
if mapping(metrics_rule.get("authorizer"), "Oathkeeper metrics authorizer").get("handler") != "deny":
    raise SystemExit("Oathkeeper metrics deny rule must stay enabled")
if "upstream" in admin_rule:
    raise SystemExit("Oathkeeper administrative deny rule must not forward to the application")
admin_match = mapping(admin_rule.get("match"), "Oathkeeper admin match")
if admin_match.get("url") != "http://<[^/]+>/_admin<(/.*)?>" or admin_match.get("methods") != [
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "OPTIONS",
    "HEAD",
]:
    raise SystemExit("Oathkeeper must deny every administrative HTTP method on the private callback paths")
for rule_id in ("public:health", "public:ping", "public:docs", "public:openapi"):
    public_rule = rules_by_id[rule_id]
    public_mutators = public_rule.get("mutators")
    if not isinstance(public_mutators, list):
        raise SystemExit("Public Oathkeeper rules must have a header mutator")
    header_mutator = next(
        (
            mapping(item, "Oathkeeper public mutator")
            for item in public_mutators
            if isinstance(item, Mapping) and item.get("handler") == "header"
        ),
        None,
    )
    if header_mutator is None:
        raise SystemExit("Public Oathkeeper rules must clear caller identity headers")
    header_config = mapping(header_mutator.get("config"), "Oathkeeper public header config")
    headers = mapping(header_config.get("headers"), "Oathkeeper public header values")
    if headers.get("X-User-ID") != "" or headers.get("X-Email") != "":
        raise SystemExit("Every public Oathkeeper rule must clear caller identity headers")
# Deny by default: the catch-all owns every path that no other rule names.
protected_url = r"http://<[^/]+>/<(?!(?:health$|ping$|openapi\.json$|(?:docs|metrics|_admin|ws/socket\.io)(?:/|$))).*>"
if mapping(rules_by_id["authenticated:api"].get("match"), "Oathkeeper protected match").get("url") != protected_url:
    raise SystemExit("Oathkeeper protected rule must cover every path not owned by another rule")
for rule_id in ("authenticated:api", "authenticated:api-socket"):
    protected_rule = rules_by_id[rule_id]
    protected_authenticators = protected_rule.get("authenticators")
    protected_mutators = protected_rule.get("mutators")
    if (
        not isinstance(protected_authenticators, list)
        or [mapping(item, "Oathkeeper protected authenticator").get("handler") for item in protected_authenticators]
        != ["cookie_session"]
    ):
        raise SystemExit("Oathkeeper protected rules must authenticate with the Kratos session cookie")
    if (
        not isinstance(protected_mutators, list)
        or [mapping(item, "Oathkeeper protected mutator").get("handler") for item in protected_mutators]
        != ["id_token", "header"]
    ):
        raise SystemExit("Oathkeeper protected rules must issue the bearer JWT and replace identity headers")
    protected_header = mapping(protected_mutators[1], "Oathkeeper protected header mutator")
    protected_header_config = mapping(protected_header.get("config"), "Oathkeeper protected header config")
    protected_headers = mapping(protected_header_config.get("headers"), "Oathkeeper protected header values")
    if (
        protected_headers.get("X-User-ID") != go_action("print .Subject")
        or protected_headers.get("X-Email") != go_action("print .Extra.identity.traits.email")
        or protected_headers.get("X-User-Role") != ""
        or protected_headers.get("X-Service-ID") != ""
    ):
        raise SystemExit("Oathkeeper protected rules must replace identity headers from the Kratos session")

postgres_data = load_config_map(root / "k8s/postgres-init-configmap.yaml", "postgres-init")
postgres_init = postgres_data.get("init.sql")
if not isinstance(postgres_init, str) or "CREATE DATABASE kratos" not in postgres_init:
    raise SystemExit("Postgres init ConfigMap must create the Kratos database")

kratos_config = dict(kratos_config)
serve = dict(serve)
public = dict(public)
# localhost, not 127.0.0.1: browser cookies must be same-site with the UI origin.
public["base_url"] = f"http://localhost:{port}/"
serve["public"] = public
admin = mapping(serve.get("admin"), "Kratos admin serve configuration")
serve["admin"] = {**admin, "base_url": "http://kratos:4434"}
kratos_config["serve"] = serve
password_methods = mapping(selfservice.get("methods"), "Kratos methods")
password_method = mapping(password_methods.get("password"), "Kratos password method")
password_config = dict(mapping(password_method.get("config", {}), "Kratos password config"))
password_config["haveibeenpwned_enabled"] = False
password_method = {**password_method, "config": password_config}
selfservice = dict(selfservice)
selfservice["methods"] = {**password_methods, "password": password_method}
kratos_config["selfservice"] = selfservice

packages = [
    path
    for path in root.iterdir()
    if path.is_dir()
    and (path / "main.py").is_file()
    and (path / "core" / "logging.yaml").is_file()
]
if len(packages) != 1 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", packages[0].name):
    raise SystemExit("Expected exactly one importable application package at project root")
compose_source = yaml.safe_load((root / "compose.kratos.yaml").read_text(encoding="utf-8"))
compose_services = mapping(mapping(compose_source, "Compose file").get("services"), "Compose services")
app_service = mapping(compose_services.get("fastapi-template"), "Compose application service")
app_environment = mapping(app_service.get("environment"), "Compose application environment")
oathkeeper_service = mapping(compose_services.get("oathkeeper"), "Compose Oathkeeper service")
if "ports" in app_service or "ports" in oathkeeper_service:
    raise SystemExit("The application and Oathkeeper proxy must remain private to the Compose network")
if app_environment.get("PROJECT_SLUG") != packages[0].name:
    raise SystemExit("Compose PROJECT_SLUG must name the application package")
if app_environment.get("KRATOS_ADMIN_URL") != "http://kratos:4434":
    raise SystemExit("Compose must configure the private Kratos admin origin")
if app_environment.get("GATEWAY_POLICY_TOKEN") != "${GATEWAY_POLICY_TOKEN:?Set GATEWAY_POLICY_TOKEN}":
    raise SystemExit("Compose must pass the policy token only to the policy host")
compose_secrets = mapping(mapping(compose_source, "Compose file").get("secrets"), "Compose secrets")
if mapping(compose_secrets.get("oathkeeper-runtime-config"), "Oathkeeper runtime config secret").get(
    "environment"
) != "OATHKEEPER_RUNTIME_CONFIG":
    raise SystemExit("Oathkeeper runtime config must be an environment-backed secret")
if (
    app_environment.get("TRUST_GATEWAY_IDENTITY_HEADERS") != "true"
    or app_environment.get("OATHKEEPER_JWKS_URL") != "http://oathkeeper:4456/.well-known/jwks.json"
    or app_environment.get("OATHKEEPER_ISSUER") != "http://oathkeeper:4456/"
    or app_environment.get("OATHKEEPER_AUDIENCE") != "api"
):
    raise SystemExit("The private reference app must opt into gateway identity and JWT trust")

write_output(config_dir / "kratos.yaml", yaml.safe_dump(kratos_config, sort_keys=False))
write_output(config_dir / "kratos.json", json.dumps(kratos_config, indent=2) + "\n")
write_output(config_dir / "identity.schema.json", json.dumps(identity_schema, indent=2) + "\n")
write_output(config_dir / "oathkeeper.yaml", oathkeeper_source, mode=0o644)
write_output(config_dir / "access-rules.yaml", rules_source, mode=0o644)
write_output(config_dir / "access-rules.json", json.dumps(parsed_rules, indent=2) + "\n")
write_output(config_dir / "init.sql", postgres_init.rstrip() + "\n", mode=0o644)
status_stream = sys.stderr if os.environ.get("KRATOS_LAUNCH_MODE") == "true" else sys.stdout
print(f"Prepared validated Ory configs in {config_dir}", file=status_stream)
PY

if [[ "$RUN_COMPOSE" == true ]]; then
  export OATHKEEPER_RUNTIME_CONFIG
  OATHKEEPER_RUNTIME_CONFIG="$(uv run --no-project --with pyyaml python - <<'PY'
import os
from pathlib import Path

source = Path(os.environ["KRATOS_CONFIG_DIR"]) / "oathkeeper.yaml"
placeholder = "__GATEWAY_POLICY_TOKEN__"
configuration = source.read_text(encoding="utf-8")
token = os.environ["GATEWAY_POLICY_TOKEN"]
if configuration.count(placeholder) != 1:
    raise SystemExit("Oathkeeper runtime token placeholder is missing or duplicated")
print(configuration.replace(placeholder, token), end="")
PY
)"
  exec docker compose -f "$PROJECT_ROOT/compose.kratos.yaml" "$@"
fi
