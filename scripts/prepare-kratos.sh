#!/usr/bin/env bash
set -euo pipefail

RUN_COMPOSE=false
COMPOSE_ARGS=()
if [[ "${1:-}" == "--run" ]]; then
  RUN_COMPOSE=true
  shift
  if [[ $# -eq 0 ]]; then
    echo "Usage: scripts/prepare-kratos.sh --run <compose arguments>" >&2
    exit 2
  fi
  COMPOSE_ARGS=("$@")
  # The launcher starts the local stack, so it accepts only the reference destinations.
  set -- --reference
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
if [[ "${1:-}" == "--render-prepared-runtime" ]]; then
  shift
  if [[ $# -ne 0 ]]; then
    echo "Usage: scripts/prepare-kratos.sh --render-prepared-runtime" >&2
    exit 2
  fi
  uv run --no-project --with pyyaml python - <<'PY'
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

import yaml

REFERENCE_WEBHOOK_URL = "http://machine-api:8000/_admin/webhooks/kratos/registration"
PLACEHOLDER = "__KRATOS_REGISTRATION_TOKEN__"


def mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise SystemExit("Prepared Kratos callback configuration is invalid")
    return value


source = (Path(os.environ["KRATOS_CONFIG_DIR"]) / "kratos.yaml").read_text(encoding="utf-8")
if source.count(PLACEHOLDER) != 1:
    raise SystemExit("Prepared Kratos callback must contain one registration token placeholder")
try:
    config = yaml.safe_load(source)
except yaml.YAMLError:
    raise SystemExit("Prepared Kratos callback configuration is invalid") from None
selfservice = mapping(mapping(config).get("selfservice"))
flows = mapping(selfservice.get("flows"))
registration = mapping(flows.get("registration"))
registration_after = mapping(registration.get("after"))
password_after = mapping(registration_after.get("password"))
hooks = password_after.get("hooks")
if not isinstance(hooks, list):
    raise SystemExit("Prepared Kratos password registration hooks are invalid")
webhooks = [hook for hook in hooks if isinstance(hook, Mapping) and hook.get("hook") == "web_hook"]
session_hooks = [hook for hook in hooks if isinstance(hook, Mapping) and hook.get("hook") == "session"]
if len(webhooks) != 1 or len(session_hooks) != 1 or hooks.index(webhooks[0]) >= hooks.index(session_hooks[0]):
    raise SystemExit("Prepared Kratos registration hook order is invalid")
webhook = mapping(webhooks[0].get("config"))
if set(webhook) != {"url", "method", "body", "response", "auth"}:
    raise SystemExit("Prepared Kratos callback defines a competing header source")
if webhook.get("url") != REFERENCE_WEBHOOK_URL or webhook.get("method") != "POST":
    raise SystemExit("Prepared Kratos callback destination or method is invalid")
response = mapping(webhook.get("response"))
if response.get("ignore") is not False:
    raise SystemExit("Prepared Kratos callback must fail on an unsuccessful response")
auth = mapping(webhook.get("auth"))
auth_config = mapping(auth.get("config"))
if (
    auth.get("type") != "api_key"
    or set(auth_config) != {"in", "name", "value"}
    or auth_config.get("in") != "header"
    or auth_config.get("name") != "X-Kratos-Registration"
    or auth_config.get("value") != PLACEHOLDER
):
    raise SystemExit("Prepared Kratos callback auth structure is invalid")
token = os.environ.get("KRATOS_REGISTRATION_TOKEN", "")
policy_token = os.environ.get("GATEWAY_POLICY_TOKEN", "")
if (
    len(token) < 32
    or len(set(token)) < 8
    or token == PLACEHOLDER
    or token == policy_token
    or re.fullmatch(r"[A-Za-z0-9._~-]+", token) is None
):
    raise SystemExit("KRATOS_REGISTRATION_TOKEN is invalid")
auth_config = dict(auth_config)
auth_config["value"] = token
auth = dict(auth)
auth["config"] = auth_config
webhook = dict(webhook)
webhook["auth"] = auth
hook = dict(mapping(webhooks[0]))
hook["config"] = webhook
hooks[hooks.index(webhooks[0])] = hook
runtime_config = yaml.safe_dump(config, sort_keys=False)
if PLACEHOLDER in runtime_config or runtime_config.count(token) != 1 or webhook.get("url") != REFERENCE_WEBHOOK_URL:
    raise SystemExit("Kratos runtime callback did not preserve the validated destination")
sys.stdout.write(runtime_config)
PY
  exit $?
fi
export KRATOS_LAUNCH_MODE="$RUN_COMPOSE"

run_prepare() {
uv run --no-project --with pyyaml --with cryptography python - "$@" <<'PY'
import argparse
import ast
import base64
import copy
import datetime
import ipaddress
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

import yaml
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

root = Path(os.environ["PROJECT_ROOT"])
config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])

REFERENCE_PUBLIC_BASE_URL = "https://ory-gateway.test:8444/"
REFERENCE_FRONTEND_ORIGIN = "https://ory-gateway.test:8443"
REFERENCE_ADMIN_BASE_URL = "http://kratos-admin:4434"
REFERENCE_WEBHOOK_URL = "http://machine-api:8000/_admin/webhooks/kratos/registration"
REFERENCE_SESSION_URL = "http://kratos:4433/sessions/whoami"
REFERENCE_POLICY_URL = "http://machine-api:8000/_admin/internal/check-service"
REFERENCE_UPSTREAM_URL = "http://fastapi-template:8000"
REFERENCE_SMTP_URI = "smtp://mailpit:1025/?disable_starttls=true"
PUBLIC_RULE_URLS = {
    "http://<[^/]+>/health",
    "http://<[^/]+>/ping",
    "http://<[^/]+>/docs<(/.*)?>",
    "http://<[^/]+>/openapi.json",
}
MIN_POLICY_TOKEN_LENGTH = 32
MIN_POLICY_TOKEN_DISTINCT_CHARACTERS = 8
WEAK_POLICY_TOKENS = {"changeme", "change-me", "replace-me", "secret", "token", "development"}
ADMIN_RULE_URL = "http://<[^/]+>/_admin<(/.*)?>"
METRICS_RULE_URL = "http://<[^/]+>/metrics<(/.*)?>"
SOCKET_RULE_URL = "http://<[^/]+>/ws/socket.io<(/.*)?>"
# Another upstream owns one literal path, which is also its service ID.
UPSTREAM_RULE_PATTERN = re.compile(re.escape("http://<[^/]+>/") + r"([a-z][a-z0-9-]{0,62})" + re.escape("<(/.*)?>"))
APPLICATION_SERVICE_ID = "api"
METHOD_COVERAGE_MESSAGE = "Oathkeeper protected rules must cover every supported HTTP method"
USER_ID_HEADER = "X-User-ID"
EMAIL_HEADER = "X-Email"
FIRST_NAME_HEADER = "X-Name-First"
LAST_NAME_HEADER = "X-Name-Last"
SERVICE_ID_HEADER = "X-Service-ID"
LAUNCH_MODE_VARIABLE = "KRATOS_LAUNCH_MODE"
POLICY_CALLER_VARIABLE = "GATEWAY_POLICY_TOKEN"
REGISTRATION_CALLER_VARIABLE = "KRATOS_REGISTRATION_TOKEN"
REGISTRATION_TOKEN_PLACEHOLDER = "__KRATOS_REGISTRATION_TOKEN__"
PROTECTED_RULE_PREFIX = "http://<[^/]+>/<((?:"
PROTECTED_RULE_SUFFIX = ")(?:/.*)?)>"
RESERVED_PROTECTED_PREFIXES = {"_admin", "metrics", "health", "ping", "docs", "openapi.json"}
RESERVED_UPSTREAM_NAMES = RESERVED_PROTECTED_PREFIXES | {APPLICATION_SERVICE_ID, "ws"}

parser = argparse.ArgumentParser(description="Validate and prepare Ory ConfigMaps")
parser.add_argument("--reference", action="store_true", help="require isolated reference-stack destinations")
options = parser.parse_args()


def mapping(value: object, description: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise SystemExit(f"Expected {description} to be a mapping")
    return value


def compose_environment(value: object, description: str) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return mapping(value, description)
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        normalized: dict[str, object] = {}
        for entry in value:
            name, separator, setting = entry.partition("=")
            if not name or name in normalized:
                raise SystemExit(f"{description} has an invalid or duplicate environment entry")
            normalized[name] = setting if separator else None
        return normalized
    if value is None:
        return {}
    raise SystemExit(f"Expected {description} to be a mapping or list of strings")


def valid_host(host: str) -> bool:
    if not host or "*" in host:
        return False
    if ":" in host:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True
    dns_host = host[:-1] if host.endswith(".") else host
    if not dns_host or len(dns_host) > 253:
        return False
    label_pattern = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    return all(re.fullmatch(label_pattern, label) is not None for label in dns_host.split("."))


def normalized_http_host(host: str) -> str:
    normalized = host.rstrip(".").casefold()
    try:
        return ipaddress.ip_address(normalized).compressed
    except ValueError:
        return normalized


def parse_url(value: object, description: str, schemes: set[str]) -> SplitResult:
    if not isinstance(value, str) or not value or "*" in value:
        raise SystemExit(f"{description} must be a safe absolute URL")
    if any(ord(character) <= 32 or ord(character) == 127 for character in value):
        raise SystemExit(f"{description} must not contain whitespace or control characters")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise SystemExit(f"{description} has an invalid host or port") from error
    if parsed.scheme not in schemes or not parsed.netloc:
        raise SystemExit(f"{description} must use an allowed URL scheme and a host")
    if parsed.netloc.endswith(":"):
        raise SystemExit(f"{description} has an invalid host or port")
    if parsed.username is not None or parsed.password is not None:
        raise SystemExit(f"{description} must not contain credentials")
    if not valid_host(parsed.hostname or ""):
        raise SystemExit(f"{description} must contain a valid host")
    if port is not None and not 1 <= port <= 65535:
        raise SystemExit(f"{description} port must be from 1 to 65535")
    if parsed.query or parsed.fragment or "?" in value or "#" in value:
        raise SystemExit(f"{description} must not contain a query or fragment")
    return parsed


def validate_http_origin(value: object, description: str, *, allow_root_path: bool) -> str:
    parsed = parse_url(value, description, {"http", "https"})
    if parsed.path not in ({"", "/"} if allow_root_path else {""}):
        raise SystemExit(f"{description} must be an origin without a path")
    return str(value)


def validate_http_endpoint(value: object, description: str, expected_path: str) -> str:
    parsed = parse_url(value, description, {"http", "https"})
    if parsed.path != expected_path:
        raise SystemExit(f"{description} must use its required callback path")
    return str(value)


def validate_browser_origin(value: object) -> str:
    parsed = parse_url(value, "Kratos browser origin", {"https"})
    host_pattern = (
        r"(?:localhost|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)"
    )
    if parsed.path or re.fullmatch(host_pattern, parsed.hostname or "") is None:
        raise SystemExit("Kratos browser origins must be explicit HTTPS origins")
    if ":" in parsed.netloc:
        port_text = parsed.netloc.rsplit(":", maxsplit=1)[1]
        port_pattern = r"(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])"
        if re.fullmatch(port_pattern, port_text) is None:
            raise SystemExit("Kratos browser origin port must match the Copier range from 1 to 65535")
    return str(value)


def validate_smtp_uri(value: object) -> str:
    if value == REFERENCE_SMTP_URI:
        return REFERENCE_SMTP_URI
    # Kratos uses smtp:// for STARTTLS and smtps:// for implicit TLS.
    parsed = parse_url(value, "Kratos SMTP relay", {"smtp", "smtps"})
    if parsed.path not in {"", "/"}:
        raise SystemExit("Kratos SMTP relay must not contain a path")
    return str(value)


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
private_signing_keys = [
    mapping(key, "OATHKEEPER_JWKS key")
    for key in keys
    if isinstance(key, Mapping)
    and key.get("kty") == "RSA"
    and key.get("alg") == "RS256"
    and key.get("use") == "sig"
    and isinstance(key.get("kid"), str)
    and key.get("kid")
    and isinstance(key.get("d"), str)
] if isinstance(keys, list) else []
if not private_signing_keys:
    raise SystemExit("OATHKEEPER_JWKS must contain an RSA RS256 private signing key with use sig and a kid")
signing_kids = [key["kid"] for key in private_signing_keys]
if len(signing_kids) != len(set(signing_kids)):
    raise SystemExit("OATHKEEPER_JWKS signing key kids must be unique")

if os.environ.get(LAUNCH_MODE_VARIABLE) == "true":
    policy_token = os.environ.get(POLICY_CALLER_VARIABLE, "")
    registration_token = os.environ.get(REGISTRATION_CALLER_VARIABLE, "")
    # The same bounds the application applies at startup.
    if (
        len(policy_token) < MIN_POLICY_TOKEN_LENGTH
        or len(set(policy_token)) < MIN_POLICY_TOKEN_DISTINCT_CHARACTERS
        or policy_token.strip().lower() in WEAK_POLICY_TOKENS
    ):
        raise SystemExit("GATEWAY_POLICY_TOKEN must contain at least 32 non-placeholder characters")
    # The token is substituted into a quoted YAML scalar, so nothing in it may need escaping.
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", policy_token):
        raise SystemExit("GATEWAY_POLICY_TOKEN must use only RFC 3986 unreserved characters")
    if (
        len(registration_token) < 32
        or len(set(registration_token)) < 8
        or registration_token == REGISTRATION_TOKEN_PLACEHOLDER
        or registration_token == policy_token
    ):
        raise SystemExit("KRATOS_REGISTRATION_TOKEN is invalid")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", registration_token):
        raise SystemExit("KRATOS_REGISTRATION_TOKEN must use only RFC 3986 unreserved characters")

port = os.environ.get("KRATOS_PORT", "8444")
if not port.isdecimal() or not 1 <= int(port) <= 65535:
    raise SystemExit("KRATOS_PORT must be an integer from 1 to 65535")
edge_port = os.environ.get("ORY_EDGE_PORT", "8443")
if not edge_port.isdecimal() or not 1 <= int(edge_port) <= 65535:
    raise SystemExit("ORY_EDGE_PORT must be an integer from 1 to 65535")


# Copier renders this file, so the Go template opening braces are never written literally.
def go_action(body: str) -> str:
    return "{" "{ " + body + " }}"


def load_config_map(path: Path, expected_name: str) -> dict[str, str]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raise SystemExit(f"Invalid ConfigMap YAML: {path.relative_to(root)}") from None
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
    except yaml.YAMLError:
        raise SystemExit(f"Invalid {description} YAML") from None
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
if set(webhook) != {"url", "method", "body", "response", "auth"}:
    raise SystemExit("Password registration web_hook must not define competing header sources")
if webhook.get("method") != "POST":
    raise SystemExit("Password registration web_hook must use POST")
response = mapping(webhook.get("response"), "password registration web_hook response")
if response.get("ignore") is not False:
    raise SystemExit("Password registration web_hook must fail on an unsuccessful response")
auth = mapping(webhook.get("auth"), "password registration web_hook auth")
if auth.get("type") != "api_key":
    raise SystemExit("Password registration web_hook must use API-key authentication")
auth_config = mapping(auth.get("config"), "password registration web_hook API-key config")
if (
    set(auth_config) != {"in", "name", "value"}
    or auth_config.get("in") != "header"
    or auth_config.get("name") != "X-Kratos-Registration"
    or auth_config.get("value") != REGISTRATION_TOKEN_PLACEHOLDER
    or kratos_source.count(REGISTRATION_TOKEN_PLACEHOLDER) != 1
):
    raise SystemExit("Password registration web_hook must use one registration-token header placeholder")
webhook_url = validate_http_endpoint(
    webhook.get("url"), "Password registration web_hook URL", "/_admin/webhooks/kratos/registration"
)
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
raw_public_base_url = public.get("base_url")
public_base_url = (
    REFERENCE_PUBLIC_BASE_URL
    if raw_public_base_url == "http://localhost:4433/"
    else validate_http_origin(raw_public_base_url, "Kratos public base URL", allow_root_path=True)
)
if not public_base_url.startswith("https://"):
    raise SystemExit("Kratos public base URL must use HTTPS")
admin = mapping(serve.get("admin"), "Kratos admin serve configuration")
admin_base_url = validate_http_origin(
    admin.get("base_url"), "Kratos admin base URL", allow_root_path=True
)
cors = mapping(public.get("cors"), "Kratos CORS configuration")
origin_values = cors.get("allowed_origins")
if (
    cors.get("enabled") is not True
    or cors.get("allow_credentials") is not True
    or not isinstance(origin_values, list)
    or not origin_values
):
    raise SystemExit("Kratos must use explicit credentialed browser origins")
if origin_values == ["http://localhost:5173"]:
    origins = [REFERENCE_FRONTEND_ORIGIN]
else:
    origins = [validate_browser_origin(origin) for origin in origin_values]
if origins == [REFERENCE_FRONTEND_ORIGIN] and selfservice.get("allowed_return_urls") == ["http://localhost:5173"]:
    selfservice = dict(selfservice)
    selfservice["allowed_return_urls"] = [REFERENCE_FRONTEND_ORIGIN]
    selfservice["default_browser_return_url"] = f"{REFERENCE_FRONTEND_ORIGIN}/"
    flows = dict(flows)
    for flow_name in ("error", "settings", "recovery", "verification", "login", "registration"):
        flow_config = dict(mapping(flows.get(flow_name), f"Kratos {flow_name} flow"))
        flow_config["ui_url"] = f"{REFERENCE_FRONTEND_ORIGIN}/{flow_name}"
        flows[flow_name] = flow_config
    logout_config = dict(mapping(flows.get("logout"), "Kratos logout flow"))
    logout_after = dict(mapping(logout_config.get("after"), "Kratos logout after"))
    logout_after["default_browser_return_url"] = f"{REFERENCE_FRONTEND_ORIGIN}/login"
    logout_config["after"] = logout_after
    flows["logout"] = logout_config
    selfservice["flows"] = flows
if selfservice.get("allowed_return_urls") != origins:
    raise SystemExit("Kratos browser return allowlist must match its trusted origins")
default_return = selfservice.get("default_browser_return_url")
if default_return != f"{origins[0]}/":
    raise SystemExit("Kratos default browser return must use the primary trusted origin")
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
if cookie.get("same_site") not in ("Lax", "Strict"):
    raise SystemExit("Kratos cookies must use the host-only Lax or Strict same-site policy")
courier = mapping(kratos_config.get("courier"), "Kratos courier configuration")
smtp = mapping(courier.get("smtp"), "Kratos SMTP configuration")
smtp_uri = validate_smtp_uri(smtp.get("connection_uri"))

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
if access_rules_config.get("repositories") != ["file:///etc/config/access-rules.yaml"]:
    raise SystemExit("Oathkeeper must load the mounted access-rules.yaml")
authenticators = mapping(oathkeeper_config.get("authenticators"), "Oathkeeper authenticators")
cookie_session = mapping(authenticators.get("cookie_session"), "Oathkeeper cookie_session")
cookie_session_config = mapping(cookie_session.get("config"), "Oathkeeper cookie_session config")
session_url = validate_http_endpoint(
    cookie_session_config.get("check_session_url"),
    "Oathkeeper session check URL",
    "/sessions/whoami",
)
if (
    cookie_session_config.get("force_method") != "GET"
    or cookie_session_config.get("preserve_path") is not True
    or cookie_session_config.get("preserve_query") is not True
):
    raise SystemExit("Oathkeeper session checks must use GET and preserve the protected request path and query")
bearer_token = mapping(authenticators.get("bearer_token"), "Oathkeeper bearer_token")
bearer_config = mapping(bearer_token.get("config"), "Oathkeeper bearer_token config")
if (
    bearer_token.get("enabled") is not True
    or bearer_config.get("check_session_url") != session_url
    or bearer_config.get("token_from") != {"header": "Authorization"}
    # prefix matches the token after "Bearer " is stripped, so any value narrows it.
    or "prefix" in bearer_config
    or bearer_config.get("force_method") != "GET"
    or bearer_config.get("preserve_path") is not True
    or bearer_config.get("preserve_query") is not True
    or bearer_config.get("subject_from") != "identity.id"
):
    raise SystemExit("Oathkeeper bearer_token must validate opaque Kratos sessions through whoami")
if access_rules_config.get("matching_strategy") != "regexp":
    raise SystemExit("Oathkeeper access rules must use regexp matching to keep rules disjoint")
authorizers = mapping(oathkeeper_config.get("authorizers"), "Oathkeeper authorizers")
remote = mapping(authorizers.get("remote_json"), "Oathkeeper remote_json authorizer")
remote_config = mapping(remote.get("config"), "Oathkeeper remote_json config")
policy_url = validate_http_endpoint(
    remote_config.get("remote"),
    "Oathkeeper policy endpoint",
    "/_admin/internal/check-service",
)
for description, endpoint in (("Kratos registration callback", webhook_url), ("Oathkeeper policy endpoint", policy_url)):
    if normalized_http_host(urlsplit(endpoint).hostname or "") in {"fastapi-template", "operator-api"}:
        raise SystemExit(f"{description} must target the private machine listener, not a customer or operator listener")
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
    or '"iss": "http://oathkeeper:4456/"' not in claims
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


def protected_prefixes(url: str) -> list[str] | None:
    if not url.startswith(PROTECTED_RULE_PREFIX) or not url.endswith(PROTECTED_RULE_SUFFIX):
        return None
    alternatives = url[len(PROTECTED_RULE_PREFIX) : -len(PROTECTED_RULE_SUFFIX)]
    prefixes = alternatives.split("|")
    # Why: the gateway reads each prefix as a regex, while the checks below compare literal text.
    prefix_pattern = r"[A-Za-z0-9_][A-Za-z0-9_~-]*"
    if not prefixes or any(re.fullmatch(prefix_pattern, prefix) is None for prefix in prefixes):
        return None
    if len(set(prefixes)) != len(prefixes):
        raise SystemExit("Oathkeeper protected route prefixes must be unique")
    if any(prefix.casefold() in RESERVED_PROTECTED_PREFIXES for prefix in prefixes):
        raise SystemExit("Oathkeeper protected rules must exclude public, admin, and metrics paths")
    return prefixes


ROUTE_METHOD_NAMES = frozenset({"get", "post", "put", "patch", "delete", "options", "head"})


def refuse_inventory(reason: str) -> SystemExit:
    return SystemExit(f"Oathkeeper route inventory {reason}; see 'Adding an API router' in docs/DEPLOYMENT.md")


def include_router_calls(tree: ast.Module) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "include_router"
    ]


def is_router_name(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "router"


def router_assignments(tree: ast.Module) -> list[tuple[ast.expr, ast.expr | None]]:
    """Return the target and value of each module-level `router = ...` with that single target."""
    assigned: list[tuple[ast.expr, ast.expr | None]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            assigned.append((node.targets[0], node.value))
        elif isinstance(node, ast.AnnAssign):
            assigned.append((node.target, node.value))
    return [(target, value) for target, value in assigned if is_router_name(target)]


def router_prefix(tree: ast.Module, module_name: str) -> str:
    """Return the literal prefix of a module's `router = APIRouter(...)`, refusing every other form."""
    assigned = [value for _, value in router_assignments(tree)]
    call = assigned[0] if len(assigned) == 1 else None
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "APIRouter":
        raise refuse_inventory(f"requires one `router = APIRouter(...)` in api/{module_name}.py")
    prefix = ""
    for keyword in call.keywords:
        if keyword.arg is not None and keyword.arg != "prefix":
            continue
        value = keyword.value
        if keyword.arg is None or not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            raise refuse_inventory(f"requires a literal string APIRouter prefix in api/{module_name}.py")
        prefix = value.value
    return prefix


def verb_decorators(tree: ast.Module) -> list[tuple[str, ast.Call]]:
    """Return each `@router.<verb>` decorator, the only registrations the inventory reads."""
    return [
        (decorator.func.attr, decorator)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and is_router_name(decorator.func.value)
        and decorator.func.attr in ROUTE_METHOD_NAMES
    ]


def uses_router_elsewhere(tree: ast.Module, permitted: list[ast.expr]) -> bool:
    """Report any reference to a `router` beyond the permitted nodes, whatever it does with it."""
    allowed = {id(node) for node in permitted} | {id(target) for target, _ in router_assignments(tree)}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and "router" in (node.name, node.asname):
            return True
        named = is_router_name(node) or (isinstance(node, ast.Attribute) and node.attr == "router")
        if named and id(node) not in allowed:
            return True
    return False


def registered_api_routes() -> dict[str, set[str]]:
    """Read included API router decorators to bind Oathkeeper coverage to FastAPI."""
    api_root = root / "fastapi_template" / "api"
    routes_tree = ast.parse((api_root / "routes.py").read_text(encoding="utf-8"))
    if router_prefix(routes_tree, "routes"):
        raise refuse_inventory("does not support a prefix on the APIRouter in api/routes.py")
    included: set[str] = set()
    permitted: list[ast.expr] = []
    for call in include_router_calls(routes_tree):
        argument = call.args[0] if len(call.args) == 1 and not call.keywords else None
        if not (
            isinstance(argument, ast.Attribute) and argument.attr == "router" and isinstance(argument.value, ast.Name)
        ):
            raise refuse_inventory(
                "supports only `router.include_router(<module>.router)` without other arguments in api/routes.py"
            )
        included.add(argument.value.id)
        if isinstance(call.func, ast.Attribute) and is_router_name(call.func.value):
            permitted += [call.func.value, argument]
    if uses_router_elsewhere(routes_tree, permitted):
        raise refuse_inventory(
            "does not support a route registered on the APIRouter in api/routes.py, or any other use of `router` there"
        )

    inventory: dict[str, set[str]] = {}
    for module_name in included:
        module_path = api_root / f"{module_name}.py"
        if not module_path.is_file():
            raise refuse_inventory(f"found no module file api/{module_name}.py for an included router")
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        if include_router_calls(tree):
            raise refuse_inventory(f"does not support a nested include_router in api/{module_name}.py")
        prefix = router_prefix(tree, module_name)
        decorators = verb_decorators(tree)
        references = [decorator.func.value for _, decorator in decorators if isinstance(decorator.func, ast.Attribute)]
        if uses_router_elsewhere(tree, references):
            raise refuse_inventory(
                f"registers routes only with `@router.<method>` decorators in api/{module_name}.py "
                "and supports no other use of `router` there"
            )

        for verb, decorator in decorators:
            method = verb.upper()
            keyword_paths = [keyword.value for keyword in decorator.keywords if keyword.arg == "path"]
            path_arg = next(iter([*decorator.args[:1], *keyword_paths]), None)
            if not isinstance(path_arg, ast.Constant) or not isinstance(path_arg.value, str):
                raise SystemExit("Oathkeeper route inventory requires literal router paths")
            path = f"{prefix}{path_arg.value}" or "/"
            first_segment = path.strip("/").split("/", maxsplit=1)[0]
            if first_segment in {"health", "ping"}:
                continue
            inventory.setdefault(first_segment, set()).add(method)

    if not inventory:
        raise SystemExit("FastAPI router inventory is empty")
    inventory["redoc"] = {"GET"}
    return inventory


def require_simple_handler(reference: object, expected: str, description: str) -> None:
    handler = mapping(reference, description)
    if set(handler) != {"handler"} or handler.get("handler") != expected:
        raise SystemExit(f"{description} must use the {expected} handler without a per-rule override")


def require_enabled_handler(definitions: Mapping[str, object], name: str, description: str) -> None:
    definition = mapping(definitions.get(name), description)
    if definition.get("enabled") is not True:
        raise SystemExit(f"{description} is disabled")


rule_maps = [mapping(rule, "Oathkeeper access rule") for rule in parsed_rules]
rule_ids = [rule.get("id") for rule in rule_maps]
if (
    not all(isinstance(rule_id, str) and rule_id.strip() and rule_id == rule_id.strip() for rule_id in rule_ids)
    or len(set(rule_ids)) != len(rule_ids)
):
    raise SystemExit("Oathkeeper rule IDs must be unique nonblank strings")

rule_keys = {"id", "match", "upstream", "authenticators", "authorizer", "mutators", "errors"}
all_handler_groups = (
    ("authenticators", authenticators),
    ("authorizer", authorizers),
    ("mutators", mutators),
)
errors_config = mapping(oathkeeper_config.get("errors"), "Oathkeeper errors configuration")
error_definitions = mapping(errors_config.get("handlers"), "Oathkeeper error handlers")
public_seen: set[str] = set()
protected_seen: set[str] = set()
public_rules: list[Mapping[str, object]] = []
admin_rules: list[Mapping[str, object]] = []
metrics_rules: list[Mapping[str, object]] = []
socket_rules: list[Mapping[str, object]] = []
protected_rules: list[Mapping[str, object]] = []
upstream_urls: list[str] = []
# Rule ID to the service an upstream rule must bind; every other protected rule binds the application.
rule_services: dict[object, str] = {}
route_inventory = registered_api_routes()
route_prefixes = set(route_inventory)
supported_methods = set().union(*route_inventory.values())
every_method = supported_methods | {"OPTIONS", "HEAD"}
admin_methods = every_method | {"PUT"}

for rule in rule_maps:
    if not set(rule).issubset(rule_keys):
        raise SystemExit("Oathkeeper access rule contains an unsupported per-rule override")
    rule_match = mapping(rule.get("match"), "Oathkeeper rule match")
    if set(rule_match) != {"url", "methods"}:
        raise SystemExit("Oathkeeper rule match must contain only URL and methods")
    match_url = rule_match.get("url")
    methods_for_rule = rule_match.get("methods")
    if not isinstance(match_url, str) or not isinstance(methods_for_rule, list):
        raise SystemExit("Oathkeeper rule match URL and methods must be explicit")
    if not all(isinstance(method, str) for method in methods_for_rule) or len(set(methods_for_rule)) != len(
        methods_for_rule
    ):
        raise SystemExit("Oathkeeper rule methods must be unique strings")

    if match_url in PUBLIC_RULE_URLS:
        if methods_for_rule != ["GET"] or match_url in public_seen:
            raise SystemExit("Oathkeeper public routes must be unique GET matches")
        public_seen.add(match_url)
        public_rules.append(rule)
    elif match_url == ADMIN_RULE_URL:
        if set(methods_for_rule) != admin_methods:
            raise SystemExit("Oathkeeper administrative deny rule must cover every supported HTTP method")
        admin_rules.append(rule)
    elif match_url == METRICS_RULE_URL:
        if set(methods_for_rule) != {"GET", "HEAD", "OPTIONS"}:
            raise SystemExit("Oathkeeper metrics deny rule must cover every read method")
        metrics_rules.append(rule)
    elif match_url == SOCKET_RULE_URL:
        if set(methods_for_rule) != {"GET", "POST"}:
            raise SystemExit("Oathkeeper socket rule must cover polling and upgrade requests")
        socket_rules.append(rule)
        protected_rules.append(rule)
    elif upstream_match := UPSTREAM_RULE_PATTERN.fullmatch(match_url):
        service = upstream_match[1]
        if service in RESERVED_UPSTREAM_NAMES or service in rule_services.values():
            raise SystemExit("Oathkeeper upstream rules must each own one unreserved literal path")
        if not supported_methods <= set(methods_for_rule) <= every_method:
            raise SystemExit(METHOD_COVERAGE_MESSAGE)
        rule_services[rule.get("id")] = service
        protected_rules.append(rule)
    else:
        prefixes = protected_prefixes(match_url)
        if prefixes is None:
            raise SystemExit("Oathkeeper rule contains an unrecognized or overly broad route match")
        if set(methods_for_rule) != supported_methods:
            raise SystemExit(METHOD_COVERAGE_MESSAGE)
        if protected_seen.intersection(prefixes):
            raise SystemExit("Oathkeeper protected rules overlap on a route prefix")
        protected_seen.update(prefixes)
        protected_rules.append(rule)

    for group_name, definitions in all_handler_groups:
        if group_name == "authorizer":
            references = [rule.get("authorizer")]
        else:
            references = rule.get(group_name)
        if not isinstance(references, list):
            raise SystemExit(f"Oathkeeper rule {group_name} handlers must be a list")
        for reference in references:
            reference_map = mapping(reference, f"Oathkeeper {group_name} handler")
            handler_name = reference_map.get("handler")
            if not isinstance(handler_name, str):
                raise SystemExit(f"Oathkeeper rule {group_name} handler name must be a string")
            require_enabled_handler(definitions, handler_name, f"Oathkeeper {group_name} handler {handler_name}")

    error_references = rule.get("errors", [])
    if not isinstance(error_references, list):
        raise SystemExit("Oathkeeper rule errors must be a list")
    for error_reference in error_references:
        error_handler = mapping(error_reference, "Oathkeeper rule error handler")
        error_name = error_handler.get("handler")
        if not isinstance(error_name, str) or set(error_handler) != {"handler"}:
            raise SystemExit("Oathkeeper rule errors must not override handler configuration")
        require_enabled_handler(error_definitions, error_name, f"Oathkeeper error handler {error_name}")

    if match_url not in {ADMIN_RULE_URL, METRICS_RULE_URL}:
        upstream = mapping(rule.get("upstream"), "Oathkeeper rule upstream")
        if not set(upstream).issubset({"url", "preserve_host", "strip_path"}):
            raise SystemExit("Oathkeeper upstream contains an unsupported per-rule override")
        if upstream.get("preserve_host", False) is not False or upstream.get("strip_path", "") != "":
            raise SystemExit("Oathkeeper upstream must preserve the reference host and path behavior")
        upstream_url = validate_http_origin(upstream.get("url"), "Oathkeeper upstream URL", allow_root_path=True)
        if normalized_http_host(urlsplit(upstream_url).hostname or "") in {"machine-api", "operator-api"}:
            raise SystemExit("Public Oathkeeper proxy rules must not target private machine or operator listeners")
        upstream_urls.append(upstream_url)

def normalized_http_origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(value)
    hostname = normalized_http_host(parsed.hostname or "")
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    return parsed.scheme.casefold(), hostname, port


customer_origins = {normalized_http_origin(url) for url in upstream_urls}
for description, endpoint in (("Kratos registration callback", webhook_url), ("Oathkeeper policy endpoint", policy_url)):
    if normalized_http_origin(endpoint) in customer_origins:
        raise SystemExit(f"{description} must not share a customer upstream origin")

if shared := sorted(set(rule_services.values()) & (protected_seen | route_prefixes)):
    raise SystemExit(f"Oathkeeper upstream rules must not overlap an application prefix: {', '.join(shared)}")
if public_seen != PUBLIC_RULE_URLS or len(admin_rules) != 1 or not protected_rules:
    raise SystemExit("Oathkeeper rules must cover public routes, deny admin, and protect application routes")
if len(metrics_rules) != 1:
    raise SystemExit("Oathkeeper metrics deny rule must stay enabled")
# The routers are the inventory: a prefix no rule names stays closed, and a rule may name no other.
if len(socket_rules) != 1 or protected_seen != route_prefixes:
    missing = ", ".join(sorted(route_prefixes - protected_seen)) or "none"
    unknown = ", ".join(sorted(protected_seen - route_prefixes)) or "none"
    raise SystemExit(
        "Oathkeeper must cover every registered protected route prefix and both socket transports "
        f"(missing from the rules: {missing}; not served by a router: {unknown})"
    )

identity_headers = dict.fromkeys(
    (USER_ID_HEADER, EMAIL_HEADER, FIRST_NAME_HEADER, LAST_NAME_HEADER, "X-User-Role", SERVICE_ID_HEADER), ""
)
blank_identity_headers = identity_headers | {"Authorization": "", "Cookie": "", "X-Session-Token": ""}


def name_header(part: str) -> str:
    return (
        go_action("with .Extra.identity.traits.name")
        + go_action(f"with .{part}")
        + go_action("print .")
        + go_action("end")
        + go_action("end")
    )


session_identity_headers = identity_headers | {
    USER_ID_HEADER: go_action("print .Subject"),
    EMAIL_HEADER: go_action("print .Extra.identity.traits.email"),
    FIRST_NAME_HEADER: name_header("first"),
    LAST_NAME_HEADER: name_header("last"),
    "Cookie": "",
    "X-Session-Token": "",
}
upstream_identity_headers = session_identity_headers | {"Authorization": ""}

for public_rule in public_rules:
    public_authenticators = public_rule.get("authenticators")
    if not isinstance(public_authenticators, list) or len(public_authenticators) != 1:
        raise SystemExit("Public Oathkeeper rules must use only the noop authenticator")
    require_simple_handler(public_authenticators[0], "noop", "Oathkeeper public authenticator")
    require_simple_handler(public_rule.get("authorizer"), "allow", "Oathkeeper public authorizer")
    public_mutators = public_rule.get("mutators")
    if not isinstance(public_mutators, list) or len(public_mutators) != 1:
        raise SystemExit("Public Oathkeeper rules must have one identity-clearing header mutator")
    header_mutator = mapping(public_mutators[0], "Oathkeeper public header mutator")
    if set(header_mutator) != {"handler", "config"} or header_mutator.get("handler") != "header":
        raise SystemExit("Public Oathkeeper rules must use the header mutator without an override")
    header_config = mapping(header_mutator.get("config"), "Oathkeeper public header config")
    if set(header_config) != {"headers"}:
        raise SystemExit("Public Oathkeeper header configuration must contain only identity headers")
    headers = mapping(header_config.get("headers"), "Oathkeeper public header values")
    if dict(headers) != blank_identity_headers:
        raise SystemExit("Every public Oathkeeper rule must clear caller identity headers")
    if "errors" in public_rule and public_rule["errors"] != [{"handler": "json"}]:
        raise SystemExit("Public Oathkeeper rule errors must use the enabled JSON handler")

for description, deny_rule in (("admin", admin_rules[0]), ("metrics", metrics_rules[0])):
    if "upstream" in deny_rule:
        raise SystemExit(f"Oathkeeper {description} deny rule must not forward to the application")
    deny_authenticators = deny_rule.get("authenticators")
    if not isinstance(deny_authenticators, list) or len(deny_authenticators) != 1:
        raise SystemExit(f"Oathkeeper {description} deny rule must use only the noop authenticator")
    require_simple_handler(deny_authenticators[0], "noop", f"Oathkeeper {description} authenticator")
    require_simple_handler(deny_rule.get("authorizer"), "deny", f"Oathkeeper {description} authorizer")
    deny_mutators = deny_rule.get("mutators")
    if not isinstance(deny_mutators, list) or len(deny_mutators) != 1:
        raise SystemExit(f"Oathkeeper {description} deny rule must use only the noop mutator")
    require_simple_handler(deny_mutators[0], "noop", f"Oathkeeper {description} mutator")
    if deny_rule.get("errors") != [{"handler": "json"}]:
        raise SystemExit(f"Oathkeeper {description} deny rule must use the JSON error handler")

policy_payloads: set[str] = set()
for protected_rule in protected_rules:
    protected_authenticators = protected_rule.get("authenticators")
    if not isinstance(protected_authenticators, list) or len(protected_authenticators) != 2:
        raise SystemExit("Oathkeeper protected rules must support both Kratos cookie and bearer sessions")
    require_simple_handler(protected_authenticators[0], "cookie_session", "Oathkeeper cookie authenticator")
    require_simple_handler(protected_authenticators[1], "bearer_token", "Oathkeeper bearer authenticator")
    authorizer = mapping(protected_rule.get("authorizer"), "Oathkeeper protected authorizer")
    if authorizer.get("handler") != "remote_json":
        raise SystemExit("Oathkeeper protected authorizer must use the remote_json handler")
    policy_config = mapping(authorizer.get("config"), "Oathkeeper rule policy config")
    payload = policy_config.get("payload")
    service = rule_services.get(protected_rule.get("id"), APPLICATION_SERVICE_ID)
    # The payload is the only setting a rule may set: the endpoint and token stay global.
    if (
        set(authorizer) != {"handler", "config"}
        or set(policy_config) != {"payload"}
        or not isinstance(payload, str)
        or f'"subject": {subject_json}' not in payload
        or f'"service_id": "{service}"' not in payload
        or payload.count('"service_id"') != 1
        or any(selector in payload for selector in ("X-Selected-Org", USER_ID_HEADER, SERVICE_ID_HEADER))
    ):
        raise SystemExit("Protected Oathkeeper rules must bind verified subject to their own literal service")
    if service == APPLICATION_SERVICE_ID:
        policy_payloads.add(payload)
    protected_mutators = protected_rule.get("mutators")
    if service == APPLICATION_SERVICE_ID:
        if not isinstance(protected_mutators, list) or len(protected_mutators) != 2:
            raise SystemExit("Oathkeeper protected rules must issue and then sanitize identity")
        require_simple_handler(protected_mutators[0], "id_token", "Oathkeeper protected token mutator")
        protected_header = mapping(protected_mutators[1], "Oathkeeper protected header mutator")
        if set(protected_header) != {"handler", "config"} or protected_header.get("handler") != "header":
            raise SystemExit("Oathkeeper protected rules must replace identity headers")
    else:
        if not isinstance(protected_mutators, list) or len(protected_mutators) != 1:
            raise SystemExit("Oathkeeper upstream rules must use one sanitized identity header mutator")
        protected_header = mapping(protected_mutators[0], "Oathkeeper upstream header mutator")
        if set(protected_header) != {"handler", "config"} or protected_header.get("handler") != "header":
            raise SystemExit("Oathkeeper upstream rules must use one sanitized identity header mutator")
    protected_header_config = mapping(protected_header.get("config"), "Oathkeeper protected header config")
    if set(protected_header_config) != {"headers"}:
        raise SystemExit("Oathkeeper protected header configuration must contain only identity headers")
    protected_headers = mapping(protected_header_config.get("headers"), "Oathkeeper protected header values")
    if service != APPLICATION_SERVICE_ID and (
        protected_headers.get("Authorization") != "" or protected_headers.get("Cookie") != ""
    ):
        raise SystemExit("Oathkeeper upstream rules must clear Authorization and Cookie")
    expected_headers = session_identity_headers if service == APPLICATION_SERVICE_ID else upstream_identity_headers
    if dict(protected_headers) != expected_headers:
        raise SystemExit("Oathkeeper protected rules must replace identity headers from the Kratos session")
    if protected_rule.get("errors") != [{"handler": "json"}]:
        raise SystemExit("Oathkeeper protected rules must use the JSON error handler")

if len(policy_payloads) != 1:
    raise SystemExit("Protected Oathkeeper rules must use one service policy payload")

reference_inputs = (
    public_base_url == REFERENCE_PUBLIC_BASE_URL
    and admin_base_url == REFERENCE_ADMIN_BASE_URL
    and webhook_url == REFERENCE_WEBHOOK_URL
    and session_url == REFERENCE_SESSION_URL
    and policy_url == REFERENCE_POLICY_URL
    and smtp_uri == REFERENCE_SMTP_URI
    and cookie.get("same_site") == "Lax"
    and "domain" not in cookie
    and "secure" not in cookie
    and all(upstream_url == REFERENCE_UPSTREAM_URL for upstream_url in upstream_urls)
)
if options.reference and not reference_inputs:
    raise SystemExit("--reference requires the isolated Compose service addresses and local cookie policy")

postgres_data = load_config_map(root / "k8s/postgres-init-configmap.yaml", "postgres-init")
postgres_init = postgres_data.get("init.sql")
if not isinstance(postgres_init, str) or "CREATE DATABASE kratos" not in postgres_init:
    raise SystemExit("Postgres init ConfigMap must create the Kratos database")

kratos_config = dict(kratos_config)
serve = dict(serve)
public = dict(public)
if public_base_url == REFERENCE_PUBLIC_BASE_URL:
    public["base_url"] = f"https://ory-gateway.test:{port}/"
    cors_config = dict(cors)
    cors_config["allowed_origins"] = (
        [f"https://ory-gateway.test:{edge_port}"] if origins == [REFERENCE_FRONTEND_ORIGIN] else origins
    )
    public["cors"] = cors_config
serve["public"] = public
if admin_base_url == REFERENCE_ADMIN_BASE_URL:
    admin = {**admin, "base_url": "http://kratos:4434"}
serve["admin"] = admin
kratos_config["serve"] = serve
password_methods = mapping(selfservice.get("methods"), "Kratos methods")
password_method = mapping(password_methods.get("password"), "Kratos password method")
password_config = dict(mapping(password_method.get("config", {}), "Kratos password config"))
if "haveibeenpwned_enabled" in password_config and not isinstance(password_config["haveibeenpwned_enabled"], bool):
    raise SystemExit("Kratos password breach-check setting must be a boolean")
if reference_inputs and "haveibeenpwned_enabled" not in password_config:
    password_config["haveibeenpwned_enabled"] = False
password_method = {**password_method, "config": password_config}
selfservice = dict(selfservice)
selfservice["methods"] = {**password_methods, "password": password_method}
if origins == [REFERENCE_FRONTEND_ORIGIN]:
    runtime_origin = f"https://ory-gateway.test:{edge_port}"
    selfservice["allowed_return_urls"] = [runtime_origin]
    selfservice["default_browser_return_url"] = f"{runtime_origin}/"
    runtime_flows = dict(flows)
    for flow_name in ("error", "settings", "recovery", "verification", "login", "registration"):
        flow_config = dict(mapping(runtime_flows.get(flow_name), f"Kratos {flow_name} flow"))
        flow_config["ui_url"] = f"{runtime_origin}/{flow_name}"
        runtime_flows[flow_name] = flow_config
    logout_config = dict(logout)
    logout_after_config = dict(logout_after)
    logout_after_config["default_browser_return_url"] = f"{runtime_origin}/login"
    logout_config["after"] = logout_after_config
    runtime_flows["logout"] = logout_config
    selfservice["flows"] = runtime_flows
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
operator_service = mapping(compose_services.get("operator-api"), "Compose operator service")
operator_environment = compose_environment(operator_service.get("environment"), "Compose operator environment")
machine_service = mapping(compose_services.get("machine-api"), "Compose machine service")
machine_environment = mapping(machine_service.get("environment"), "Compose machine environment")
oathkeeper_service = mapping(compose_services.get("oathkeeper"), "Compose Oathkeeper service")
kratos_service = mapping(compose_services.get("kratos"), "Compose Kratos service")
edge_service = mapping(compose_services.get("ory-edge"), "Compose HTTPS edge service")
ui_service = mapping(compose_services.get("ory-ui"), "Compose private static UI service")
edge_ports = edge_service.get("ports")
if (
    any(
        "ports" in service
        for service in (app_service, operator_service, machine_service, oathkeeper_service, kratos_service, ui_service)
    )
    or not isinstance(edge_ports, list)
    or len(edge_ports) != 2
    or any(not isinstance(port_mapping, str) or not port_mapping.startswith("127.0.0.1:") for port_mapping in edge_ports)
):
    raise SystemExit("Only the HTTPS edge may publish loopback ports; application and Ory services stay private")
if any("volumes" in service for service in (app_service, operator_service, machine_service)):
    raise SystemExit("Public, operator, and machine API services must not mount Ory runtime configuration")
kratos_command = kratos_service.get("command")
if kratos_command != ["serve", "-c", "/run/secrets/kratos.yaml", "--watch-courier"]:
    raise SystemExit("Compose Kratos must serve the rendered runtime configuration without development mode")
kratos_volumes = kratos_service.get("volumes", [])
if not isinstance(kratos_volumes, list) or any(
    isinstance(volume, str) and volume.endswith(":/etc/config/kratos.yaml:ro") for volume in kratos_volumes
):
    raise SystemExit("Compose Kratos must not mount the prepared config as its runtime config")
if edge_service.get("image") != "haproxy:3.2.29-alpine":
    raise SystemExit("Compose must pin the HAProxy edge image")
edge_source = (root / "scripts/ory-edge.cfg").read_text(encoding="utf-8")
if any(edge_source.count(f"bind :{marker} ssl") != 1 for marker in ("__ORY_EDGE_PORT__", "__KRATOS_PORT__")):
    raise SystemExit("HAProxy edge listeners must use the two runtime TLS ports")
if edge_source.count("__TRUSTED_ORIGINS__") != 2:
    raise SystemExit("HAProxy edge must check exact origins on both TLS listeners")
if app_environment.get("PROJECT_SLUG") != packages[0].name:
    raise SystemExit("Compose PROJECT_SLUG must name the application package")
if operator_environment.get("PROJECT_SLUG") != packages[0].name or machine_environment.get("PROJECT_SLUG") != packages[0].name:
    raise SystemExit("All API listeners must use the rendered application package")
if (
    "command" in app_service
    or any("entrypoint" in service for service in (app_service, operator_service, machine_service))
    or app_service.get("image") != operator_service.get("image")
    or app_service.get("image") != machine_service.get("image")
    or operator_service.get("command") != ["sh", "scripts/start.sh", "operator"]
    or machine_service.get("command") != ["sh", "scripts/start.sh", "machine"]
    or operator_service.get("profiles") != ["console"]
):
    raise SystemExit("Compose listener targets must use the image public target and fixed private factory commands without entrypoint overrides")
if (
    app_environment.get("TRUST_GATEWAY_IDENTITY_HEADERS") != "true"
    or app_environment.get("OATHKEEPER_JWKS_URL") != "http://oathkeeper:4456/.well-known/jwks.json"
    or app_environment.get("OATHKEEPER_ISSUER") != "http://oathkeeper:4456/"
    or app_environment.get("OATHKEEPER_AUDIENCE") != APPLICATION_SERVICE_ID
    or app_environment.get("CORS_ALLOWED_ORIGINS") != "${CORS_ALLOWED_ORIGINS:-https://ory-gateway.test:${ORY_EDGE_PORT:-8443}}"
):
    raise SystemExit("The public reference app must opt into gateway identity and JWT trust")

if app_environment.get("KRATOS_ADMIN_URL") != "http://kratos:4434" or "KRATOS_ADMIN_URL" not in machine_environment:
    raise SystemExit("Public and machine services must receive the Kratos origin for their own checks")
if any(key in app_environment or key in operator_environment for key in (POLICY_CALLER_VARIABLE, REGISTRATION_CALLER_VARIABLE)):
    raise SystemExit("Callback credentials must stay out of public and operator environments")
if (
    machine_environment.get("KRATOS_ADMIN_URL") != "http://kratos:4434"
    or machine_environment.get(POLICY_CALLER_VARIABLE) != "${GATEWAY_POLICY_TOKEN:?Set GATEWAY_POLICY_TOKEN}"
    or machine_environment.get(REGISTRATION_CALLER_VARIABLE)
    != "${KRATOS_REGISTRATION_TOKEN:?Set KRATOS_REGISTRATION_TOKEN}"
    or "KRATOS_ADMIN_URL" in operator_environment
):
    raise SystemExit("Only the machine service may receive both callback credentials and Kratos authority")


def network_names(service: Mapping[str, object]) -> set[str]:
    if "network_mode" in service:
        raise SystemExit("Compose network_mode overrides prevent reliable private listener network isolation")
    networks = service.get("networks")
    if networks is None:
        return {"default"}
    if isinstance(networks, list) and all(isinstance(name, str) for name in networks):
        return set(networks)
    if isinstance(networks, Mapping) and all(isinstance(name, str) for name in networks):
        return set(networks)
    raise SystemExit("Compose service network membership is invalid")


postgres_service = mapping(compose_services.get("postgres"), "Compose Postgres service")
network_config = mapping(mapping(compose_source, "Compose file").get("networks"), "Compose networks")
if any(mapping(network_config.get(name), f"Compose {name} network").get("internal") is not True for name in ("operator-internal", "machine-internal")):
    raise SystemExit("Compose private listener networks must be internal")
if (
    network_names(operator_service) != {"operator-internal"}
    or network_names(machine_service) != {"machine-internal"}
    or network_names(app_service) != {"default"}
    or network_names(postgres_service) != {"default", "operator-internal", "machine-internal"}
    or network_names(edge_service) != {"default"}
    or network_names(kratos_service) != {"default", "machine-internal"}
    or network_names(oathkeeper_service) != {"default", "machine-internal"}
):
    raise SystemExit("Compose network membership must isolate listeners and attach Postgres to both private networks")
expected_private_members = {
    "operator-internal": {"postgres", "operator-api"},
    "machine-internal": {"postgres", "machine-api", "kratos", "oathkeeper"},
}
actual_private_members = {
    network_name: {
        service_name
        for service_name, raw_service in compose_services.items()
        if network_name in network_names(mapping(raw_service, f"Compose service {service_name}"))
    }
    for network_name in expected_private_members
}
if actual_private_members != expected_private_members:
    raise SystemExit("Compose private network membership must match the isolated listener and caller inventories")
if (
    mapping(operator_service.get("depends_on"), "Compose operator dependencies").get("app-migrate")
    != {"condition": "service_completed_successfully"}
    or mapping(machine_service.get("depends_on"), "Compose machine dependencies").get("app-migrate")
    != {"condition": "service_completed_successfully"}
    or mapping(kratos_service.get("depends_on"), "Compose Kratos dependencies").get("machine-api")
    != {"condition": "service_healthy"}
    or mapping(oathkeeper_service.get("depends_on"), "Compose Oathkeeper dependencies").get("machine-api")
    != {"condition": "service_healthy"}
):
    raise SystemExit("Private listeners must be ready before migrations and Ory callers start")
compose_secrets = mapping(mapping(compose_source, "Compose file").get("secrets"), "Compose secrets")
if mapping(compose_secrets.get("oathkeeper-runtime-config"), "Oathkeeper runtime config secret").get(
    "environment"
) != "OATHKEEPER_RUNTIME_CONFIG":
    raise SystemExit("Oathkeeper runtime config must be an environment-backed secret")
if mapping(compose_secrets.get("kratos-runtime-config"), "Kratos runtime config secret").get(
    "environment"
) != "KRATOS_RUNTIME_CONFIG":
    raise SystemExit("Kratos runtime config must be an environment-backed secret")
if kratos_service.get("secrets") != [{"source": "kratos-runtime-config", "target": "kratos.yaml"}]:
    raise SystemExit("Only the Kratos serving container may mount the runtime registration config")
kratos_migrate_service = mapping(compose_services.get("kratos-migrate"), "Compose Kratos migration service")
runtime_config_owners = {
    "KRATOS_RUNTIME_CONFIG": "kratos",
    "OATHKEEPER_RUNTIME_CONFIG": "oathkeeper",
    POLICY_CALLER_VARIABLE: "machine-api",
    REGISTRATION_CALLER_VARIABLE: "machine-api",
}
runtime_config_mount_services = {
    "kratos-runtime-config": {"kratos"},
    "kratos.yaml": {"kratos", "kratos-migrate"},
    "oathkeeper-runtime-config": {"oathkeeper"},
    "oathkeeper.yaml": {"oathkeeper"},
}
secret_environment_owners: dict[str, str] = {}
for secret_name, raw_secret in compose_secrets.items():
    secret = mapping(raw_secret, f"Compose secret {secret_name}")
    source_variable = secret.get("environment")
    owner = runtime_config_owners.get(source_variable) if isinstance(source_variable, str) else None
    if owner is not None:
        secret_environment_owners[secret_name] = owner


def reject_private_reference(service_name: str, variable: str) -> None:
    owner = runtime_config_owners.get(variable)
    if owner is not None and service_name != owner:
        raise SystemExit(f"{variable} callback credential or runtime config must stay private to the {owner} service")


def private_references(value: str) -> set[str]:
    return {
        match
        for match in re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", value)
        if match in runtime_config_owners
    }


for service_name, raw_service in compose_services.items():
    service = mapping(raw_service, f"Compose service {service_name}")

    raw_env_files = service.get("env_file", [])
    if isinstance(raw_env_files, (str, Mapping)):
        raw_env_files = [raw_env_files]
    if not isinstance(raw_env_files, list):
        raise SystemExit(f"Compose service {service_name} has invalid env_file configuration")
    for raw_env_file in raw_env_files:
        if isinstance(raw_env_file, str):
            env_file_path = raw_env_file
            env_file_required = True
        elif isinstance(raw_env_file, Mapping):
            env_file_path = raw_env_file.get("path")
            env_file_required = raw_env_file.get("required", True)
        else:
            raise SystemExit(f"Compose service {service_name} has invalid env_file configuration")
        if not isinstance(env_file_path, str) or not isinstance(env_file_required, bool):
            raise SystemExit(f"Compose service {service_name} has invalid env_file configuration")
        if "$" in env_file_path:
            raise SystemExit(f"Compose service {service_name} env_file path cannot be inspected safely")
        env_file = Path(env_file_path)
        if not env_file.is_absolute():
            env_file = root / env_file
        if not env_file.is_file():
            if env_file_required:
                raise SystemExit(f"Compose service {service_name} env_file could not be inspected")
            continue
        try:
            env_file_lines = env_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            raise SystemExit(f"Compose service {service_name} env_file could not be inspected") from None
        for line in env_file_lines:
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            if entry.startswith("export "):
                entry = entry.removeprefix("export ").lstrip()
            variable = entry.partition("=")[0].strip()
            _, separator, value = entry.partition("=")
            reject_private_reference(service_name, variable)
            if separator:
                for referenced_variable in private_references(value):
                    reject_private_reference(service_name, referenced_variable)

    environment = service.get("environment", {})
    if isinstance(environment, Mapping):
        environment_items = [(str(name), value if isinstance(value, str) else "") for name, value in environment.items()]
    elif isinstance(environment, list) and all(isinstance(value, str) for value in environment):
        environment_items = [
            (entry.partition("=")[0], entry.partition("=")[2]) for entry in environment
        ]
    elif environment in ({}, None):
        environment_items = []
    else:
        raise SystemExit(f"Compose service {service_name} has invalid environment configuration")
    for variable, value in environment_items:
        reject_private_reference(service_name, variable)
        for referenced_variable in private_references(value):
            reject_private_reference(service_name, referenced_variable)

    volumes = service.get("volumes", [])
    if not isinstance(volumes, list):
        raise SystemExit(f"Compose service {service_name} has invalid volume configuration")
    for volume in volumes:
        if isinstance(volume, str):
            parts = volume.rsplit(":", 2)
            locations = parts[:2] if len(parts) > 1 else parts
        elif isinstance(volume, Mapping):
            locations = [str(volume.get("source", "")), str(volume.get("target", ""))]
        else:
            raise SystemExit(f"Compose service {service_name} has invalid volume configuration")
        for marker, allowed_services in runtime_config_mount_services.items():
            if service_name not in allowed_services and any(marker in location.lower() for location in locations):
                allowed = ", ".join(sorted(allowed_services))
                raise SystemExit(f"runtime config mount {marker} may only mount on: {allowed}")

    service_secrets = service.get("secrets", [])
    if not isinstance(service_secrets, list):
        raise SystemExit(f"Compose service {service_name} has invalid secret configuration")
    for secret in service_secrets:
        source = secret if isinstance(secret, str) else secret.get("source") if isinstance(secret, Mapping) else None
        secret_owner = secret_environment_owners.get(source) if isinstance(source, str) else None
        if secret_owner is not None and service_name != secret_owner:
            raise SystemExit(f"Callback credential secret must stay private to the {secret_owner} service")
        for name, allowed_services in runtime_config_mount_services.items():
            if source == name and service_name not in allowed_services:
                raise SystemExit(f"{name} must stay private to its intended Ory service")

write_output(config_dir / "kratos.yaml", yaml.safe_dump(kratos_config, sort_keys=False))
write_output(config_dir / "kratos.json", json.dumps(kratos_config, indent=2) + "\n")
write_output(config_dir / "identity.schema.json", json.dumps(identity_schema, indent=2) + "\n")
write_output(config_dir / "oathkeeper.yaml", oathkeeper_source, mode=0o644)
write_output(config_dir / "access-rules.yaml", rules_source, mode=0o644)
write_output(config_dir / "access-rules.json", json.dumps(parsed_rules, indent=2) + "\n")
write_output(config_dir / "init.sql", postgres_init.rstrip() + "\n", mode=0o644)
trusted_origins = [f"https://ory-gateway.test:{edge_port}"] if origins == [REFERENCE_FRONTEND_ORIGIN] else origins
edge_configuration = edge_source.replace("__ORY_EDGE_PORT__", edge_port)
edge_configuration = edge_configuration.replace("__KRATOS_PORT__", port)
edge_configuration = edge_configuration.replace("__TRUSTED_ORIGINS__", " ".join(trusted_origins))
if "__ORY_EDGE_PORT__" in edge_configuration or "__KRATOS_PORT__" in edge_configuration or "__TRUSTED_ORIGINS__" in edge_configuration:
    raise SystemExit("HAProxy edge configuration contains an unrendered runtime value")
write_output(config_dir / "ory-edge.cfg", edge_configuration, mode=0o644)


def certificate_builder(subject: str, issuer: str, public_key: rsa.RSAPublicKey) -> x509.CertificateBuilder:
    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=7))
    )


def edge_certificate_usable() -> bool:
    """Keep a live edge's certificate: replacing it would strand clients of the running listener."""
    try:
        authority = x509.load_pem_x509_certificate((config_dir / "ory-edge-ca.pem").read_bytes())
        leaf = x509.load_pem_x509_certificate((config_dir / "ory-edge.pem").read_bytes())
        leaf.verify_directly_issued_by(authority)
    except (OSError, ValueError, TypeError, InvalidSignature):
        return False
    return leaf.not_valid_after_utc > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)


def key_usage(*, signs_certificates: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        content_commitment=False,
        key_encipherment=not signs_certificates,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        encipher_only=False,
        decipher_only=False,
    )


if not edge_certificate_usable():
    # A throwaway local CA: its key is discarded, so it can never sign anything else.
    ca_name = "Ory reference local CA"
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_certificate = (
        certificate_builder(ca_name, ca_name, ca_key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(key_usage(signs_certificates=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    edge_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    edge_certificate = (
        certificate_builder("ory-gateway.test", ca_name, edge_key.public_key())
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("ory-gateway.test"), x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(key_usage(signs_certificates=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    edge_pem = edge_certificate.public_bytes(serialization.Encoding.PEM) + edge_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    write_output(config_dir / "ory-edge.pem", edge_pem.decode("ascii"), mode=0o600)
    write_output(
        config_dir / "ory-edge-ca.pem",
        ca_certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        mode=0o644,
    )
status_stream = sys.stderr if os.environ.get(LAUNCH_MODE_VARIABLE) == "true" else sys.stdout
print(f"Prepared validated Ory configs in {config_dir}", file=status_stream)
if os.environ.get(LAUNCH_MODE_VARIABLE) == "true":
    runtime_config = copy.deepcopy(kratos_config)
    runtime_selfservice = dict(mapping(runtime_config.get("selfservice"), "runtime Kratos selfservice"))
    runtime_flows = dict(mapping(runtime_selfservice.get("flows"), "runtime Kratos flows"))
    runtime_registration = dict(mapping(runtime_flows.get("registration"), "runtime Kratos registration flow"))
    runtime_after = dict(mapping(runtime_registration.get("after"), "runtime Kratos registration after hooks"))
    runtime_password_after = dict(mapping(runtime_after.get("password"), "runtime Kratos password hooks"))
    runtime_hooks = runtime_password_after.get("hooks")
    if not isinstance(runtime_hooks, list):
        raise SystemExit("Runtime Kratos password registration hooks are invalid")
    runtime_webhooks = [hook for hook in runtime_hooks if isinstance(hook, Mapping) and hook.get("hook") == "web_hook"]
    if len(runtime_webhooks) != 1:
        raise SystemExit("Runtime Kratos registration web_hook is missing or duplicated")
    runtime_hook_index = runtime_hooks.index(runtime_webhooks[0])
    runtime_hook = dict(mapping(runtime_hooks[runtime_hook_index], "runtime Kratos registration hook"))
    runtime_webhook = dict(mapping(runtime_hook.get("config"), "runtime Kratos registration web_hook config"))
    if runtime_webhook.get("url") != webhook_url:
        raise SystemExit("Runtime Kratos callback destination changed after validation")
    runtime_auth = dict(mapping(runtime_webhook.get("auth"), "runtime Kratos registration auth"))
    runtime_auth_config = dict(mapping(runtime_auth.get("config"), "runtime Kratos registration auth config"))
    runtime_auth_config["value"] = registration_token
    runtime_auth["config"] = runtime_auth_config
    runtime_webhook["auth"] = runtime_auth
    runtime_hook["config"] = runtime_webhook
    runtime_hooks[runtime_hook_index] = runtime_hook
    runtime_password_after["hooks"] = runtime_hooks
    runtime_after["password"] = runtime_password_after
    runtime_registration["after"] = runtime_after
    runtime_flows["registration"] = runtime_registration
    runtime_selfservice["flows"] = runtime_flows
    runtime_config["selfservice"] = runtime_selfservice
    rendered_runtime_config = yaml.safe_dump(runtime_config, sort_keys=False)
    if (
        REGISTRATION_TOKEN_PLACEHOLDER in rendered_runtime_config
        or rendered_runtime_config.count(registration_token) != 1
        or runtime_webhook.get("url") != REFERENCE_WEBHOOK_URL
    ):
        raise SystemExit("Kratos runtime config did not render the validated registration callback")
    print(rendered_runtime_config, end="")
PY
}

if [[ "$RUN_COMPOSE" == true ]]; then
  KRATOS_RUNTIME_CONFIG="$(run_prepare "$@")"
  export KRATOS_RUNTIME_CONFIG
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
  exec docker compose -f "$PROJECT_ROOT/compose.kratos.yaml" "${COMPOSE_ARGS[@]}"
else
  run_prepare "$@"
fi
