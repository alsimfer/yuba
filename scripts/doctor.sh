#!/usr/bin/env bash
# Read-only check of the development setup.
# Prints "OK|WARN|FAIL <check>: <detail>" lines, exits 0 (all OK), 1 (warnings) or 2 (failures).
# No sudo, no restarts, no writes, under ~30 s. Yuba is a CLI: no containers, timers, backups or URL.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

rc=0
ok() { echo "OK   $*"; }
warn() {
    echo "WARN $*"
    [ "$rc" -ge 1 ] || rc=1
}
fail() {
    echo "FAIL $*"
    rc=2
}

for tool in uv node npm git; do
    if command -v "$tool" >/dev/null 2>&1; then ok "tool $tool: $(command -v "$tool")"; else fail "tool $tool: not installed"; fi
done
if command -v tofu >/dev/null 2>&1; then
    ok "tool tofu: $(tofu version 2>/dev/null | head -n 1)"
else
    warn "tool tofu: not installed (needed only for make bar-tofu / make prove)"
fi

if [ -x .venv/bin/python ]; then ok "venv: .venv present"; else warn "venv: missing, run 'make setup'"; fi
if [ -d frontend/node_modules ]; then ok "frontend deps: installed"; else warn "frontend deps: missing, run 'make setup'"; fi

bundle=src/yuba/assets/index.html
if [ ! -f "$bundle" ]; then
    warn "bundle: $bundle not built, run 'make build-frontend'"
elif [ -n "$(find frontend/src frontend/index.html -newer "$bundle" -type f 2>/dev/null | head -n 1)" ]; then
    warn "bundle: older than frontend sources, run 'make build-frontend'"
else
    ok "bundle: $bundle up to date"
fi

cache=${YUBA_CACHE_DIR:-$HOME/.cache/yuba}
if [ -d "$cache" ]; then
    stale=$(find "$cache" -mindepth 2 -maxdepth 2 -name '.*' 2>/dev/null | wc -l | tr -d ' ')
    if [ "$stale" -gt 0 ]; then warn "module cache: $stale interrupted download(s) in $cache"; else ok "module cache: $cache"; fi
else
    ok "module cache: empty"
fi

# Logging: CLI only; errors go to stderr of the invoking terminal, nothing written to log files.
ok "logging: CLI output only, no log files to rotate"

exit "$rc"
