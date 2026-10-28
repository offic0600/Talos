#!/bin/bash
# launchd ExecStart wrapper for the Talos scheduler.
# Sources talos.env + .env, sets PATH, and runs unbuffered Python.
# Supports TALOS_REPO_DIR env var (set by launchd plist).

set -euo pipefail

# Source environment files
if [ -f "$HOME/.hermes/talos.env" ]; then
    set -a; source "$HOME/.hermes/talos.env"; set +a
fi
if [ -f "$HOME/.hermes/.env" ]; then
    set -a; source "$HOME/.hermes/.env"; set +a
fi

# PATH must include Docker
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Applications/Docker.app/Contents/Resources/bin

# Resolve repo + hermes-agent paths
REPO_DIR="${TALOS_REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
HERMES_AGENT="${HERMES_HOME:-$HOME/.hermes}/hermes-agent"
export PYTHONPATH="${REPO_DIR}:${HERMES_AGENT}"

# Self-check: warn if this script differs from the repo copy (non-fatal;
# the authoritative check is in Python self_check item 6).
SCRIPT_SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
SCRIPT_REPO="${REPO_DIR}/deploy/run-scheduler.sh"
if [ "$SCRIPT_SELF" != "$SCRIPT_REPO" ] && [ -f "$SCRIPT_REPO" ]; then
    SELF_SHA=$(shasum -a 256 "$SCRIPT_SELF" 2>/dev/null | cut -d' ' -f1) || true
    REPO_SHA=$(shasum -a 256 "$SCRIPT_REPO" 2>/dev/null | cut -d' ' -f1) || true
    if [ -n "$SELF_SHA" ] && [ -n "$REPO_SHA" ] && [ "$SELF_SHA" != "$REPO_SHA" ]; then
        echo "[WARN] run-scheduler.sh: deployed copy ($SELF_SHA) differs from repo ($REPO_SHA)" >&2
    fi
fi

# Unbuffered stdout/stderr
export PYTHONUNBUFFERED=1

cd "$REPO_DIR"

# Use hermes venv python (3.14) — it has httpx2 + mcp which /usr/local/bin/python3 (3.12) lacks.
# Tests use /usr/local/bin/python3 (3.12) with pytest; production runs use venv python (3.14).
# Pass through any arguments (e.g. --once).
HERMES_VENV="${HERMES_HOME:-$HOME/.hermes}/hermes-agent/venv/bin/python"
exec "$HERMES_VENV" -u -m talos.scheduler.main "$@"
