#!/usr/bin/env python3
"""Manual check script: verify Flow token refresh works.

This script is NOT part of pytest. Run it by hand:

    python3 scripts/check_flow_refresh.py
    python3 scripts/check_flow_refresh.py --min-remaining 3600

What it does:
  1. Calls ensure_flow_token_fresh(min_remaining) which:
     - If token has enough remaining time, returns immediately.
     - If not, acquires refresh fence, pre-expires the local cache,
       triggers a read-only Flow request to make the SDK refresh,
       then verifies expires_at changed.
  2. Prints the before/after expires_at, mtime, sha256, and result.

This script writes to the host's flow.json (via the SDK's refresh
mechanism). It does NOT print token values.
"""
import sys
import os
import json
import time
import hashlib
import argparse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

os.environ.setdefault("HERMES_KANBAN_DB", str(Path.home() / ".hermes" / "kanban" / "kanban.db"))
os.environ.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stat(path: Path) -> dict:
    import stat as st_module
    data = json.loads(path.read_text())
    return {
        "expires_at": data.get("expires_at", 0),
        "remaining_s": int(data.get("expires_at", 0) - time.time()),
        "mtime": path.stat().st_mtime,
        "sha256": _sha256(path),
    }


def main():
    parser = argparse.ArgumentParser(description="Check/refresh Flow token")
    parser.add_argument("--min-remaining", type=int, default=0,
                        help="Minimum remaining seconds required (default: 0 = only if expired)")
    args = parser.parse_args()

    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    token_path = Path(hermes_home) / "mcp-tokens" / "flow.json"

    if not token_path.exists():
        print(f"ERROR: token file not found: {token_path}")
        sys.exit(1)

    before = _stat(token_path)
    print(f"Token file: {token_path}")
    print(f"Before:")
    print(f"  expires_at: {before['expires_at']}")
    print(f"  remaining:  {before['remaining_s']}s ({before['remaining_s'] // 60} min)")
    print(f"  mtime:      {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(before['mtime']))}")
    print(f"  sha256:     {before['sha256'][:16]}...")
    print()

    min_remaining = args.min_remaining
    if min_remaining == 0:
        # Default: only refresh if already expired
        if before["remaining_s"] > 0:
            print(f"Token has {before['remaining_s']}s remaining (not expired).")
            print("Use --min-remaining N to force refresh when remaining < N seconds.")
            sys.exit(0)
        min_remaining = 1  # need at least 1s

    print(f"Calling ensure_flow_token_fresh(min_remaining={min_remaining})...")
    print()

    from talos.flow.token import ensure_flow_token_fresh
    result = ensure_flow_token_fresh(min_remaining, role="script")

    after = _stat(token_path)
    print(f"After:")
    print(f"  expires_at: {after['expires_at']}")
    print(f"  remaining:  {after['remaining_s']}s ({after['remaining_s'] // 60} min)")
    print(f"  mtime:      {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(after['mtime']))}")
    print(f"  sha256:     {after['sha256'][:16]}...")
    print()

    if result:
        print("✅ Refresh SUCCEEDED — token is fresh enough.")
        if after["expires_at"] > before["expires_at"]:
            print(f"   expires_at changed: {before['expires_at']} → {after['expires_at']}")
        if after["sha256"] != before["sha256"]:
            print(f"   sha256 changed: {before['sha256'][:16]}... → {after['sha256'][:16]}...")
    else:
        print("❌ Refresh FAILED — token is NOT fresh enough.")
        print("   需要人工执行: hermes mcp reauth flow")
        sys.exit(1)


if __name__ == "__main__":
    main()
