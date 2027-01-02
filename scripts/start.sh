#!/usr/bin/env sh
set -eu

host="${HOST:-0.0.0.0}"
port="${PORT:-8000}"
project_slug="${PROJECT_SLUG:-fastapi_template}"
forwarded_allow_ips="${FORWARDED_ALLOW_IPS-10.42.0.0/16}"
target="${1-}"

if [ "$#" -gt 1 ]; then
  echo "Usage: scripts/start.sh [available private target]" >&2
  exit 2
fi

case "$target" in
  "")
    set -- "${project_slug}.main:app"
    ;;
  # COPIER:PROFILE-INTEGRATION-BEGIN
  operator)
    set -- "${project_slug}.operator_api:create_operator_app" --factory
    ;;
  # COPIER:PROFILE-INTEGRATION-END
  # COPIER:PROFILE-ORY-BEGIN
  machine)
    set -- "${project_slug}.machine_api:create_machine_app" --factory
    ;;
  # COPIER:PROFILE-ORY-END
  *)
    echo "Unknown application target: ${target}" >&2
    exit 2
    ;;
esac

exec /app/.venv/bin/uvicorn "$@" \
  --host "${host}" \
  --port "${port}" \
  --proxy-headers \
  --forwarded-allow-ips "${forwarded_allow_ips}" \
  --log-config "${project_slug}/core/logging.yaml"
