"""Tests for ensure_flow_token_fresh — proactive token refresh.

The Flow refresh token only works BEFORE the access token expires on the
server side. The MCP SDK only refreshes AFTER expiry. So we must
proactively pre-expire the local cache to trigger refresh while the
real token is still server-valid.

All tests use mocks — no real credentials are touched.
"""
import json
import time
import hashlib
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock

import pytest


def _write_token(path: Path, expires_at: float, extra: dict | None = None):
    """Write a fake flow.json token file."""
    data = {
        "access_token": "fake_access_token_value",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": "read",
        "refresh_token": "fake_refresh_token_value",
        "expires_at": expires_at,
        "hermes_issuer": "https://fake.issuer.example",
    }
    if extra:
        data.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_sufficient_remaining(tmp_path, monkeypatch):
    """Token has enough remaining time → return True, no refresh attempted."""
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    _write_token(token_path, time.time() + 7200)  # 2 hours remaining
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from talos.flow.token import ensure_flow_token_fresh
    assert ensure_flow_token_fresh(600) is True


def test_refresh_succeeds(tmp_path, monkeypatch):
    """Token needs refresh, refresh succeeds → return True, sha256 changed."""
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    old_expires = time.time() + 300  # 5 min, need 600
    _write_token(token_path, old_expires)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    old_sha = _sha256(token_path)

    # Mock fence
    monkeypatch.setattr("talos.flow.token._acquire_fence", AsyncMock(return_value=42))
    monkeypatch.setattr("talos.flow.token._release_fence", MagicMock())

    # Mock invalidate
    monkeypatch.setattr("talos.flow.token._invalidate_cache", AsyncMock(return_value=True))

    # Mock Flow client — simulates SDK writing a refreshed token
    async def mock_trigger():
        new_data = json.loads(token_path.read_text())
        new_data["expires_at"] = time.time() + 3600
        new_data["access_token"] = "new_fake_access_token"
        token_path.write_text(json.dumps(new_data))

    monkeypatch.setattr("talos.flow.token._trigger_flow_request", mock_trigger)

    from talos.flow.token import ensure_flow_token_fresh
    result = ensure_flow_token_fresh(600)

    assert result is True
    assert _sha256(token_path) != old_sha
    new_data = json.loads(token_path.read_text())
    assert new_data["expires_at"] > old_expires


def test_other_process_refreshed_after_fence(tmp_path, monkeypatch):
    """After acquiring fence, another process already refreshed → return True."""
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    _write_token(token_path, time.time() + 300)  # 5 min, need 600
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def mock_acquire(path, **kw):
        # Simulate another process refreshing while we waited for fence
        new_data = json.loads(token_path.read_text())
        new_data["expires_at"] = time.time() + 7200
        token_path.write_text(json.dumps(new_data))
        return 42

    monkeypatch.setattr("talos.flow.token._acquire_fence", mock_acquire)
    monkeypatch.setattr("talos.flow.token._release_fence", MagicMock())

    from talos.flow.token import ensure_flow_token_fresh
    assert ensure_flow_token_fresh(600) is True


def test_refresh_fails(tmp_path, monkeypatch):
    """Token needs refresh, refresh fails → return False, log error event."""
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    _write_token(token_path, time.time() + 300)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    monkeypatch.setattr("talos.flow.token._acquire_fence", AsyncMock(return_value=42))
    monkeypatch.setattr("talos.flow.token._release_fence", MagicMock())
    monkeypatch.setattr("talos.flow.token._invalidate_cache", AsyncMock(return_value=True))

    async def mock_trigger():
        raise RuntimeError("refresh failed: 400")

    monkeypatch.setattr("talos.flow.token._trigger_flow_request", mock_trigger)

    logged = []
    def mock_log_fn(kind, **kw):
        logged.append((kind, kw))

    from talos.flow.token import ensure_flow_token_fresh
    result = ensure_flow_token_fresh(600, log_fn=mock_log_fn)

    assert result is False
    assert any(e[0] == "flow_token_refresh_failed" for e in logged)


def test_preserves_other_fields(tmp_path, monkeypatch):
    """When pre-expiring the token, all other fields are preserved."""
    token_path = tmp_path / "mcp-tokens" / "flow.json"
    old_expires = time.time() + 300
    _write_token(token_path, old_expires, extra={"custom_field": "keep_me"})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    original_data = json.loads(token_path.read_text())

    # Capture what _atomic_write_json writes
    written = {}
    def mock_atomic_write(path, data, **kw):
        written.update(data)
        Path(path).write_text(json.dumps(data))

    monkeypatch.setattr("talos.flow.token._acquire_fence", AsyncMock(return_value=42))
    monkeypatch.setattr("talos.flow.token._release_fence", MagicMock())
    monkeypatch.setattr("talos.flow.token._atomic_write_json", mock_atomic_write)
    monkeypatch.setattr("talos.flow.token._invalidate_cache", AsyncMock(return_value=True))

    async def mock_trigger():
        new_data = json.loads(token_path.read_text())
        new_data["expires_at"] = time.time() + 3600
        token_path.write_text(json.dumps(new_data))

    monkeypatch.setattr("talos.flow.token._trigger_flow_request", mock_trigger)

    from talos.flow.token import ensure_flow_token_fresh
    assert ensure_flow_token_fresh(600) is True

    # The intermediate write (pre-expire) preserved all original fields
    for key in original_data:
        assert key in written, f"Field '{key}' was lost during pre-expire write"
        if key != "expires_at":
            assert written[key] == original_data[key], f"Field '{key}' was changed"
    assert written["expires_at"] <= time.time()  # was pre-expired
    assert written.get("custom_field") == "keep_me"
