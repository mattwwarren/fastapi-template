#!/usr/bin/env sh
set -eu

host="${HOST:-0.0.0.0}"
port="${PORT:-8000}"
project_slug="${PROJECT_SLUG:-{{ project_slug }}}"
forwarded_allow_ips="${FORWARDED_ALLOW_IPS-10.42.0.0/16}"

exec /app/.venv/bin/uvicorn "${project_slug}.main:app" \
  --host "${host}" \
  --port "${port}" \
  --proxy-headers \
  --forwarded-allow-ips "${forwarded_allow_ips}" \
  --log-config "${project_slug}/core/logging.yaml"
