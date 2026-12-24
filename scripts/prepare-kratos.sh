#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
KRATOS_CONFIG_DIR="${KRATOS_CONFIG_DIR:-$PROJECT_ROOT/build/kratos}"
# Compose reads a volume source without one of these prefixes as a named volume.
case "$KRATOS_CONFIG_DIR" in
  /*) ;;
  ./* | ../*) KRATOS_CONFIG_DIR="$PROJECT_ROOT/$KRATOS_CONFIG_DIR" ;;
  *)
    echo "KRATOS_CONFIG_DIR must be absolute or start with ./ or ../" >&2
    exit 2
    ;;
esac
mkdir -p "$KRATOS_CONFIG_DIR"
chmod 700 "$KRATOS_CONFIG_DIR"
export PROJECT_ROOT KRATOS_CONFIG_DIR

uv run --no-project --with pyyaml python - <<'PY'
import base64
import copy
import json
import os
import re
import secrets
from pathlib import Path

import yaml

root = Path(os.environ["PROJECT_ROOT"])
config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])
port = os.environ.get("KRATOS_PORT", "4433")
if not port.isdecimal() or not 1 <= int(port) <= 65535:
    raise SystemExit("KRATOS_PORT must be an integer from 1 to 65535")


def load_config_map(path: Path, expected_name: str) -> dict[str, str]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if (
        not isinstance(document, dict)
        or document.get("kind") != "ConfigMap"
        or document.get("metadata", {}).get("name") != expected_name
        or not isinstance(document.get("data"), dict)
    ):
        raise SystemExit(f"Invalid ConfigMap: {path.relative_to(root)}")
    return document["data"]


def write_output(path: Path, contents: str, mode: int = 0o600) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit(f"Output must be a regular file: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(contents)
    path.chmod(mode)


kratos_data = load_config_map(root / "k8s/kratos-config.yaml", "kratos-config")
kratos_config = yaml.safe_load(kratos_data.get("kratos.yaml", ""))
if not isinstance(kratos_config, dict) or kratos_config.get("version") != "v1.1.0":
    raise SystemExit("Kratos ConfigMap must contain a v1.1.0 kratos.yaml")

registration = kratos_config["selfservice"]["flows"]["registration"]
hooks = registration["after"]["password"]["hooks"]
original_hooks = copy.deepcopy(hooks)
webhooks = [hook for hook in hooks if hook.get("hook") == "web_hook"]
if len(webhooks) != 1:
    raise SystemExit("Expected exactly one password registration web_hook")
webhook = webhooks[0].get("config", {})
if (
    webhook.get("method") != "POST"
    or webhook.get("url")
    != "http://fastapi-template:8000/_admin/webhooks/kratos/registration"
):
    raise SystemExit("Password registration web_hook method or URL does not match the API")
body = webhook.get("body", "")
if not isinstance(body, str) or not body.startswith("base64://"):
    raise SystemExit("Password registration web_hook body must use base64://")
try:
    jsonnet_source = base64.b64decode(body.removeprefix("base64://"), validate=True).decode("utf-8")
except (ValueError, UnicodeDecodeError) as error:
    raise SystemExit("Password registration web_hook body is not strict base64 UTF-8") from error
if not jsonnet_source.strip():
    raise SystemExit("Password registration web_hook body is empty")

identity_data = load_config_map(
    root / "k8s/kratos-identity-schema.yaml", "kratos-identity-schema"
)
identity_schema = identity_data.get("identity.schema.json")
if not isinstance(identity_schema, str):
    raise SystemExit("Identity schema ConfigMap is missing identity.schema.json")
json.loads(identity_schema)

postgres_data = load_config_map(root / "k8s/postgres-init-configmap.yaml", "postgres-init")
postgres_init = postgres_data.get("init.sql")
if not isinstance(postgres_init, str) or "CREATE DATABASE kratos" not in postgres_init:
    raise SystemExit("Postgres init ConfigMap must create the Kratos database")

app_origin = f"http://127.0.0.1:{port}"
ui_origin = "http://127.0.0.1:3000"
kratos_config["serve"]["public"]["base_url"] = f"{app_origin}/"
kratos_config["serve"]["public"]["cors"]["allowed_origins"] = [ui_origin]
kratos_config["serve"]["admin"]["base_url"] = "http://kratos:4434"
kratos_config["selfservice"]["default_browser_return_url"] = f"{ui_origin}/"
kratos_config["selfservice"]["allowed_return_urls"] = [ui_origin]
flows = kratos_config["selfservice"]["flows"]
for flow_name, page in (
    ("error", "error"),
    ("settings", "settings"),
    ("login", "login"),
    ("registration", "register"),
    ("recovery", "recovery"),
    ("verification", "verification"),
):
    if "ui_url" in flows.get(flow_name, {}):
        flows[flow_name]["ui_url"] = f"{ui_origin}/{page}"
for flow_name in ("recovery", "verification"):
    flows[flow_name]["enabled"] = False
flows["logout"]["after"]["default_browser_return_url"] = f"{ui_origin}/login"
password_config = kratos_config["selfservice"]["methods"]["password"].setdefault(
    "config", {}
)
password_config["haveibeenpwned_enabled"] = False
kratos_config["session"]["cookie"]["domain"] = "127.0.0.1"
# The courier block stays: Kratos v1.1.0 rejects a config without
# courier.smtp.connection_uri. No courier runs here, so no mail is sent.
if hooks != original_hooks:
    raise SystemExit("Local Kratos preparation changed the password hook list")

packages = [
    path
    for path in root.iterdir()
    if path.is_dir()
    and (path / "main.py").is_file()
    and (path / "core" / "logging.yaml").is_file()
]
if len(packages) != 1 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", packages[0].name):
    raise SystemExit("Expected exactly one importable application package at project root")

dsn = "postgres://app:app@postgres:5432/kratos?sslmode=disable"
kratos_env = config_dir / "kratos.env"
if kratos_env.exists() or kratos_env.is_symlink():
    if kratos_env.is_symlink() or not kratos_env.is_file():
        raise SystemExit("Kratos environment file must be a regular file")
    values: dict[str, str] = {}
    for line in kratos_env.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in values:
            raise SystemExit("Kratos environment file is malformed")
        values[key] = value
    if (
        set(values) != {"DSN", "SECRETS_COOKIE", "SECRETS_CIPHER"}
        or values["DSN"] != dsn
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", values["SECRETS_COOKIE"])
        or not re.fullmatch(r"[A-Za-z0-9_-]{32}", values["SECRETS_CIPHER"])
    ):
        raise SystemExit("Kratos environment file is incomplete or invalid")
    kratos_env.chmod(0o600)
else:
    cookie_secret = secrets.token_urlsafe(32)
    cipher_secret = secrets.token_urlsafe(24)
    write_output(
        kratos_env,
        f"DSN={dsn}\nSECRETS_COOKIE={cookie_secret}\nSECRETS_CIPHER={cipher_secret}\n",
    )

write_output(
    config_dir / "app.env",
    "DATABASE_URL=postgresql+psycopg://app:app@postgres:5432/app\n"
    f"PROJECT_SLUG={packages[0].name}\n",
)
# Bind-mounted files are read by non-root container users; the 0700 directory
# still keeps other host users out.
write_output(
    config_dir / "kratos.yaml",
    yaml.safe_dump(kratos_config, sort_keys=False),
    mode=0o644,
)
write_output(
    config_dir / "identity.schema.json",
    identity_schema.rstrip() + "\n",
    mode=0o644,
)
write_output(config_dir / "init.sql", postgres_init.rstrip() + "\n", mode=0o644)
print(f"Prepared local Kratos config in {config_dir}")
PY
