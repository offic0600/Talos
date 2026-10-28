"""Proactive Flow token refresh — shared by scheduler and executor.

The Flow refresh token only works BEFORE the access token expires on the
server side. The MCP SDK only refreshes AFTER expiry. So we must
proactively pre-expire the local cache to trigger refresh while the
real token is still server-valid.

Public API: ensure_flow_token_fresh(min_remaining_s) -> bool
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional


# ── Thin wrappers over hermes internals (mockable in tests) ─────────────

async def _acquire_fence(path: Path, **kw: Any) -> int:
    """Acquire the cross-process refresh fence for a token file."""
    import sys
    agent_path = os.environ.get(
        "HERMES_AGENT_PATH",
        os.path.expanduser("~/.hermes/hermes-agent"),
    )
    if agent_path not in sys.path:
        sys.path.insert(0, agent_path)
    from tools.mcp_oauth import acquire_refresh_fence
    return await acquire_refresh_fence(path, **kw)


def _release_fence(fd: int) -> None:
    """Release the refresh fence."""
    import sys
    agent_path = os.environ.get(
        "HERMES_AGENT_PATH",
        os.path.expanduser("~/.hermes/hermes-agent"),
    )
    if agent_path not in sys.path:
        sys.path.insert(0, agent_path)
    from tools.mcp_oauth import release_refresh_fence
    release_refresh_fence(fd)


async def _invalidate_cache(server_name: str = "flow") -> bool:
    """Tell the SDK to reload tokens from disk on next request."""
    import sys
    agent_path = os.environ.get(
        "HERMES_AGENT_PATH",
        os.path.expanduser("~/.hermes/hermes-agent"),
    )
    if agent_path not in sys.path:
        sys.path.insert(0, agent_path)
    from tools.mcp_oauth_manager import get_manager
    manager = get_manager()
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    return await manager.invalidate_if_disk_changed(
        server_name, hermes_home=hermes_home
    )


def _atomic_write_json(path: Path | str, data: dict, **kw: Any) -> None:
    """Atomically write JSON to a file (temp + rename)."""
    import sys
    agent_path = os.environ.get(
        "HERMES_AGENT_PATH",
        os.path.expanduser("~/.hermes/hermes-agent"),
    )
    if agent_path not in sys.path:
        sys.path.insert(0, agent_path)
    from utils import atomic_json_write
    atomic_json_write(Path(path), data, **kw)


async def _trigger_flow_request() -> None:
    """Send a read-only Flow MCP request to trigger SDK token refresh."""
    from talos.scheduler.flow import SchedulerFlowClient
    client = SchedulerFlowClient()
    await client._call_tool("get_workspace", {})


# ── Token helpers ────────────────────────────────────────────────────────

def _token_path() -> Path:
    """Resolve the flow.json token path from HERMES_HOME."""
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    return Path(hermes_home) / "mcp-tokens" / "flow.json"


def _read_token(path: Path) -> dict | None:
    """Read flow.json, return the dict or None."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None


def _remaining(data: dict) -> float:
    """Remaining seconds until token expiry."""
    return data.get("expires_at", 0) - time.time()


def _sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── Default log function ─────────────────────────────────────────────────

def _default_log(kind: str, **kw: Any) -> None:
    """Log to executor.jsonl via talos.executor.constants.log_event."""
    try:
        from talos.executor.constants import log_event
        log_event(kind, **kw)
    except Exception:
        pass  # best-effort


# ── Public API ───────────────────────────────────────────────────────────

def ensure_flow_token_fresh(
    min_remaining_s: float,
    *,
    log_fn: Callable[..., None] = _default_log,
) -> bool:
    """Ensure the Flow token has at least ``min_remaining_s`` seconds left.

    If the token already has enough remaining time, returns True immediately.
    Otherwise, proactively pre-expires the local cache to trigger the SDK's
    refresh mechanism BEFORE the server-side access token actually expires
    (the refresh token only works while the access token is still valid).

    Steps:
      1. Read remaining time. If >= min_remaining_s, return True.
      2. Acquire the cross-process refresh fence.
      3. Re-read remaining (another process may have refreshed). If enough, return True.
      4. Pre-expire: rewrite flow.json with expires_at = now - 1, preserving
         all other fields. Atomic write (temp + rename).
      5. Call invalidate_if_disk_changed so SDK reloads from disk.
      6. Send a read-only Flow request — SDK sees expired token, uses
         refresh_token while it's still server-valid.
      7. Re-read flow.json: if expires_at is newer AND sha256 changed → success.
         Otherwise log flow_token_refresh_failed and return False.

    Returns:
        True if the token is fresh enough (was already, or refreshed successfully).
        False if refresh was needed but failed.

    Token values never appear in logs — only timestamps, sha256 prefixes, and booleans.
    """
    path = _token_path()
    data = _read_token(path)
    if data is None:
        log_fn("flow_token_refresh_failed",
               msg="flow.json not found or unreadable")
        return False

    # Step 1: sufficient remaining → done
    if _remaining(data) >= min_remaining_s:
        return True

    old_expires = data.get("expires_at", 0)
    old_sha = _sha256(path)

    # Step 2: acquire fence (to serialize with other processes)
    try:
        fd = asyncio.run(_acquire_fence(path))
    except Exception as e:
        log_fn("flow_token_refresh_failed",
               msg=f"refresh fence acquisition failed: {e}")
        return False

    try:
        # Step 3: re-read after fence — another process may have refreshed
        data = _read_token(path)
        if data is not None and _remaining(data) >= min_remaining_s:
            return True

        if data is None:
            log_fn("flow_token_refresh_failed",
                   msg="flow.json disappeared after fence")
            return False

        # Step 4: pre-expire the local cache, preserving all other fields
        pre_expired = dict(data)  # shallow copy — preserves all fields
        pre_expired["expires_at"] = time.time() - 1
        try:
            _atomic_write_json(path, pre_expired, mode=0o600)
        except Exception as e:
            log_fn("flow_token_refresh_failed",
                   msg=f"pre-expire write failed: {e}")
            return False

    finally:
        # Release fence BEFORE triggering refresh — the SDK's _refresh_token
        # also acquires the same fence; if we hold it, SDK times out after 60s.
        _release_fence(fd)

    # Steps 5+6: invalidate SDK cache AND send read-only request
    # in the SAME event loop — the SDK provider's async state
    # (locks, http connections) breaks across separate asyncio.run calls.
    # The SDK will acquire the refresh fence itself during _refresh_token.
    trigger_error = None
    try:
        async def _invalidate_and_trigger():
            await _invalidate_cache()
            await _trigger_flow_request()
        asyncio.run(_invalidate_and_trigger())
    except Exception as e:
        trigger_error = e
        # SDK might have refreshed before the error (e.g. the request
        # triggered refresh but then failed for another reason)

    # Step 7: verify refresh succeeded
    # Success requires: new expires_at is in the future (not just > old_expires,
    # which could be a pre-expired value) AND sha256 changed.
    new_data = _read_token(path)
    if new_data is None:
        log_fn("flow_token_refresh_failed",
               msg="flow.json unreadable after refresh attempt")
        return False

    new_expires = new_data.get("expires_at", 0)
    new_sha = _sha256(path)
    now = time.time()

    if new_expires > now and new_sha != old_sha:
        return True

    log_fn("flow_token_refresh_failed",
           msg="expires_at not in the future or sha256 unchanged after refresh attempt; "
               "需要人工执行 hermes mcp reauth flow",
           extra={"old_expires_at": old_expires,
                  "new_expires_at": new_expires,
                  "now": now,
                  "sha_changed": new_sha != old_sha,
                  "trigger_error": str(trigger_error) if trigger_error else None})
    return False
