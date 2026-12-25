#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

compose=()
compose_started=false
project=""
config_dir=""
image_name=""
compose_override=""
registration_prefix=""

report_services() {
  # Not the array-length form: its brace-hash opens a Jinja comment when rendering.
  if [[ -n "${compose[*]-}" ]]; then
    "${compose[@]}" ps --all >&2 || true
    local log_output
    log_output="$("${compose[@]}" logs --tail=50 oathkeeper 2>&1 || true)"
    printf '%s' "$log_output" | python3 -c '
import os
import re
import sys

output = sys.stdin.read()
# Proxy log lines name identities; keep them out of test diagnostics.
output = re.sub(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", "<uuid>", output)
output = re.sub(r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9.-]+", "<email>", output)
for name in ("GATEWAY_POLICY_TOKEN", "GATEWAY_AUDIT_REFERENCE_KEY", "OATHKEEPER_JWKS", "POSTGRES_PASSWORD", "SECRETS_COOKIE", "SECRETS_CIPHER"):
    secret = os.environ.get(name, "")
    if secret:
        output = output.replace(secret, "<redacted>")
sys.stderr.write(output)
'
  fi
}

cleanup_current() {
  local exit_status=$?
  trap - EXIT INT TERM
  if [[ "$compose_started" == true ]]; then
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || {
      echo "Compose cleanup failed for project $project" >&2
      ((exit_status != 0)) || exit_status=1
    }
  fi
  if [[ -n "$image_name" ]] && docker image inspect "$image_name" >/dev/null 2>&1; then
    docker image rm "$image_name" >/dev/null 2>&1 || {
      echo "Image cleanup failed for project $project" >&2
      ((exit_status != 0)) || exit_status=1
    }
  fi
  if [[ -n "$config_dir" ]]; then
    rm -rf -- "$config_dir"
  fi
  if [[ -n "$compose_override" ]]; then
    rm -f -- "$compose_override"
  fi
  exit "$exit_status"
}
trap cleanup_current EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

generate_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
}

new_project() {
  local label="$1"
  local suffix
  suffix="${label}-$$-${RANDOM}"
  project="ory-${suffix}"
  image_name="ory-${suffix}:local"
  export FASTAPI_IMAGE="$image_name"
  export KRATOS_PORT="$(generate_port)"
  export KRATOS_CONFIG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ory-config.XXXXXX")"
  config_dir="$KRATOS_CONFIG_DIR"
  chmod 700 "$config_dir"
  export POSTGRES_USER="ory_reference"
  export POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export SECRETS_COOKIE="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export SECRETS_CIPHER="$(python3 -c 'import secrets; print(secrets.token_hex(16), end="")')"
  export GATEWAY_POLICY_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36), end="")')"
  export GATEWAY_AUDIT_REFERENCE_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36), end="")')"
  export TEST_LOGIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export ORY_TEST_PREFIX="$(python3 -c 'import secrets; print(secrets.token_hex(5), end="")')"
  registration_prefix="$ORY_TEST_PREFIX"
  export OATHKEEPER_JWKS="$(uv run --project "$PROJECT_ROOT" python "$PROJECT_ROOT/scripts/ory_flows.py" jwks)"
  "$PROJECT_ROOT/scripts/prepare-kratos.sh" --reference
  export OATHKEEPER_RUNTIME_CONFIG
  OATHKEEPER_RUNTIME_CONFIG="$(uv run --no-project --with pyyaml python - <<'PY'
import os
import re
from pathlib import Path

source = Path(os.environ["KRATOS_CONFIG_DIR"]) / "oathkeeper.yaml"
placeholder = "__GATEWAY_POLICY_TOKEN__"
configuration = source.read_text(encoding="utf-8")
token = os.environ["GATEWAY_POLICY_TOKEN"]
if not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
    raise SystemExit("GATEWAY_POLICY_TOKEN must use only RFC 3986 unreserved characters")
if configuration.count(placeholder) != 1:
    raise SystemExit("Oathkeeper runtime token placeholder is missing or duplicated")
print(configuration.replace(placeholder, token), end="")
PY
)"
  compose=(docker compose -f "$PROJECT_ROOT/compose.kratos.yaml" --project-name "$project")
  compose_started=false
  compose_override=""
}

write_registration_override() {
  compose_override="$config_dir/registration-test.override.yaml"
  cat > "$compose_override" <<'YAML'
services:
  kratos:
    environment:
      SELFSERVICE_FLOWS_REGISTRATION_ENABLED: "true"
  fastapi-template:
    command:
      - /app/.venv/bin/uvicorn
      - scripts.ory_flows:observed_app
      - --factory
      - --host
      - 0.0.0.0
      - --port
      - "8000"
YAML
  compose+=(--file "$compose_override")
}

# The policy project's second upstream: a private responder with no database or Ory.
write_policy_override() {
  compose_override="$config_dir/policy-test.override.yaml"
  cat > "$compose_override" <<'YAML'
services:
  reports:
    image: "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
    command: ["/app/.venv/bin/python", "/app/scripts/ory_policy_flows.py", "responder"]
YAML
  compose+=(--file "$compose_override")
}

# A second protected upstream with its own literal service ID, as docs/DEPLOYMENT.md
# describes. The catch-all must exclude its path, or two rules would match.
add_second_upstream() {
  uv run --no-project --with pyyaml python - <<'PY'
import copy
import json
import os
from pathlib import Path

import yaml

config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])
rules = yaml.safe_load((config_dir / "access-rules.yaml").read_text(encoding="utf-8"))
catch_all = next(rule for rule in rules if rule["id"] == "authenticated:api")
reports = copy.deepcopy(catch_all)
reports["id"] = "authenticated:reports"
reports["upstream"] = {"url": "http://reports:9000"}
reports["match"]["url"] = "http://<[^/]+>/reports<(/.*)?>"
payload = reports["authorizer"]["config"]["payload"]
if '"service_id": "api"' not in payload:
    raise SystemExit("Protected rule payload no longer binds the api service")
reports["authorizer"]["config"]["payload"] = payload.replace('"service_id": "api"', '"service_id": "reports"')
excluded = r"ws/socket\.io)"
if excluded not in catch_all["match"]["url"]:
    raise SystemExit("Protected catch-all no longer excludes the socket path")
catch_all["match"]["url"] = catch_all["match"]["url"].replace(excluded, r"ws/socket\.io|reports)")
rules.append(reports)
(config_dir / "access-rules.yaml").write_text(yaml.safe_dump(rules, sort_keys=False), encoding="utf-8")
(config_dir / "access-rules.json").write_text(json.dumps(rules), encoding="utf-8")
PY
}

run_helper() {
  local mode="$1"
  local expected="${2:-}"
  local mappings="${3:-}"
  local helper_command=("${compose[@]}" exec -T -e "ORY_TEST_PREFIX=$registration_prefix")
  if [[ -n "$expected" ]]; then
    helper_command+=(-e "ORY_EXPECTED_IDENTITIES=$expected")
  fi
  if [[ -n "$mappings" ]]; then
    helper_command+=(-e "ORY_EXPECTED_MAPPINGS=$mappings")
  fi
  if [[ "$mode" == gateway* ]]; then
    helper_command+=(-e "ORY_OPERATOR_DATABASE_URL=$operator_database_url")
    helper_command+=(-e "GATEWAY_AUDIT_REFERENCE_KEY=$GATEWAY_AUDIT_REFERENCE_KEY")
  fi
  if [[ "$mode" == policy-contract ]]; then
    "${helper_command[@]}" fastapi-template /app/.venv/bin/python /app/scripts/ory_policy_flows.py
  elif [[ "$mode" == gateway-lifecycle || "$mode" == gateway-admitted ]]; then
    helper_command+=(--interactive)
    if [[ -n "${ORY_EXPECTED_STATUS:-}" ]]; then
      helper_command+=(-e "ORY_EXPECTED_STATUS=$ORY_EXPECTED_STATUS")
    fi
    "${helper_command[@]}" fastapi-template /app/.venv/bin/python /app/scripts/ory_gateway_flows.py \
      "${mode#gateway-}" <<< "$TEST_LOGIN_PASSWORD"
  elif [[ "$mode" == ready || "$mode" == oathkeeper-alive || "$mode" == policy-fixture ]]; then
    "${helper_command[@]}" fastapi-template /app/.venv/bin/python /app/scripts/ory_flows.py "$mode"
  else
    helper_command+=(--interactive)
    "${helper_command[@]}" fastapi-template /app/.venv/bin/python /app/scripts/ory_flows.py "$mode" \
      <<< "$TEST_LOGIN_PASSWORD"
  fi
}

wait_until_ready() {
  local output=""
  for ((attempt = 1; attempt <= 90; attempt++)); do
    if output="$(run_helper ready 2>&1)"; then
      printf '%s\n' "$output"
      return 0
    fi
    sleep 1
  done
  echo "Generated Ory services did not pass bounded readiness checks" >&2
  # Helper failures are fixed assertion messages, never runtime values.
  tail -n 3 <<< "$output" >&2
  report_services
  return 1
}

assert_migrations_succeeded() {
  local records
  records="$("${compose[@]}" ps --all --format json | jq -s -c '.')" || {
    echo "Could not inspect generated migration service results" >&2
    report_services
    return 1
  }
  for service in app-migrate kratos-migrate; do
    if ! jq -e --arg service "$service" \
      'any(.[]; .Service == $service and ((.ExitCode // -1) == 0) and (.State == "exited"))' \
      <<< "$records" >/dev/null; then
      echo "Generated $service did not exit successfully" >&2
      report_services
      return 1
    fi
  done
}

# Oathkeeper v26.2.0 serves no HTTP version route, so ask the running binary.
assert_oathkeeper_version() {
  local output
  output="$("${compose[@]}" exec -T oathkeeper oathkeeper version)" || return 1
  if ! grep -Eq '(^|[[:space:]])v26\.2\.0([[:space:]]|$)' <<< "$output"; then
    echo "Running Oathkeeper is not v26.2.0: $output" >&2
    return 1
  fi
}

compose_up() {
  compose_started=true
  if ! "${compose[@]}" config --quiet; then
    echo "Generated Ory Compose configuration is invalid" >&2
    return 1
  fi
  if ! "${compose[@]}" up --build --detach; then
    echo "Generated Ory stack failed to start for project $project" >&2
    report_services
    return 1
  fi
  assert_migrations_succeeded
  wait_until_ready
  assert_oathkeeper_version
}

compose_restart() {
  if ! "${compose[@]}" down --remove-orphans; then
    echo "Could not stop generated services for project $project" >&2
    report_services
    return 1
  fi
  if ! "${compose[@]}" up --detach; then
    echo "Could not recreate generated services for project $project" >&2
    report_services
    return 1
  fi
  assert_migrations_succeeded
  wait_until_ready
  assert_oathkeeper_version
}

assert_empty_rules_fail_gate() {
  local rules_file="$config_dir/access-rules.yaml"
  local original_rules negative_output
  original_rules="$(<"$rules_file")"
  if ! "${compose[@]}" stop oathkeeper >/dev/null; then
    echo "Could not stop the generated Oathkeeper service for its negative rule check" >&2
    report_services
    return 1
  fi
  printf '[]\n' > "$rules_file"
  if ! "${compose[@]}" up --detach --no-deps --force-recreate oathkeeper; then
    echo "Could not start Oathkeeper with the disposable empty rule set" >&2
    report_services
    printf '%s\n' "$original_rules" > "$rules_file"
    return 1
  fi
  # The gate must fail because of the rules, not because nothing is listening yet.
  local alive=false
  for ((attempt = 1; attempt <= 30; attempt++)); do
    if run_helper oathkeeper-alive >/dev/null 2>&1; then
      alive=true
      break
    fi
    sleep 1
  done
  if [[ "$alive" != true ]]; then
    printf '%s\n' "$original_rules" > "$rules_file"
    echo "Oathkeeper did not start listening with the disposable empty rule set" >&2
    report_services
    return 1
  fi
  if negative_output="$(run_helper ready 2>&1)"; then
    printf '%s\n' "$original_rules" > "$rules_file"
    echo "Oathkeeper readiness accepted an empty access-rule set" >&2
    return 1
  fi
  if [[ "$negative_output" != *"Oathkeeper loaded zero access rules"* ]]; then
    printf '%s\n' "$original_rules" > "$rules_file"
    echo "Empty access-rule check failed for another reason: $negative_output" >&2
    return 1
  fi
  printf '%s\n' "$original_rules" > "$rules_file"
  if ! "${compose[@]}" up --detach --no-deps --force-recreate oathkeeper; then
    echo "Oathkeeper did not recover after restoring the validated access rules" >&2
    report_services
    return 1
  fi
  wait_until_ready >/dev/null
}

# One disposable personal operator login, granted as docs/DEPLOYMENT.md describes.
provision_gateway_operator() {
  local login password
  login="gateway_op_$(python3 -c 'import uuid; print(uuid.uuid4().hex, end="")')"
  password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export ORY_OPERATOR_PASSWORD="$password"
  "${compose[@]}" exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d app >/dev/null <<SQL
CREATE ROLE gateway_policy_operators NOLOGIN;
CREATE ROLE $login LOGIN PASSWORD '$password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE app TO $login;
GRANT USAGE ON SCHEMA public TO $login;
GRANT SELECT, INSERT, UPDATE ON TABLE
  app_user, gateway_subject, gateway_service, gateway_deny, gateway_remote_intent TO $login;
GRANT SELECT, INSERT ON TABLE activity_log TO $login;
GRANT DELETE ON TABLE gateway_subject TO $login;
GRANT gateway_policy_operators TO $login;
SQL
  operator_database_url="postgresql+psycopg://$login:$password@postgres:5432/app"
}

app_user_count() {
  "${compose[@]}" exec -T postgres psql -X -qAt -U "$POSTGRES_USER" -d app \
    -c 'SELECT count(*) FROM app_user;'
}

assert_no_app_users() {
  local count
  count="$(app_user_count)" || return 1
  if [[ "$count" != 0 ]]; then
    echo "Ory flows unexpectedly wrote $count application users" >&2
    return 1
  fi
}

identity_database_record() {
  local identity_id="$1"
  local record_query
  record_query="SELECT json_build_object(
    'user_count', count(DISTINCT u.id),
    'owner_membership_count', count(DISTINCT m.id),
    'organization_count', count(DISTINCT o.id),
    'kratos_identity_id', :'identity_id'::uuid,
    'user_name', min(u.name),
    'mapping', COALESCE(json_agg(DISTINCT jsonb_build_object(
      'user_id', u.id,
      'membership_id', m.id,
      'organization_id', o.id
    )) FILTER (WHERE u.id IS NOT NULL), '[]'::json)
  )
  FROM app_user AS u
  LEFT JOIN membership AS m ON m.user_id = u.id AND m.role = 'owner'
  LEFT JOIN organization AS o ON o.id = m.organization_id
  WHERE u.kratos_identity_id = :'identity_id';"
  # psql interpolates variables only in scripts read from stdin, not in -c.
  "${compose[@]}" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d app \
    -v "identity_id=$identity_id" <<< "$record_query"
}

assert_registration_rows() {
  local identities="$1"
  local wanted_suffix identity_id expected_name record
  for wanted_suffix in named no-name; do
    identity_id="$(jq -er --arg suffix "-$wanted_suffix@example.com" \
      '.[] | select(.email | endswith($suffix)) | .id' <<< "$identities")" || {
      echo "Missing successful $wanted_suffix identity from generated registration result" >&2
      return 1
    }
    if [[ "$wanted_suffix" == named ]]; then
      expected_name="Synthetic Named"
    else
      expected_name="${registration_prefix}-no-name"
    fi
    record="$(identity_database_record "$identity_id")" || return 1
    jq -e --arg name "$expected_name" \
      '.user_count == 1 and .owner_membership_count == 1 and .organization_count == 1 and .user_name == $name and (.mapping | length == 1)' \
      <<< "$record" >/dev/null || {
      echo "Registration webhook data for a synthetic identity did not match expected owner mapping" >&2
      return 1
    }
  done
}

database_snapshot() {
  local identities="$1"
  local combined='[]'
  local identity_id record
  while IFS= read -r identity_id; do
    [[ -n "$identity_id" ]] || continue
    record="$(identity_database_record "$identity_id")" || return 1
    if ! jq -e '.user_count == 1 and .owner_membership_count == 1 and .organization_count == 1 and (.mapping | length == 1)' \
      <<< "$record" >/dev/null; then
      echo "Generated app database lacks one user, owner membership, and organization for an identity" >&2
      return 1
    fi
    combined="$(jq -c --argjson record "$record" '. + [$record]' <<< "$combined")"
  done < <(jq -r '.[] | select(.email | endswith("-named@example.com") or endswith("-no-name@example.com")) | .id' <<< "$identities")
  if ! jq -e 'length == 2' <<< "$combined" >/dev/null; then
    echo "Expected database records for both registered identities" >&2
    return 1
  fi
  printf '%s\n' "$combined"
}

assert_no_secret_artifacts() {
  local helper_outputs
  helper_outputs="${shared_result:-}${shared_restart:-}${duplicate_result:-}"
  helper_outputs+="${registration_result:-}${gateway_result:-}${registration_restart_result:-}"
  helper_outputs+="${lifecycle_result:-}${outage_result:-}${persisted_result:-}"
  CHECK_ORY_OUTPUTS="$helper_outputs" python3 - "$PROJECT_ROOT" "$config_dir" <<'PY'
import os
import sys
from pathlib import Path

canaries = [
    os.environ.get("POSTGRES_PASSWORD", ""),
    os.environ.get("SECRETS_COOKIE", ""),
    os.environ.get("SECRETS_CIPHER", ""),
    os.environ.get("GATEWAY_POLICY_TOKEN", ""),
    os.environ.get("GATEWAY_AUDIT_REFERENCE_KEY", ""),
    os.environ.get("TEST_LOGIN_PASSWORD", ""),
    os.environ.get("OATHKEEPER_JWKS", ""),
    os.environ.get("ORY_OPERATOR_PASSWORD", ""),
]
canaries = [value.encode() for value in canaries if value]
outputs = os.environ.get("CHECK_ORY_OUTPUTS", "").encode()
for root in (Path(sys.argv[1]), Path(sys.argv[2])):
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink() or any(
            part in {".git", ".venv", ".cw", "__pycache__"} for part in path.relative_to(root).parts
        ):
            continue
        try:
            content = path.read_bytes()
        except OSError:
            raise SystemExit("Could not inspect generated Ory output for secret canaries")
        if any(secret in content for secret in canaries):
            raise SystemExit("A runtime secret appeared in generated Ory files")
if any(secret in outputs for secret in canaries):
    raise SystemExit("A runtime secret appeared in generated Ory test output")
PY
}

new_project shared
compose_up
assert_empty_rules_fail_gate
shared_result="$(run_helper shared)"
shared_identities="$(jq -ce '.identities' <<< "$shared_result")"
assert_no_app_users
shared_count="$(jq -er 'length' <<< "$shared_identities")"
if [[ "$shared_count" != 3 ]]; then
  echo "Shared Ory profile did not retain named, unnamed, and inactive identities" >&2
  exit 1
fi
policy_fixture="$(run_helper policy-fixture)"
jq -e 'has("active") and has("inactive") and has("unverified")' <<< "$policy_fixture" >/dev/null || {
  echo "Pinned Kratos policy fixture capture is incomplete" >&2
  exit 1
}
printf 'Redacted pinned Kratos policy response shapes: %s\n' "$policy_fixture"
shared_database_before="$(app_user_count)"
compose_restart
shared_restart="$(run_helper shared-restart "$shared_identities")"
[[ "$(jq -ce '.identities' <<< "$shared_restart")" == "$shared_identities" ]] || {
  echo "Shared Ory identity snapshot changed after restart" >&2
  exit 1
}
[[ "$(app_user_count)" == "$shared_database_before" ]] || {
  echo "Shared Ory application database changed after restart" >&2
  exit 1
}
# Scan now: the next project replaces every secret and this config directory goes away.
assert_no_secret_artifacts
"${compose[@]}" down --volumes --remove-orphans
compose_started=false
docker image rm "$image_name" >/dev/null
rm -rf -- "$config_dir"
config_dir=""

new_project registration
write_registration_override
compose_up
duplicate_result="$(run_helper registration-duplicate)"
duplicate_identities="$(jq -ce '.identities' <<< "$duplicate_result")"
[[ "$(jq -er 'length' <<< "$duplicate_identities")" == 1 ]] || {
  echo "Isolated registration project did not retain only its inactive baseline identity" >&2
  exit 1
}
assert_no_app_users
registration_result="$(run_helper registration)"
registration_identities="$(jq -ce '.identities' <<< "$registration_result")"
assert_registration_rows "$registration_identities"
registration_database_before="$(database_snapshot "$registration_identities")"
provision_gateway_operator
gateway_result="$(run_helper gateway "$registration_identities" "$registration_database_before")"
compose_restart
registration_restart_result="$(run_helper registration-restart "$registration_identities")"
[[ "$(jq -ce '.identities' <<< "$registration_restart_result")" == "$registration_identities" ]] || {
  echo "Isolated registration identity snapshot changed after restart" >&2
  exit 1
}
registration_database_after="$(database_snapshot "$registration_identities")"
[[ "$registration_database_after" == "$registration_database_before" ]] || {
  echo "Registration webhook mappings changed after restart" >&2
  exit 1
}
assert_no_secret_artifacts
"${compose[@]}" down --volumes --remove-orphans
compose_started=false
docker image rm "$image_name" >/dev/null
rm -rf -- "$config_dir"
config_dir=""

# Gateway policy: its own disposable project, with registration left disabled.
new_project policy
write_policy_override
add_second_upstream
compose_up
policy_contract_result="$(run_helper policy-contract)"
printf 'Pinned gateway policy contract: %s\n' "$policy_contract_result"
provision_gateway_operator
lifecycle_result="$(run_helper gateway-lifecycle)"
printf 'Pinned gateway lifecycle: %s\n' "$lifecycle_result"
# Policy storage out of reach: every decision must fail closed, then recover.
rename_policy_table() {
  "${compose[@]}" exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d app \
    -c "ALTER TABLE $1 RENAME TO $2" >/dev/null
}
rename_policy_table gateway_service gateway_service_unavailable
outage_result="$(ORY_EXPECTED_STATUS=500 run_helper gateway-admitted)"
rename_policy_table gateway_service_unavailable gateway_service
compose_restart
persisted_result="$(ORY_EXPECTED_STATUS=200 run_helper gateway-admitted)"
assert_no_secret_artifacts

echo "Generated Ory stack validation passed for default, isolated registration and gateway policy projects"
