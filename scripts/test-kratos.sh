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
probe_override=""
compose_override=""
registration_prefix=""
operator_database_url=""
operator_login_suffix=""
operator_missing_dsn_result=""
operator_enroll_result=""
operator_adopt_result=""
operator_audit_result=""
operator_map_result=""
legacy_report_observation=""
sanitized_report_observation=""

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
for name in ("GATEWAY_POLICY_TOKEN", "KRATOS_REGISTRATION_TOKEN", "GATEWAY_AUDIT_REFERENCE_KEY", "OATHKEEPER_JWKS", "POSTGRES_PASSWORD", "SECRETS_COOKIE", "SECRETS_CIPHER"):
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
    run_candidate_compose --profile console down --volumes --remove-orphans >/dev/null 2>&1 || {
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
  export ORY_EDGE_PORT="$(generate_port)"
  export KRATOS_CONFIG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ory-config.XXXXXX")"
  config_dir="$KRATOS_CONFIG_DIR"
  chmod 700 "$config_dir"
  export POSTGRES_USER="ory_reference"
  export POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export SECRETS_COOKIE="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")')"
  export SECRETS_CIPHER="$(python3 -c 'import secrets; print(secrets.token_hex(16), end="")')"
  export GATEWAY_POLICY_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36), end="")')"
  export KRATOS_REGISTRATION_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36), end="")')"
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
  export KRATOS_RUNTIME_CONFIG
  KRATOS_RUNTIME_CONFIG="$("$PROJECT_ROOT/scripts/prepare-kratos.sh" --render-prepared-runtime)"
  compose=(docker compose -f "$PROJECT_ROOT/compose.kratos.yaml" --project-name "$project")
  probe_override="$config_dir/probe.override.yaml"
  cat > "$probe_override" <<'YAML'
services:
  fastapi-template:
    volumes:
      - "${KRATOS_CONFIG_DIR}/ory-edge-ca.pem:/etc/ory-config/ory-edge-ca.pem:ro"
      - "${KRATOS_CONFIG_DIR}/kratos.json:/etc/ory-config/kratos.json:ro"
      - "${KRATOS_CONFIG_DIR}/identity.schema.json:/etc/ory-config/identity.schema.json:ro"
      - "${KRATOS_CONFIG_DIR}/access-rules.json:/etc/ory-config/access-rules.json:ro"
YAML
  compose+=(--file "$probe_override")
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

run_candidate_compose() {
  local arguments=(--project-name "$project" --file "$probe_override")
  if [[ -n "$compose_override" ]]; then
    arguments+=(--file "$compose_override")
  fi
  "$PROJECT_ROOT/scripts/prepare-kratos.sh" --run "${arguments[@]}" "$@"
}

run_candidate_compose_without_operator_dsn() {
  local arguments=(--project-name "$project" --file "$probe_override")
  if [[ -n "$compose_override" ]]; then
    arguments+=(--file "$compose_override")
  fi
  env -u GATEWAY_OPERATOR_DATABASE_URL "$PROJECT_ROOT/scripts/prepare-kratos.sh" --run \
    "${arguments[@]}" "$@"
}

run_operator_job() {
  local output record
  if ! output="$(GATEWAY_OPERATOR_DATABASE_URL="$operator_database_url" run_candidate_compose \
    run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator "$@" 2>&1)"; then
    printf '%s\n' "$output" >&2
    return 1
  fi
  if [[ "$1" == enroll ]]; then
    record="$(jq -R -s -c 'split("\n") | map(fromjson? | select(type == "object" and .status == "enrolled" and .service_id != null)) | last // empty' <<< "$output")"
  elif [[ "$1" == adopt ]]; then
    record="$(jq -R -s -c 'split("\n") | map(fromjson? | select(type == "object" and .status == "active" and .identity_id != null and .subject_id != null)) | last // empty' <<< "$output")"
  elif [[ "$1" == map-user ]]; then
    record="$(jq -R -s -c 'split("\n") | map(fromjson? | select(type == "object" and .status == "mapped" and .subject_id != null and .user_id != null)) | last // empty' <<< "$output")"
  else
    echo "Unsupported operator job assertion: $1" >&2
    return 1
  fi
  if [[ -z "$record" || "$record" == null ]]; then
    echo "Operator job did not return its expected sanitized JSON result" >&2
    return 1
  fi
  printf '%s\n' "$record"
}

# A second protected upstream with its own literal service ID, as docs/DEPLOYMENT.md
# describes. Its literal path is separately matched and bound to its service ID.
add_second_upstream() {
  local credential_mode="${1:-sanitized}"
  uv run --no-project --with pyyaml python - "$credential_mode" <<'PY'
import copy
import json
import os
import sys
from pathlib import Path

import yaml

config_dir = Path(os.environ["KRATOS_CONFIG_DIR"])
credential_mode = sys.argv[1]
rules = yaml.safe_load((config_dir / "access-rules.yaml").read_text(encoding="utf-8"))
api_rule = next(rule for rule in rules if rule["id"] == "authenticated:api")
reports = next((rule for rule in rules if rule["id"] == "authenticated:reports"), None)
if reports is None:
    reports = copy.deepcopy(api_rule)
    reports["id"] = "authenticated:reports"
    reports["upstream"] = {"url": "http://reports:9000"}
    reports["match"]["url"] = "http://<[^/]+>/reports<(/.*)?>"
    payload = reports["authorizer"]["config"]["payload"]
    if '"service_id": "api"' not in payload:
        raise SystemExit("Protected rule payload no longer binds the api service")
    reports["authorizer"]["config"]["payload"] = payload.replace('"service_id": "api"', '"service_id": "reports"')
    rules.append(reports)
# Only the reports mutators differ between the modes, so a mode can be reapplied.
if credential_mode == "sanitized":
    header = copy.deepcopy(api_rule["mutators"][1])
    header["config"]["headers"]["Authorization"] = ""
    header["config"]["headers"]["Cookie"] = ""
    reports["mutators"] = [header]
elif credential_mode == "legacy":
    reports["mutators"] = copy.deepcopy(api_rule["mutators"])
    reports["mutators"][1]["config"]["headers"].pop("Cookie", None)
else:
    raise SystemExit(f"Unsupported reports credential mode: {credential_mode}")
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
    "${helper_command[@]}" machine-api /app/.venv/bin/python /app/scripts/ory_policy_flows.py
  elif [[ "$mode" == verify-adoption ]]; then
    "${helper_command[@]}" fastapi-template /app/.venv/bin/python /app/scripts/ory_gateway_flows.py \
      verify-adoption "$expected"
  elif [[ "$mode" == gateway-lifecycle || "$mode" == gateway-admitted || "$mode" == gateway-reports-probe ||
    "$mode" == gateway-operator-fixture || "$mode" == gateway-operator-probe ]]; then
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

assert_private_listeners() {
  local public_container machine_container operator_container public_image machine_image operator_image
  local forbidden_env='import os,sys; sys.exit(1 if any(key in os.environ for key in ("GATEWAY_POLICY_TOKEN", "KRATOS_REGISTRATION_TOKEN")) else 0)'
  local exact_operator_refusal='import httpx,sys; r=httpx.get("http://127.0.0.1:8000/_admin/platform/v1/me"); sys.exit(0 if r.status_code == 403 and r.content == b"{\"detail\":\"Operator access denied\"}" else 1)'
  local listener_env='import os,sys; sys.exit(0 if all(os.environ.get(key) for key in ("KRATOS_ADMIN_URL", "GATEWAY_POLICY_TOKEN", "KRATOS_REGISTRATION_TOKEN")) else 1)'
  local wrong_machine_credential='import httpx,sys; c=httpx.Client(base_url="http://127.0.0.1:8000"); h=c.get("/health"); r=c.post("/_admin/internal/check-service", json={"subject":"00000000-0000-4000-8000-000000000157","service_id":"api"}, headers={"X-Gateway-Policy":"wrong-policy-credential"}); sys.exit(0 if h.status_code == 200 and r.status_code == 403 else 1)'
  if ! run_candidate_compose --profile console up --detach --wait --no-deps operator-api; then
    echo "Could not start the optional operator listener" >&2
    report_services
    return 1
  fi
  for service in fastapi-template operator-api; do
    if ! run_candidate_compose --profile console exec -T "$service" /app/.venv/bin/python -c "$forbidden_env"; then
      echo "A public or operator process received a callback credential" >&2
      return 1
    fi
  done
  if ! "${compose[@]}" exec -T machine-api /app/.venv/bin/python -c "$listener_env"; then
    echo "The machine listener did not receive its own private caller configuration" >&2
    return 1
  fi
  if ! "${compose[@]}" exec -T machine-api /app/.venv/bin/python -c "$wrong_machine_credential"; then
    echo "The machine loopback refused neither its health probe nor a wrong policy credential" >&2
    return 1
  fi
  if ! run_candidate_compose --profile console exec -T operator-api /app/.venv/bin/python -c "$exact_operator_refusal"; then
    echo "The operator loopback probe did not return its exact F2 refusal" >&2
    return 1
  fi
  public_container="$("${compose[@]}" ps -q fastapi-template)"
  machine_container="$("${compose[@]}" ps -q machine-api)"
  operator_container="$(run_candidate_compose --profile console ps -q operator-api)"
  if [[ -z "$public_container" || -z "$machine_container" || -z "$operator_container" ]]; then
    echo "Could not resolve all running API listener containers" >&2
    return 1
  fi
  public_image="$(docker inspect --format '{% raw %}{{.Image}}{% endraw %}' "$public_container")"
  machine_image="$(docker inspect --format '{% raw %}{{.Image}}{% endraw %}' "$machine_container")"
  operator_image="$(docker inspect --format '{% raw %}{{.Image}}{% endraw %}' "$operator_container")"
  if [[ "$public_image" != "$machine_image" || "$public_image" != "$operator_image" ]]; then
    echo "Public, machine and operator listeners do not run the same image" >&2
    return 1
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
  operator_login_suffix="${login#gateway_op_}"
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

assert_operator_job_records() {
  local identity_id="$1"
  local service_id subject_id subject_record audit_rows
  service_id="$("${compose[@]}" exec -T postgres psql -X -qAt -U "$POSTGRES_USER" -d app \
    -c "SELECT id FROM gateway_service WHERE service_id = 'api';")" || return 1
  subject_id="$(jq -er '.subject_id' <<< "$operator_adopt_result")" || return 1
  subject_record="$("${compose[@]}" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 \
    -U "$POSTGRES_USER" -d app -v "subject_id=$subject_id" <<'SQL'
SELECT json_build_object(
  'subject_id', id,
  'identity_id', kratos_identity_id,
  'state', state
)
FROM gateway_subject
WHERE id = :'subject_id'::uuid;
SQL
  )" || return 1
  jq -e --arg subject "$subject_id" --arg identity "$identity_id" \
    '.subject_id == $subject and .identity_id == $identity and .state == "active"' \
    <<< "$subject_record" >/dev/null || {
    echo "Operator adoption did not persist the active returned subject and identity" >&2
    return 1
  }
  audit_rows="$("${compose[@]}" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 \
    -U "$POSTGRES_USER" -d app -v "service_id=$service_id" -v "subject_id=$subject_id" <<'SQL'
SELECT COALESCE(json_agg(json_build_object(
  'resource_type', resource_type,
  'resource_id', resource_id,
  'operation', details->>'operation',
  'outcome', details->>'outcome',
  'operator_id', details->>'operator_id'
) ORDER BY created_at), '[]'::json)
FROM activity_log
WHERE (resource_type = 'gateway_service' AND resource_id = :'service_id'::uuid)
   OR (resource_type = 'gateway_subject' AND resource_id = :'subject_id'::uuid);
SQL
  )" || return 1
  operator_audit_result="$audit_rows"
  jq -e --arg service "$service_id" --arg subject "$subject_id" \
    --arg operator "$operator_login_suffix" '
      length == 2
      and ([.[] | select(
        .resource_type == "gateway_service" and .resource_id == $service
        and .operation == "enroll_service" and .outcome == "enrolled"
        and .operator_id == $operator
      )] | length) == 1
      and ([.[] | select(
        .resource_type == "gateway_subject" and .resource_id == $subject
        and .operation == "adopt" and .outcome == "active"
        and .operator_id == $operator
      )] | length) == 1
    ' <<< "$audit_rows" >/dev/null || {
    echo "Operator enrollment and adoption audit rows did not match their resources and actor" >&2
    return 1
  }
}

# A signed-in, verified identity that no registration hook or operator has mapped.
create_operator_identity() {
  local record identity_id
  record="$(run_helper gateway-operator-fixture)" || return 1
  identity_id="$(jq -er '.identity_id' <<< "$record")" || return 1
  run_helper verify-adoption "$identity_id" >/dev/null || return 1
  printf '%s\n' "$identity_id"
}

expect_operator_access() {
  local expected="$1" checkpoint="$2"
  if ! ORY_EXPECTED_STATUS="$expected" run_helper gateway-operator-probe >/dev/null; then
    echo "Unexpected gateway access for the operator fixture: $checkpoint" >&2
    return 1
  fi
}

application_link_count() {
  "${compose[@]}" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d app \
    -v "identity_id=$1" <<'SQL'
SELECT count(*) FROM app_user WHERE kratos_identity_id = :'identity_id'::uuid;
SQL
}

teardown_project() {
  run_candidate_compose --profile console down --volumes --remove-orphans
  compose_started=false
  docker image rm "$image_name" >/dev/null
  rm -rf -- "$config_dir"
  config_dir=""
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
  helper_outputs+="${operator_missing_dsn_result:-}${operator_enroll_result:-}"
  helper_outputs+="${operator_adopt_result:-}${operator_audit_result:-}"
  helper_outputs+="${operator_map_result:-}"
  helper_outputs+="${legacy_report_observation:-}${sanitized_report_observation:-}"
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
    os.environ.get("KRATOS_REGISTRATION_TOKEN", ""),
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
assert_private_listeners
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
teardown_project

new_project registration
write_registration_override
if ! run_candidate_compose build fastapi-template; then
  echo "Candidate application build failed before the Ory Compose rehearsal" >&2
  report_services
  exit 1
fi
compose_started=true
if ! run_candidate_compose up --detach --wait postgres; then
  echo "Could not start Postgres for the one-off migration rehearsal" >&2
  report_services
  exit 1
fi
if ! run_candidate_compose run --rm -T --no-deps app-migrate; then
  echo "The one-off application migration rehearsal failed" >&2
  report_services
  exit 1
fi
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
if [[ ! "$operator_login_suffix" =~ ^[0-9a-f]{32}$ ]]; then
  echo "Disposable operator login did not have the required 32-character suffix" >&2
  exit 1
fi
operator_api_service_count="$("${compose[@]}" exec -T postgres psql -X -qAt -U "$POSTGRES_USER" -d app \
  -c "SELECT count(*) FROM gateway_service WHERE service_id = 'api';")"
if [[ "$operator_api_service_count" != 0 ]]; then
  echo "The operator job rehearsal must begin without an api service" >&2
  exit 1
fi
operator_missing_dsn_result="$(run_candidate_compose_without_operator_dsn \
  run --rm -T --no-deps gateway-operator enroll api 2>&1)" && {
  echo "Gateway operator job accepted a missing personal database URL" >&2
  exit 1
}
if [[ "$operator_missing_dsn_result" != *"GATEWAY_OPERATOR_DATABASE_URL is required"* ]]; then
  echo "Gateway operator job failed for a reason other than its missing personal database URL" >&2
  exit 1
fi
operator_api_service_count="$("${compose[@]}" exec -T postgres psql -X -qAt -U "$POSTGRES_USER" -d app \
  -c "SELECT count(*) FROM gateway_service WHERE service_id = 'api';")"
if [[ "$operator_api_service_count" != 0 ]]; then
  echo "A missing personal database URL created the api service" >&2
  exit 1
fi
operator_serving_containers_before="$("${compose[@]}" ps -q fastapi-template machine-api oathkeeper | sort)"
if [[ -z "$operator_serving_containers_before" ]] || ! run_helper ready >/dev/null; then
  echo "Application and gateway must be ready before the one-off operator job" >&2
  exit 1
fi
operator_enroll_result="$(run_operator_job enroll api)"
jq -e '.status == "enrolled" and .service_id == "api"' <<< "$operator_enroll_result" >/dev/null || {
  echo "The one-off operator job did not enroll api" >&2
  exit 1
}
operator_enroll_database_after="$(database_snapshot "$registration_identities")"
if [[ "$operator_enroll_database_after" != "$registration_database_before" ]]; then
  echo "Operator enrollment changed existing application identity mappings" >&2
  exit 1
fi
operator_serving_containers_after="$("${compose[@]}" ps -q fastapi-template machine-api oathkeeper | sort)"
if [[ "$operator_serving_containers_before" != "$operator_serving_containers_after" ]] || ! run_helper ready >/dev/null; then
  echo "The one-off enrollment changed a serving container or readiness" >&2
  exit 1
fi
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
# Staged cut-over: enrollment and adoption must not admit an unmapped identity.
# The unadopted identity stays denied; the adopted one is admitted only after
# traffic stops, it is mapped and the application and gateway are recreated.
unadopted_prefix="$(python3 -c 'import secrets; print(secrets.token_hex(5), end="")')"
registration_prefix="$unadopted_prefix"
create_operator_identity >/dev/null
registration_prefix="$(python3 -c 'import secrets; print(secrets.token_hex(5), end="")')"
operator_identity_id="$(create_operator_identity)"
operator_email="operator-${registration_prefix}@example.com"
operator_user_id="$("${compose[@]}" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 \
  -U "$POSTGRES_USER" -d app -v "email=$operator_email" <<'SQL'
INSERT INTO app_user (id, email, name) VALUES (gen_random_uuid(), :'email', 'Operator Fixture') RETURNING id;
SQL
)"
expect_operator_access 403 "before adoption"
operator_serving_containers_before="$("${compose[@]}" ps -q fastapi-template machine-api oathkeeper | sort)"
operator_adopt_result="$(run_operator_job adopt "$operator_identity_id")"
jq -e --arg identity "$operator_identity_id" \
  '.status == "active" and .identity_id == $identity and (.subject_id | length) > 0' \
  <<< "$operator_adopt_result" >/dev/null || {
  echo "The one-off operator job did not adopt the verified fixture identity" >&2
  exit 1
}
operator_serving_containers_after="$("${compose[@]}" ps -q fastapi-template machine-api oathkeeper | sort)"
if [[ "$operator_serving_containers_before" != "$operator_serving_containers_after" ]] || ! run_helper ready >/dev/null; then
  echo "The one-off adoption changed a serving container or readiness" >&2
  exit 1
fi
assert_operator_job_records "$operator_identity_id"
operator_link_count="$(application_link_count "$operator_identity_id")"
if [[ "$operator_link_count" != 0 ]]; then
  echo "Enrollment or adoption created an application identity link" >&2
  exit 1
fi
# The gateway policy now admits the identity; the application itself refuses it.
expect_operator_access 401 "after adoption, before mapping"
operator_retained_before="$("${compose[@]}" ps -q postgres kratos | sort)"
"${compose[@]}" stop oathkeeper fastapi-template machine-api
operator_running="$("${compose[@]}" ps --status running --services)"
if grep -Eqx 'oathkeeper|fastapi-template|machine-api' <<< "$operator_running"; then
  echo "The application or gateway kept serving before the identity was mapped" >&2
  exit 1
fi
operator_subject_id="$(jq -er '.subject_id' <<< "$operator_adopt_result")"
operator_map_result="$(run_operator_job map-user "$operator_subject_id" --user-id "$operator_user_id")"
jq -e --arg subject "$operator_subject_id" --arg user "$operator_user_id" \
  '.subject_id == $subject and .user_id == $user' <<< "$operator_map_result" >/dev/null || {
  echo "The one-off operator job did not map the explicit application user" >&2
  exit 1
}
operator_link_count="$(application_link_count "$operator_identity_id")"
if [[ "$operator_link_count" != 1 ]]; then
  echo "The explicit application mapping was not persisted" >&2
  exit 1
fi
run_candidate_compose up --detach --no-deps --force-recreate fastapi-template machine-api oathkeeper
wait_until_ready >/dev/null
if [[ "$("${compose[@]}" ps -q postgres kratos | sort)" != "$operator_retained_before" ]]; then
  echo "The application and gateway switch recreated Postgres or Kratos" >&2
  exit 1
fi
expect_operator_access 200 "after mapping and the switch"
registration_prefix="$unadopted_prefix"
expect_operator_access 403 "unadopted identity after the switch"
assert_no_secret_artifacts
teardown_project

# What reports receives from a copied application rule, then from the documented one.
new_project reports-probe
write_policy_override
add_second_upstream legacy
compose_up
provision_gateway_operator
legacy_report_observation="$(run_helper gateway-reports-probe)"
printf 'Legacy reports credential observations: %s\n' "$legacy_report_observation"
jq -e '
  (.without_caller_authorization.authorization_nonempty == true)
  and (.without_caller_authorization.cookie_nonempty == true)
  and (.with_caller_authorization.authorization_nonempty == true)
  and (.with_caller_authorization.cookie_nonempty == true)
  and .without_caller_authorization.user_id_present == true
  and .without_caller_authorization.email_present == true
  and .with_caller_authorization.user_id_present == true
  and .with_caller_authorization.email_present == true
' <<< "$legacy_report_observation" >/dev/null || {
  echo "Legacy reports probe did not capture separate credential and identity evidence" >&2
  exit 1
}
add_second_upstream sanitized
if ! "${compose[@]}" up --detach --no-deps --force-recreate oathkeeper; then
  echo "Oathkeeper did not reload the sanitized reports rule" >&2
  report_services
  exit 1
fi
wait_until_ready >/dev/null
sanitized_report_observation="$(run_helper gateway-reports-probe)"
printf 'Sanitized reports credential observations: %s\n' "$sanitized_report_observation"
jq -e '
  .without_caller_authorization.authorization_nonempty == false
  and .without_caller_authorization.cookie_nonempty == false
  and .with_caller_authorization.authorization_nonempty == false
  and .with_caller_authorization.cookie_nonempty == false
  and .without_caller_authorization.user_id_present == true
  and .without_caller_authorization.email_present == true
  and .with_caller_authorization.user_id_present == true
  and .with_caller_authorization.email_present == true
' <<< "$sanitized_report_observation" >/dev/null || {
  echo "Sanitized reports probe observed a credential or missing verified identity header" >&2
  exit 1
}
assert_no_secret_artifacts
teardown_project

# Gateway policy: its own disposable project, with registration left disabled.
new_project policy
write_policy_override
add_second_upstream sanitized
compose_up
provision_gateway_operator
policy_contract_result="$(run_helper policy-contract)"
printf 'Pinned gateway policy contract: %s\n' "$policy_contract_result"
registration_prefix="$(python3 -c 'import secrets; print(secrets.token_hex(5), end="")')"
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
