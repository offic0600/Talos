#!/usr/bin/env python3
"""Manual check script: verify Flow token refresh works.

This script is NOT part of pytest. Run it by hand ONLY when the host's
Flow token is already expired (or close to expiry):

    python3 scripts/check_flow_refresh.py

What it does:
  1. Read ~/.hermes/mcp-tokens/flow.json, record current expires_at.
  2. If the token has NOT expired, exit with a message saying so —
     this script only runs when the token is actually expired.
  3. If expired, use the scheduler's Flow client to send a read-only
     request (get_workspace), which triggers the MCP OAuth layer to
     refresh the token automatically.
  4. Re-read flow.json, check if expires_at changed to a newer value.
  5. Print the result (old vs new expires_at, whether it changed).

This script writes to the host's flow.json (via the OAuth client's
refresh mechanism). It does NOT print token values.
"""
import sys
import os
import json
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

os.environ.setdefault("HERMES_KANBAN_DB", str(Path.home() / ".hermes" / "kanban" / "kanban.db"))
os.environ.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))


def main():
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    token_path = os.path.join(hermes_home, "mcp-tokens", "flow.json")

    if not os.path.exists(token_path):
        print(f"ERROR: token file not found: {token_path}")
        sys.exit(1)

    with open(token_path) as f:
        token_data = json.load(f)

    old_expires = token_data.get("expires_at", 0)
    now = time.time()
    remaining = old_expires - now

    print(f"Token file: {token_path}")
    print(f"Old expires_at: {old_expires}")
    print(f"Remaining: {int(remaining)}s ({int(remaining / 60)} min)")

    if remaining > 0:
        print(f"Token has NOT expired (remaining={int(remaining)}s).")
        print("This script only runs when the token is actually expired.")
        print("To test refresh anyway, wait for the token to expire, then re-run.")
        sys.exit(0)

    print("\nToken is expired. Sending read-only request via Flow client...")
    print("(This triggers the MCP OAuth layer to refresh the token.)\n")

    # Import here so the env vars are set first
    from talos.executor.spawn import _refresh_flow_token

    result = _refresh_flow_token()

    if result is None:
        print("RESULT: Refresh FAILED — _refresh_flow_token returned None.")
        print("Possible causes:")
        print("  - refresh_token expired on server side (HTTP 400)")
        print("  - OAuth client needs interactive re-authorization")
        print("  - Network error")
        sys.exit(1)

    new_expires = result.get("expires_at", 0)
    new_remaining = new_expires - time.time()

    print(f"New expires_at: {new_expires}")
    print(f"New remaining: {int(new_remaining)}s ({int(new_remaining / 60)} min)")

    if new_expires > old_expires:
        print("\n✅ Refresh SUCCEEDED — expires_at changed to a newer value.")
    else:
        print("\n❌ Refresh FAILED — expires_at did not change.")
        sys.exit(1)


if __name__ == "__main__":
    main()
