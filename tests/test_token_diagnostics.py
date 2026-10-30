"""Tests for Step 2: token refresh diagnostics + protections.

Covers (评审二.7):
  a. ExceptionGroup nested unwrap, identify RefreshFenceTimeout
  b. HTTP 400 + invalid_grant: only status + error code logged, no fake tokens
  c. Failure recovery: file is our marker → restore; modified by someone → don't touch
  d. 3 consecutive failures → 1 alert; success → reset; restart → count preserved
  e. Role routing: scheduler → scheduler.jsonl, executor → executor.jsonl
  f. Success event: flow_token_refreshed
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock

import pytest

TALOS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TALOS_ROOT))


# ── Test helpers ─────────────────────────────────────────────────────────

def _make_fake_token(expires_at=None, access_token="fake-access-token-xxx"):
    """Create a fake token dict."""
    if expires_at is None:
        expires_at = time.time() - 10  # already expired
    return {
        "access_token": access_token,
        "refresh_token": "fake-refresh-token-yyy",
        "expires_at": expires_at,
        "token_type": "Bearer",
    }


def _write_token(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class FakeResponse:
    """Fake httpx response for exception unwrapping tests."""
    def __init__(self, status_code, json_body=None):
        self.status_code = status_code
        self._json = json_body or {}

    def json(self):
        return self._json


# ── Tests ────────────────────────────────────────────────────────────────

# a. ExceptionGroup nested unwrap (评审二.7a)

def test_unwrap_exception_group_identifies_refresh_fence_timeout():
    """ExceptionGroup with nested RefreshFenceTimeout must be unwrapped."""
    from talos.flow.token import _unwrap_exceptions

    # Simulate RefreshFenceTimeout (we can't import the real one easily)
    class FakeRefreshFenceTimeout(Exception):
        pass

    inner = FakeRefreshFenceTimeout("fence timeout after 60s")
    group = ExceptionGroup("refresh failed", [inner])

    results = _unwrap_exceptions(group)
    assert len(results) >= 1
    types = [r["type"] for r in results]
    assert any("RefreshFenceTimeout" in t for t in types), \
        f"Expected RefreshFenceTimeout in {types}"


def test_unwrap_chained_exceptions():
    """__cause__ chain must be unwrapped to the root."""
    from talos.flow.token import _unwrap_exceptions

    root = ValueError("root cause")
    mid = RuntimeError("middle")
    mid.__cause__ = root
    top = Exception("top")
    top.__cause__ = mid

    results = _unwrap_exceptions(top)
    types = [r["type"] for r in results]
    assert any("ValueError" in t for t in types), \
        f"Expected ValueError in root chain: {types}"


# b. HTTP 400 + invalid_grant (评审二.7b)

def test_unwrap_http_error_extracts_status_and_error_code():
    """HTTP 400 with invalid_grant must extract status + error code only."""
    from talos.flow.token import _unwrap_exceptions

    resp = FakeResponse(400, {"error": "invalid_grant", "error_description": "too much info"})
    # Simulate httpx.HTTPStatusError
    class FakeHTTPError(Exception):
        pass

    err = FakeHTTPError("400 Bad Request")
    err.response = resp

    results = _unwrap_exceptions(err)
    assert len(results) == 1
    entry = results[0]
    assert entry["http_status"] == 400
    assert entry["error_code"] == "invalid_grant"
    # Must NOT contain error_description
    assert "error_description" not in entry


def test_unwrap_redacts_tokens_in_messages():
    """Exception messages must be redacted — no fake token strings."""
    from talos.flow.token import _unwrap_exceptions

    fake_token = "A" * 40  # 40-char token-like string
    err = ValueError(f"Authorization failed with token={fake_token}")

    results = _unwrap_exceptions(err)
    assert len(results) == 1
    msg = results[0]["message"]
    assert fake_token not in msg, f"Token leaked in message: {msg}"


# c. Failure recovery (评审二.7c)

def test_marker_restore_when_file_unchanged(tmp_path):
    """If file sha == marker_sha, restore original content."""
    from talos.flow.token import _attempt_marker_restore

    path = tmp_path / "flow.json"
    original = {"access_token": "orig", "expires_at": 9999999999}
    _write_token(path, original)
    original_bytes = path.read_bytes()

    # Simulate pre-expire write
    pre_expired = dict(original)
    pre_expired["expires_at"] = time.time() - 1
    _write_token(path, pre_expired)
    marker_sha = _sha256_for_test(path)

    logs = []
    _attempt_marker_restore(path, original_bytes, marker_sha, lambda kind, **kw: logs.append((kind, kw)))

    # File should be restored to original
    restored = json.loads(path.read_text())
    assert restored["expires_at"] == 9999999999, "Original content should be restored"
    assert any(k == "flow_token_marker_restored" and kw.get("restored") for k, kw in logs), \
        f"Expected restored=True log, got {logs}"


def test_marker_no_restore_when_file_modified(tmp_path):
    """If file sha != marker_sha (someone else changed it), don't touch."""
    from talos.flow.token import _attempt_marker_restore

    path = tmp_path / "flow.json"
    original = {"access_token": "orig", "expires_at": 9999999999}
    _write_token(path, original)
    original_bytes = path.read_bytes()

    # Simulate pre-expire
    pre_expired = dict(original)
    pre_expired["expires_at"] = time.time() - 1
    _write_token(path, pre_expired)
    marker_sha = _sha256_for_test(path)

    # Another process writes a new token
    new_token = {"access_token": "new", "expires_at": time.time() + 3600}
    _write_token(path, new_token)

    logs = []
    _attempt_marker_restore(path, original_bytes, marker_sha, lambda kind, **kw: logs.append((kind, kw)))

    # File should NOT be restored — still has the new token
    current = json.loads(path.read_text())
    assert current["access_token"] == "new", "File should not be touched"
    assert any(k == "flow_token_marker_restored" and not kw.get("restored") for k, kw in logs), \
        f"Expected restored=False log, got {logs}"


def _sha256_for_test(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


# d. Consecutive failures (评审二.7d)

def test_consecutive_failures_alert_once(tmp_path, monkeypatch):
    """3 consecutive failures → 1 alert; success resets; then 1 more alert."""
    from talos.flow import token as token_mod

    # Point state file to tmp_path
    monkeypatch.setattr(token_mod, "_state_file_path", lambda: tmp_path / "state.json")

    alerts = []
    log_fn = lambda kind, **kw: alerts.append((kind, kw))

    # 3 failures
    for i in range(3):
        should_alert = token_mod._record_failure_and_check_alert(log_fn)
        if should_alert:
            log_fn("flow_token_renewal_alert", msg="alert", consecutive_failures=i + 1)

    alert_count = sum(1 for k, _ in alerts if k == "flow_token_renewal_alert")
    assert alert_count == 1, f"Expected 1 alert after 3 failures, got {alert_count}"

    # Success resets
    token_mod._record_success()

    # Another failure → new alert
    should_alert = token_mod._record_failure_and_check_alert(log_fn)
    assert should_alert, "Should alert after success + new failure"
    if should_alert:
        log_fn("flow_token_renewal_alert", msg="alert", consecutive_failures=1)
    alert_count = sum(1 for k, _ in alerts if k == "flow_token_renewal_alert")
    assert alert_count == 2, f"Expected 2 alerts total, got {alert_count}"


def test_failure_count_survives_restart(tmp_path, monkeypatch):
    """Consecutive failure count must survive process restart (stored in file)."""
    from talos.flow import token as token_mod

    state_path = tmp_path / "state.json"
    monkeypatch.setattr(token_mod, "_state_file_path", lambda: state_path)

    log_fn = lambda kind, **kw: None

    # Simulate 2 failures in "process 1"
    token_mod._record_failure_and_check_alert(log_fn)
    token_mod._record_failure_and_check_alert(log_fn)

    # "Restart" — read state from file
    state = token_mod._read_failure_state()
    assert state["consecutive_failures"] == 2, \
        f"Expected 2 failures after restart, got {state['consecutive_failures']}"


# e. Role routing (评审二.7e)

def test_role_routing_scheduler_writes_scheduler_log(tmp_path, monkeypatch):
    """scheduler role must write to scheduler.jsonl, not executor.jsonl."""
    from talos.flow.token import _make_log_fn

    # Point TALOS_HOME to tmp_path
    import talos.scheduler.constants as sched_const
    import talos.executor.constants as exec_const
    monkeypatch.setattr(sched_const, "SCHEDULER_LOG", tmp_path / "scheduler.jsonl")
    monkeypatch.setattr(exec_const, "EXECUTOR_LOG", tmp_path / "executor.jsonl")
    monkeypatch.setattr(sched_const, "TALOS_HOME", tmp_path)

    log_fn = _make_log_fn("scheduler")
    log_fn("test_event", msg="hello")

    sched_log = tmp_path / "scheduler.jsonl"
    exec_log = tmp_path / "executor.jsonl"
    assert sched_log.exists(), "scheduler.jsonl should exist"
    assert not exec_log.exists(), "executor.jsonl should NOT exist"

    entry = json.loads(sched_log.read_text().strip())
    assert entry["kind"] == "test_event"
    assert entry["role"] == "scheduler"
    assert "pid" in entry


def test_role_routing_executor_writes_executor_log(tmp_path, monkeypatch):
    """executor role must write to executor.jsonl, not scheduler.jsonl."""
    from talos.flow.token import _make_log_fn

    import talos.scheduler.constants as sched_const
    import talos.executor.constants as exec_const
    monkeypatch.setattr(sched_const, "SCHEDULER_LOG", tmp_path / "scheduler.jsonl")
    monkeypatch.setattr(exec_const, "EXECUTOR_LOG", tmp_path / "executor.jsonl")
    monkeypatch.setattr(exec_const, "TALOS_HOME", tmp_path)

    log_fn = _make_log_fn("executor")
    log_fn("test_event", msg="hello")

    sched_log = tmp_path / "scheduler.jsonl"
    exec_log = tmp_path / "executor.jsonl"
    assert exec_log.exists(), "executor.jsonl should exist"
    assert not sched_log.exists(), "scheduler.jsonl should NOT exist"

    entry = json.loads(exec_log.read_text().strip())
    assert entry["kind"] == "test_event"
    assert entry["role"] == "executor"


# f. Success event (评审二.7f)

def test_success_event_logged(tmp_path, monkeypatch):
    """Successful refresh must log flow_token_refreshed."""
    from talos.flow import token as token_mod

    # Set up fake token that needs refresh
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    expired_token = _make_fake_token(expires_at=time.time() - 10)
    _write_token(token_path, expired_token)

    # Mock all hermes internals
    monkeypatch.setattr(token_mod, "_token_path", lambda: token_path)

    # Mock _acquire_fence to succeed
    async def fake_acquire(path, **kw):
        return 999
    monkeypatch.setattr(token_mod, "_acquire_fence", fake_acquire)
    monkeypatch.setattr(token_mod, "_release_fence", lambda fd: None)

    # Mock _invalidate_cache
    async def fake_invalidate(server_name="flow"):
        return True
    monkeypatch.setattr(token_mod, "_invalidate_cache", fake_invalidate)

    # Mock _trigger_flow_request — SDK "refreshes" the token
    refreshed_token = _make_fake_token(expires_at=time.time() + 3600, access_token="new-token-xxx")
    async def fake_trigger():
        _write_token(token_path, refreshed_token)
    monkeypatch.setattr(token_mod, "_trigger_flow_request", fake_trigger)

    # Mock state file
    monkeypatch.setattr(token_mod, "_state_file_path", lambda: tmp_path / "state.json")

    # Collect logs
    logs = []
    log_fn = lambda kind, **kw: logs.append((kind, kw))

    result = token_mod.ensure_flow_token_fresh(600, role="executor", log_fn=log_fn)

    assert result is True, "Refresh should succeed"
    # Must have a flow_token_refreshed event
    refreshed_logs = [kw for k, kw in logs if k == "flow_token_refreshed"]
    assert len(refreshed_logs) == 1, f"Expected 1 flow_token_refreshed event, got {len(refreshed_logs)}"
    entry = refreshed_logs[0]
    # Must have diagnostic fields
    assert "fence_wait_ms" in entry
    assert "invalidated" in entry
    assert "trigger_ms" in entry
    assert "old_expires_at" in entry
    assert "new_expires_at" in entry
    assert "now" in entry
    assert "sha_changed" in entry
    assert entry["sha_changed"] is True


def test_sufficient_remaining_no_log(tmp_path, monkeypatch):
    """When token has enough remaining, no log should be written."""
    from talos.flow import token as token_mod

    token_path = tmp_path / "mcp-tokens" / "flow.json"
    fresh_token = _make_fake_token(expires_at=time.time() + 7200)
    _write_token(token_path, fresh_token)

    monkeypatch.setattr(token_mod, "_token_path", lambda: token_path)

    logs = []
    log_fn = lambda kind, **kw: logs.append((kind, kw))

    result = token_mod.ensure_flow_token_fresh(600, role="executor", log_fn=log_fn)

    assert result is True
    assert len(logs) == 0, f"Expected no logs, got {logs}"


# ── P1/P2 fix tests (评审第二步修复) ─────────────────────────────────────

# P1.6a: fence acquisition failure → no write-back, restored=false

def test_p1_fence_failure_no_restore(tmp_path, monkeypatch):
    """If _acquire_fence fails during restore, no write-back, restored=false."""
    from talos.flow import token as token_mod
    import hashlib

    path = tmp_path / "flow.json"
    original = {"access_token": "orig", "expires_at": 9999999999}
    _write_token(path, original)
    original_bytes = path.read_bytes()

    pre = dict(original)
    pre["expires_at"] = time.time() - 1
    _write_token(path, pre)
    marker_sha = hashlib.sha256(path.read_bytes()).hexdigest()

    # Mock _acquire_fence to raise
    async def fake_fail_fence(path, **kw):
        raise RuntimeError("fence busy")
    monkeypatch.setattr(token_mod, "_acquire_fence", fake_fail_fence)

    logs = []
    token_mod._attempt_marker_restore(path, original_bytes, marker_sha,
                                      lambda k, **kw: logs.append((k, kw)))

    # File should NOT be restored — still has pre-expired content
    current = json.loads(path.read_text())
    assert current["expires_at"] < time.time(), "File should not be restored"

    restore_logs = [(k, kw) for k, kw in logs if k == "flow_token_marker_restored"]
    assert len(restore_logs) == 1
    assert restore_logs[0][1]["restored"] is False
    assert "fence acquisition failed" in restore_logs[0][1]["reason"]


# P1.6b: restored file permissions are 0600

def test_p1_restored_file_permissions_0600(tmp_path, monkeypatch):
    """Restored file must have 0600 permissions."""
    from talos.flow import token as token_mod
    import hashlib

    path = tmp_path / "flow.json"
    original = {"access_token": "orig", "expires_at": 9999999999}
    _write_token(path, original)
    original_bytes = path.read_bytes()

    pre = dict(original)
    pre["expires_at"] = time.time() - 1
    _write_token(path, pre)
    marker_sha = hashlib.sha256(path.read_bytes()).hexdigest()

    # Mock _acquire_fence to succeed
    async def fake_acq(p, **kw):
        return 999
    monkeypatch.setattr(token_mod, "_acquire_fence", fake_acq)
    monkeypatch.setattr(token_mod, "_release_fence", lambda fd: None)

    logs = []
    token_mod._attempt_marker_restore(path, original_bytes, marker_sha,
                                      lambda k, **kw: logs.append((k, kw)))

    mode = os.stat(path).st_mode & 0o777
    assert mode == 0o600, f"Expected 0600, got {oct(mode)}"


# P2.6c: not passing role → TypeError

def test_p2_role_required():
    """ensure_flow_token_fresh must require role as a mandatory keyword arg."""
    from talos.flow.token import ensure_flow_token_fresh

    with pytest.raises(TypeError, match="role"):
        ensure_flow_token_fresh(600)


# P2.6d: BaseExceptionGroup can be unwrapped

def test_p2_baseexceptiongroup_unwrap():
    """BaseExceptionGroup (not just ExceptionGroup) must be unwrapped."""
    from talos.flow.token import _unwrap_exceptions

    class FakeError(BaseException):
        pass

    inner = FakeError("base exception in group")
    group = BaseExceptionGroup("refresh failed", [inner])

    results = _unwrap_exceptions(group)
    types = [r["type"] for r in results]
    assert any("FakeError" in t for t in types), \
        f"Expected FakeError in {types}"
