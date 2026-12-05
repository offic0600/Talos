"""Proactive Flow token refresh — shared by scheduler and executor.

The Flow refresh token only works BEFORE the access token expires on the
server side. The MCP SDK only refreshes AFTER expiry. So we must
proactively pre-expire the local cache to trigger refresh while the
real token is still server-valid.

Public API: ensure_flow_token_fresh(min_remaining_s, role=...) -> bool

Step 2 (评审二): added role-based log routing, expanded exception unwrapping,
diagnostic fields, success events, failure recovery (marker restore), and
consecutive-failure single alert.
"""
from __future__ import annotations

import asyncio
import hashlib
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
    from tools.mcp.oauth import acquire_refresh_fence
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
    from tools.mcp.oauth import release_refresh_fence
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
    from tools.mcp.oauth_manager import get_manager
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
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── Role-based log routing (评审二.1) ────────────────────────────────────

def _make_log_fn(role: str) -> Callable[..., None]:
    """Create a log function that routes to the correct log file based on role.

    scheduler → scheduler.jsonl (via talos.scheduler.constants.log_event)
    executor  → executor.jsonl  (via talos.executor.constants.log_event)
    script    → stdout + executor.jsonl
    """
    def _log(kind: str, **kw: Any) -> None:
        kw["role"] = role
        kw.setdefault("pid", os.getpid())
        try:
            if role == "scheduler":
                from talos.scheduler.constants import log_event
                log_event(kind, **kw)
            else:
                from talos.executor.constants import log_event
                log_event(kind, **kw)
                if role == "script":
                    # Also print to stdout for manual scripts
                    print(f"[{kind}] {json.dumps(kw, ensure_ascii=False, default=str)}")
        except Exception:
            pass  # best-effort

    return _log


# ── Exception unwrapping (评审二.2) ──────────────────────────────────────

def _unwrap_exceptions(exc: BaseException) -> list[dict]:
    """Recursively unwrap ExceptionGroup / __cause__ / __context__ chains.

    Returns a list of dicts, each with:
    - type: full exception type name (e.g. tools.mcp_oauth.RefreshFenceTimeout)
    - message: redacted + truncated to 300 chars
    - http_status: HTTP status code if available (int or None)
    - error_code: error code from response JSON if available (e.g. invalid_grant)

    Never includes access_token, refresh_token, or Authorization headers.
    """
    from talos.executor.redact import redact_string

    results: list[dict] = []
    _seen: set[int] = set()

    def _walk(e: BaseException) -> None:
        if id(e) in _seen:
            return
        _seen.add(id(e))

        entry: dict[str, Any] = {
            "type": type(e).__module__ + "." + type(e).__qualname__,
            "message": redact_string(str(e))[:300],
            "http_status": None,
            "error_code": None,
        }

        # Extract HTTP status and error code from common exception shapes
        # httpx.HTTPStatusError has .response
        resp = getattr(e, "response", None)
        if resp is not None:
            status = getattr(resp, "status_code", None)
            if status is not None:
                entry["http_status"] = int(status)
            # Try to get error code from response JSON
            try:
                body = resp.json() if hasattr(resp, "json") else {}
                if isinstance(body, dict):
                    err = body.get("error")
                    if err:
                        entry["error_code"] = redact_string(str(err))[:100]
            except Exception:
                pass

        results.append(entry)

        # Recurse into ExceptionGroup subexceptions
        if isinstance(e, BaseExceptionGroup):
            for sub in e.exceptions:
                _walk(sub)

        # Recurse into __cause__ and __context__
        if e.__cause__ is not None and e.__cause__ is not e:
            _walk(e.__cause__)
        if e.__context__ is not None and e.__context__ is not e:
            _walk(e.__context__)

    _walk(exc)
    return results


# ── Consecutive failure state (评审二.6) ─────────────────────────────────

_STATE_FILE_NAME = "token_refresh_state.json"


def _state_file_path() -> Path:
    """Path to the cross-process consecutive-failure state file.

    Stored in TALOS_HOME so it survives process restarts.
    """
    talos_home = Path(os.environ.get("TALOS_HOME", os.path.expanduser("~/.hermes/talos")))
    return talos_home / _STATE_FILE_NAME


def _read_failure_state() -> dict:
    """Read the consecutive failure state."""
    try:
        return json.loads(_state_file_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"consecutive_failures": 0, "alert_sent": False}


def _write_failure_state(state: dict) -> None:
    """Write the consecutive failure state (atomic via os.replace).

    Known race: scheduler and executor may both write this file concurrently.
    We don't handle that — worst case is one extra alert (both see alert_sent=False,
    both send alert, both set alert_sent=True). Acceptable per 评审二.6.
    """
    path = _state_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp_path), str(path))


def _record_success() -> None:
    """Reset failure state on success."""
    _write_failure_state({"consecutive_failures": 0, "alert_sent": False})


def _record_failure_and_check_alert(log_fn: Callable) -> bool:
    """Increment failure count; return True if this is the first failure
    in a new streak (alert should be sent)."""
    state = _read_failure_state()
    state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
    should_alert = not state.get("alert_sent", False)
    if should_alert:
        state["alert_sent"] = True
    _write_failure_state(state)
    return should_alert


# ── Public API ───────────────────────────────────────────────────────────

def ensure_flow_token_fresh(
    min_remaining_s: float,
    *,
    role: str,
    log_fn: Callable[..., None] | None = None,
) -> bool:
    """Ensure the Flow token has at least ``min_remaining_s`` seconds left.

    If the token already has enough remaining time, returns True immediately
    (no log entry — avoids per-tick spam).

    Otherwise, proactively pre-expires the local cache to trigger the SDK's
    refresh mechanism BEFORE the server-side access token actually expires.

    Args:
        min_remaining_s: Minimum remaining seconds required.
        role: "scheduler", "executor", or "script" — determines log routing.
        log_fn: Override log function (for tests). If None, uses role-based routing.

    Returns:
        True if the token is fresh enough (was already, or refreshed successfully).
        False if refresh was needed but failed.

    Diagnostic fields (评审二.3): fence_wait_ms, invalidated, trigger_ms,
    old_expires_at, new_expires_at, now, sha_changed.

    Success event (评审二.4): flow_token_refreshed.
    Failure recovery (评审二.5): restore pre-expired content on failure.
    Consecutive alert (评审二.6): alert once per failure streak.
    """
    if log_fn is None:
        log_fn = _make_log_fn(role)

    path = _token_path()
    data = _read_token(path)
    if data is None:
        log_fn("flow_token_refresh_failed",
               msg="flow.json not found or unreadable")
        if _record_failure_and_check_alert(log_fn):
            log_fn("flow_token_renewal_alert",
                   msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
                   consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
        return False

    # Step 1: sufficient remaining → done (no log to avoid per-tick spam)
    if _remaining(data) >= min_remaining_s:
        return True

    old_expires = data.get("expires_at", 0)
    old_sha = _sha256(path)
    original_bytes = path.read_bytes()  # for failure recovery (评审二.5)

    # Step 2: acquire fence (to serialize with other processes)
    fence_start = time.time()
    try:
        fd = asyncio.run(_acquire_fence(path))
    except Exception as e:
        fence_wait_ms = round((time.time() - fence_start) * 1000, 1)
        log_fn("flow_token_refresh_failed",
               msg="refresh fence acquisition failed",
               fence_wait_ms=fence_wait_ms,
               exceptions=_unwrap_exceptions(e))
        if _record_failure_and_check_alert(log_fn):
            log_fn("flow_token_renewal_alert",
                   msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
                   consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
        return False

    fence_wait_ms = round((time.time() - fence_start) * 1000, 1)

    marker_sha: Optional[str] = None  # sha after pre-expire write

    try:
        # Step 3: re-read after fence — another process may have refreshed
        data = _read_token(path)
        if data is not None and _remaining(data) >= min_remaining_s:
            # Another process refreshed while we waited for the fence
            _record_success()
            return True

        if data is None:
            log_fn("flow_token_refresh_failed",
                   msg="flow.json disappeared after fence",
                   fence_wait_ms=fence_wait_ms)
            if _record_failure_and_check_alert(log_fn):
                log_fn("flow_token_renewal_alert",
                       msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
                       consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
            return False

        # Step 4: pre-expire the local cache, preserving all other fields
        pre_expired = dict(data)  # shallow copy — preserves all fields
        pre_expired["expires_at"] = time.time() - 1
        try:
            _atomic_write_json(path, pre_expired, mode=0o600)
            marker_sha = _sha256(path)
        except Exception as e:
            log_fn("flow_token_refresh_failed",
                   msg="pre-expire write failed",
                   fence_wait_ms=fence_wait_ms,
                   exceptions=_unwrap_exceptions(e))
            if _record_failure_and_check_alert(log_fn):
                log_fn("flow_token_renewal_alert",
                       msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
                       consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
            return False

    finally:
        # Release fence BEFORE triggering refresh — the SDK's _refresh_token
        # also acquires the same fence; if we hold it, SDK times out after 60s.
        _release_fence(fd)

    # Steps 5+6: invalidate SDK cache AND send read-only request
    trigger_start = time.time()
    trigger_error = None
    invalidated = False
    try:
        async def _invalidate_and_trigger():
            nonlocal invalidated
            invalidated = await _invalidate_cache()
            await _trigger_flow_request()
        asyncio.run(_invalidate_and_trigger())
    except BaseException as e:
        # Re-raise KeyboardInterrupt / SystemExit; everything else is trigger_error
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        trigger_error = e
        # SDK might have refreshed before the error

    trigger_ms = round((time.time() - trigger_start) * 1000, 1)

    # Step 7: verify refresh succeeded
    new_data = _read_token(path)
    if new_data is None:
        log_fn("flow_token_refresh_failed",
               msg="flow.json unreadable after refresh attempt",
               fence_wait_ms=fence_wait_ms,
               invalidated=invalidated,
               trigger_ms=trigger_ms,
               old_expires_at=old_expires,
               now=time.time(),
               exceptions=_unwrap_exceptions(trigger_error) if trigger_error else None)
        _attempt_marker_restore(path, original_bytes, marker_sha, log_fn)
        if _record_failure_and_check_alert(log_fn):
            log_fn("flow_token_renewal_alert",
                   msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
                   consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
        return False

    new_expires = new_data.get("expires_at", 0)
    new_sha = _sha256(path)
    now = time.time()
    sha_changed = new_sha != old_sha

    if new_expires > now and sha_changed:
        # Success! (评审二.4)
        log_fn("flow_token_refreshed",
               fence_wait_ms=fence_wait_ms,
               invalidated=invalidated,
               trigger_ms=trigger_ms,
               old_expires_at=old_expires,
               new_expires_at=new_expires,
               now=now,
               sha_changed=sha_changed)
        _record_success()
        return True

    # Failure (评审二.2 + 评审二.3)
    log_fn("flow_token_refresh_failed",
           msg="expires_at not in the future or sha256 unchanged after refresh attempt; "
               "需要人工执行 hermes mcp reauth flow",
           fence_wait_ms=fence_wait_ms,
           invalidated=invalidated,
           trigger_ms=trigger_ms,
           old_expires_at=old_expires,
           new_expires_at=new_expires,
           now=now,
           sha_changed=sha_changed,
           exceptions=_unwrap_exceptions(trigger_error) if trigger_error else None)

    # 评审二.5: attempt marker restore
    _attempt_marker_restore(path, original_bytes, marker_sha, log_fn)

    # 评审二.6: consecutive failure alert
    if _record_failure_and_check_alert(log_fn):
        log_fn("flow_token_renewal_alert",
               msg="连续令牌续期失败，需要人工执行 hermes mcp reauth flow",
               consecutive_failures=_read_failure_state().get("consecutive_failures", 0))
    return False


def _attempt_marker_restore(
    path: Path,
    original_bytes: bytes,
    marker_sha: Optional[str],
    log_fn: Callable,
) -> None:
    """Protection 1 (评审二.5): restore original content on failure.

    Acquires the refresh fence before comparing sha256 and writing back,
    so the compare-and-write is atomic with respect to other processes.

    Only restore if the file's current sha256 equals marker_sha (i.e. nobody
    else has written since our pre-expire). If someone else changed it, leave
    it alone.

    Write-back uses os.open(O_EXCL, 0o600) + os.replace for atomicity and
    correct permissions.
    """
    if marker_sha is None:
        log_fn("flow_token_marker_restored",
               restored=False,
               reason="marker_sha is None (pre-expire write did not complete)")
        return

    # Acquire fence for the compare-and-write (P1 fix)
    try:
        fd = asyncio.run(_acquire_fence(path))
    except Exception as e:
        log_fn("flow_token_marker_restored",
               restored=False,
               reason=f"fence acquisition failed: {e}")
        return

    try:
        try:
            current_sha = _sha256(path)
        except OSError:
            log_fn("flow_token_marker_restored",
                   restored=False,
                   reason="cannot read file to compute current sha256")
            return

        if current_sha != marker_sha:
            log_fn("flow_token_marker_restored",
                   restored=False,
                   reason="file was modified by another process after our pre-expire write")
            return

        # File is still our marker — restore original content atomically
        # Use os.open with O_EXCL + 0o600 for correct permissions (P1 fix)
        tmp_path = path.parent / f".{path.name}.restore.{os.getpid()}.tmp"
        try:
            tmp_fd = os.open(
                str(tmp_path),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                os.write(tmp_fd, original_bytes)
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            os.replace(str(tmp_path), str(path))
            log_fn("flow_token_marker_restored",
                   restored=True,
                   reason="restored original content before pre-expire")
        except Exception as e:
            log_fn("flow_token_marker_restored",
                   restored=False,
                   reason=f"restore write failed: {e}")
            # Clean up temp file on failure
            try:
                os.unlink(str(tmp_path))
            except OSError:
                pass
    finally:
        _release_fence(fd)
