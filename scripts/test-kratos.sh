#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

project="kratos-test-$$"
export KRATOS_PORT="${KRATOS_PORT:-4433}"
export FASTAPI_IMAGE="kratos-test-$$:local"
if [[ ! "$KRATOS_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || (( KRATOS_PORT > 65535 )); then
  echo "KRATOS_PORT must be an integer from 1 to 65535" >&2
  exit 2
fi
config_dir="$(mktemp -d "${TMPDIR:-/tmp}/kratos-config.XXXXXX")"
export KRATOS_CONFIG_DIR="$config_dir"
compose=(docker compose --project-name "$project" --file "$PROJECT_ROOT/compose.kratos.yaml")
compose_started=false

report_services() {
  "${compose[@]}" ps --all >&2 || true
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ "$compose_started" == true ]] && ! "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1; then
    echo "Compose cleanup failed for project $project" >&2
    [[ "$status" -ne 0 ]] || status=1
  fi
  if docker image inspect "$FASTAPI_IMAGE" >/dev/null 2>&1 \
    && ! docker image rm "$FASTAPI_IMAGE" >/dev/null 2>&1; then
    echo "Image cleanup failed for $FASTAPI_IMAGE" >&2
    [[ "$status" -ne 0 ]] || status=1
  fi
  rm -rf -- "$config_dir"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"$PROJECT_ROOT/scripts/prepare-kratos.sh"
"${compose[@]}" config --quiet
compose_started=true
if ! "${compose[@]}" up --build --detach; then
  echo "Compose startup failed for project $project" >&2
  report_services
  exit 1
fi

request_status() {
  local output_file="$1"
  shift
  local status
  status="$(curl --connect-timeout 2 --max-time 15 --silent --output "$output_file" \
    --write-out '%{http_code}' "$@" 2>/dev/null)" || status=000
  printf '%s' "$status"
}

wait_for_http() {
  local service="$1"
  local url="$2"
  local body="$3"
  local status=000
  for ((attempt = 1; attempt <= 60; attempt++)); do
    status="$(request_status "$body" --header 'Accept: application/json' "$url")"
    [[ "$status" == 200 ]] && return 0
    sleep 1
  done
  echo "$service readiness failed (HTTP status $status)" >&2
  report_services
  return 1
}

kratos_url="http://127.0.0.1:${KRATOS_PORT}"
api_status=000
for ((attempt = 1; attempt <= 60; attempt++)); do
  if api_status="$("${compose[@]}" exec -T fastapi-template /app/.venv/bin/python -c '
from urllib.error import HTTPError
from urllib.request import urlopen

try:
    with urlopen("http://127.0.0.1:8000/health", timeout=2) as response:
        print(response.status)
except HTTPError as error:
    print(error.code)
except OSError:
    print("000")
' 2>/dev/null)"; then
    [[ "$api_status" == 200 ]] && break
  else
    api_status=000
  fi
  if (( attempt == 60 )); then
    echo "FastAPI readiness failed (HTTP status $api_status)" >&2
    report_services
    exit 1
  fi
  sleep 1
done

wait_for_http "Kratos" "$kratos_url/self-service/registration/api" "$config_dir/kratos-health.json"

register_identity() {
  local email="$1"
  local first_name="$2"
  local last_name="$3"
  local expected_name="$4"
  local flow_file="$config_dir/registration-flow.json"
  local request_file="$config_dir/registration-request.json"
  local password_file="$config_dir/registration-password"
  local response_file="$config_dir/registration-response.json"
  local flow_id status identity_id database_result query

  status="$(request_status "$flow_file" --header 'Accept: application/json' \
    "$kratos_url/self-service/registration/api")"
  if [[ "$status" != 200 ]]; then
    echo "Kratos registration flow initialization failed (HTTP status $status)" >&2
    report_services
    return 1
  fi
  if ! flow_id="$(jq -er '.id | strings' "$flow_file" 2>/dev/null)"; then
    echo "Kratos registration flow missing ID (HTTP status $status)" >&2
    return 1
  fi
  [[ "$flow_id" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] || {
    echo "Kratos returned an invalid registration flow ID (HTTP status $status)" >&2
    return 1
  }

  python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > "$password_file"
  python3 -c '
import json
import sys

email, first_name, last_name = sys.argv[1:]
password = sys.stdin.read()
payload = {"method": "password", "password": password, "traits.email": email}
if first_name and last_name:
    payload["traits.name.first"] = first_name
    payload["traits.name.last"] = last_name
print(json.dumps(payload))
' "$email" "$first_name" "$last_name" < "$password_file" > "$request_file"

  status="$(request_status "$response_file" --header 'Accept: application/json' \
    --header 'Content-Type: application/json' --request POST \
    --data-binary "@$request_file" \
    "$kratos_url/self-service/registration?flow=$flow_id")"
  if [[ "$status" != 200 ]]; then
    echo "Kratos registration failed (HTTP status $status)" >&2
    report_services
    return 1
  fi
  jq -e '.session_token | strings | length > 0' "$response_file" >/dev/null || {
    echo "Kratos registration response missing session token (HTTP status $status)" >&2
    return 1
  }
  identity_id="$(jq -er '(.identity.id // .session.identity.id) | strings' "$response_file")" || {
    echo "Kratos registration response missing identity UUID (HTTP status $status)" >&2
    return 1
  }
  [[ "$identity_id" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] || {
    echo "Kratos registration returned an invalid identity UUID (HTTP status $status)" >&2
    return 1
  }

  query="SELECT json_build_object(
    'user_count', count(DISTINCT u.id),
    'emails', COALESCE(json_agg(DISTINCT u.email), '[]'::json),
    'names', COALESCE(json_agg(DISTINCT u.name), '[]'::json),
    'owner_membership_count', count(DISTINCT m.id),
    'organization_count', count(DISTINCT o.id)
  )
  FROM app_user AS u
  LEFT JOIN membership AS m ON m.user_id = u.id AND m.role = 'owner'
  LEFT JOIN organization AS o ON o.id = m.organization_id
  WHERE u.kratos_identity_id = :'identity_id';"
  if ! database_result="$("${compose[@]}" exec -T postgres psql -X -qAt \
    --username app --dbname app --set ON_ERROR_STOP=1 --set "identity_id=$identity_id" <<< "$query")"; then
    echo "Application database query failed for Kratos registration" >&2
    report_services
    return 1
  fi
  if ! jq -e --arg email "$email" --arg name "$expected_name" \
    '.user_count == 1 and .emails == [$email] and .names == [$name]
    and .owner_membership_count == 1 and .organization_count == 1' \
    <<< "$database_result" >/dev/null; then
    echo "Application database did not contain the expected owner registration" >&2
    return 1
  fi
}

email_prefix="kratos-$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
register_identity "$email_prefix-named@example.com" "Kratos" "Tester" "Kratos Tester"
register_identity "$email_prefix-fallback@example.com" "" "" "$email_prefix-fallback"

"${compose[@]}" down --remove-orphans
compose_started=true
if ! "${compose[@]}" up --detach; then
  echo "Compose second startup failed for project $project" >&2
  report_services
  exit 1
fi
wait_for_http "Kratos after restart" "$kratos_url/self-service/registration/api" "$config_dir/kratos-restart.json"
