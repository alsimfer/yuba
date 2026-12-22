#!/usr/bin/env bash
# Install the wheel from a dist directory into a fresh venv and smoke-test it: scripts/smoke-wheel.sh <dist-dir>
set -euo pipefail

venv=$(mktemp -d)
trap 'rm -rf "$venv"' EXIT
uv venv --quiet "$venv"
uv pip install --quiet --python "$venv" "$1"/*.whl
if "$venv/bin/python" -c 'import yuba_verify' 2>/dev/null; then
    echo "yuba_verify must not be in the wheel" >&2
    exit 1
fi
"$(dirname "$0")/smoke.sh" "$venv/bin/yuba"
