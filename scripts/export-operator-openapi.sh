#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
SPECS_DIR="${PROJECT_DIR}/../private-specs"
OUTPUT="${SPECS_DIR}/openapi.json"

mkdir -p "$SPECS_DIR"
temporary_output="$(mktemp "${SPECS_DIR}/.openapi.json.XXXXXX")"
trap 'rm -f "$temporary_output"' EXIT
chmod 600 "$temporary_output"

cd "$PROJECT_DIR"
uv run python -c '
import json

from fastapi_template.operator_api import create_operator_app

print(json.dumps(create_operator_app().openapi(), indent=2))
' > "$temporary_output"

chmod 600 "$temporary_output"
mv -f "$temporary_output" "$OUTPUT"
trap - EXIT
