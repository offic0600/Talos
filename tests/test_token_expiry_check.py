"""Tests for Flow token expiry check before dispatching platform-credential tasks.

Before dispatching a task that declares credentials: platform, the executor
checks the host Flow token's remaining validity:
  - If remaining > task_max_runtime + 300s → proceed (OK)
  - If remaining <= task_max_runtime + 300s → try to refresh
  - If refresh fails → don't dispatch, log error, retry next tick

Design ref: E5 §3 — token refresh before dispatch.

_refresh_flow_token was originally implemented (commit 63f3d77) as a subprocess
calling `hermes mcp refresh flow`. That command does not exist (hermes mcp has
`reauth`, not `refresh`). The implementation now uses the Flow MCP client to
send a read-only request (get_workspace) which triggers the hermes OAuth client's
automatic token refresh internally.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from talos.executor.credentials import TokenExpiryError
from talos.executor.spawn import check_flow_token_expiry


class TestCheckFlowTokenExpiry:
    """Token expiry check scenarios."""

    def _make_decl(self, verification_timeout_s=900):
        """Create a mock declaration with platform credentials."""
        decl = MagicMock()
        decl.credentials = [{"kind": "platform"}]
        decl.verification = MagicMock()
        decl.verification.required = True
        decl.verification.timeout_s = verification_timeout_s
        return decl

    def test_sufficient_validity_no_refresh_needed(self):
        """Token expires far in the future → no refresh needed, returns OK."""
        # task_max_runtime = 60 + 900 + 60 = 1020s
        # need > 1020 + 300 = 1320s remaining
        # Set expiry to now + 3600s (1 hour, well above 1320s)
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 3600,
        }
        decl = self._make_decl(verification_timeout_s=900)

        # Should not raise, should not try to refresh
        check_flow_token_expiry(decl, token_data)  # no exception = pass

    def test_needs_refresh_and_succeeds(self):
        """Token about to expire → refresh via Flow client → returns new token.

        Verifies that _refresh_flow_token is called, and when it returns a
        valid token (with new expires_at), check_flow_token_expiry returns it.
        """
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 100,
        }
        decl = self._make_decl(verification_timeout_s=900)

        refreshed_data = {
            "access_token": "flow_oauth_refreshed_token_67890",
            "expires_at": now + 3600,
        }

        with patch("talos.executor.spawn._refresh_flow_token", return_value=refreshed_data) as mock_refresh:
            result = check_flow_token_expiry(decl, token_data)
            mock_refresh.assert_called_once()
            assert result["access_token"] == "flow_oauth_refreshed_token_67890"
            assert result["expires_at"] == now + 3600

    def test_refresh_fails_raises_error(self):
        """Token about to expire → refresh returns None → raises TokenExpiryError.

        _refresh_flow_token returns None when the Flow client request fails
        or when expires_at hasn't changed after the request.
        """
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 100,
        }
        decl = self._make_decl(verification_timeout_s=900)

        with patch("talos.executor.spawn._refresh_flow_token", return_value=None):
            with pytest.raises(TokenExpiryError) as exc_info:
                check_flow_token_expiry(decl, token_data)
            assert "refresh" in str(exc_info.value).lower() or "令牌" in str(exc_info.value)

    def test_no_platform_credentials_skips_check(self):
        """Task without platform credentials → no check needed."""
        decl = MagicMock()
        decl.credentials = [{"kind": "git"}]  # no platform
        token_data = {"access_token": "x", "expires_at": time.time() + 10}

        # Should be a no-op
        check_flow_token_expiry(decl, token_data)  # no exception

    def test_verification_not_required_uses_default_timeout(self):
        """When verification is not required, task_max_runtime uses 0 timeout."""
        now = time.time()
        # task_max_runtime = 60 + 0 + 60 = 120s, need > 420s
        # Token has 500s left → sufficient
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 500,
        }
        decl = MagicMock()
        decl.credentials = [{"kind": "platform"}]
        decl.verification = MagicMock()
        decl.verification.required = False
        decl.verification.timeout_s = 0

        check_flow_token_expiry(decl, token_data)  # no exception


class TestRefreshFlowTokenRealCall:
    """Real call test: uses the host's actual Flow token cache.

    This test triggers a real Flow MCP request (get_workspace) to force the
    hermes OAuth client to refresh the token. It requires:
    - ~/.hermes/mcp-tokens/flow.json to exist with a refresh_token
    - Network access to the Flow MCP server
    - hermes venv python (for httpx2)

    The test runs _refresh_flow_token via the hermes venv python in a
    subprocess, because pytest runs under system python which lacks httpx2.
    In production, the executor already runs under hermes venv python.
    """

    def test_real_refresh_returns_valid_token(self):
        """_refresh_flow_token sends a Flow MCP request that triggers OAuth
        auto-refresh, and returns a dict with access_token."""
        import subprocess
        import tempfile
        import os

        token_path = Path.home() / ".hermes" / "mcp-tokens" / "flow.json"
        if not token_path.exists():
            pytest.skip("No flow.json token cache — run 'hermes mcp login flow' first")

        original_data = json.loads(token_path.read_text())
        if "refresh_token" not in original_data:
            pytest.skip("No refresh_token in flow.json — cannot auto-refresh")

        original_expires = original_data.get("expires_at", 0)

        # Use hermes venv python because it has httpx2 + mcp installed.
        # pytest runs under system python (3.12) which lacks these deps.
        # In production, the executor already runs under hermes venv python.
        hermes_python = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python"
        if not hermes_python.exists():
            pytest.skip("hermes venv python not found")

        # Write a temp script to avoid -c quoting issues with multi-line code
        repo_path = "/Users/zhaoc/Documents/Projects/AI-Native-Delivery/Talos"
        script = f"""
import sys
sys.path.insert(0, '{repo_path}')
import os
os.environ.setdefault('HERMES_KANBAN_DB', '/Users/zhaoc/.hermes/kanban/kanban.db')
import json
from talos.executor.spawn import _refresh_flow_token
result = _refresh_flow_token()
print(json.dumps({{
    'ok': result is not None,
    'has_token': bool(result and result.get('access_token')),
    'expires_at': result.get('expires_at', 0) if result else 0
}}))
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(script)
            script_path = f.name

        try:
            # Clean environment — pytest's conftest may redirect HERMES_HOME
            # to a tmp dir and PYTHONPATH to a Python 3.14 venv.
            # Both break the hermes venv python subprocess.
            clean_env = dict(os.environ)
            clean_env.pop("PYTHONPATH", None)
            # Restore real HERMES_HOME so OAuth client finds ~/.hermes/mcp-tokens/
            clean_env["HERMES_HOME"] = str(Path.home() / ".hermes")
            result = subprocess.run(
                [str(hermes_python), script_path],
                capture_output=True, text=True, timeout=30,
                env=clean_env,
            )
        finally:
            os.unlink(script_path)

        if result.returncode != 0:
            if "WouldBlock" in result.stderr or "Connection failed" in result.stderr:
                pytest.fail(f"Flow MCP connection failed (token may be expired): {result.stderr[-300:]}")
            pytest.fail(f"hermes venv python failed: {result.stderr[-300:]}")

        data = json.loads(result.stdout.strip().split("\n")[-1])
        assert data["ok"], "_refresh_flow_token returned None — refresh failed"
        assert data["has_token"], "result missing access_token"

        # If token was near expiry, expires_at should have changed
        if data["expires_at"] != original_expires:
            assert data["expires_at"] > original_expires, (
                f"expires_at should increase after refresh: "
                f"old={original_expires} new={data['expires_at']}"
            )
