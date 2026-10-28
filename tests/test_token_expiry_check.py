"""Tests for Flow token expiry check — three-case dispatch logic.

Three cases:
1. remaining >= task_max_runtime + 300s → dispatch (OK)
2. token expired (remaining <= 0) → try refresh via Flow client, only dispatch if expires_at changed
3. not expired but insufficient (0 < remaining < required) → don't dispatch, log token_wait, retry next tick

Also: tasks requiring platform credentials with task_max_runtime > 2700s (45min)
are rejected as declaration errors before dispatch.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from talos.executor.credentials import TokenExpiryError
from talos.executor.spawn import check_flow_token_expiry, TOKEN_MAX_RUNTIME_LIMIT


class TestCheckFlowTokenExpiry:
    """Three-case token expiry check."""

    def _make_decl(self, verification_timeout_s=900, credentials=None):
        """Create a mock declaration with platform credentials."""
        decl = MagicMock()
        decl.credentials = credentials or [{"kind": "platform"}]
        decl.verification = MagicMock()
        decl.verification.required = True
        decl.verification.timeout_s = verification_timeout_s
        return decl

    def test_case1_sufficient_remaining_dispatch(self):
        """Case 1: remaining >= task_max_runtime + 300s → dispatch."""
        # task_max_runtime = 60 + 900 + 60 = 1020s, need > 1320s
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 3600,
        }
        decl = self._make_decl(verification_timeout_s=900)
        check_flow_token_expiry(decl, token_data)  # no exception = OK

    def test_case3_not_expired_but_insufficient_token_wait(self):
        """Case 3: 0 < remaining < required → don't dispatch, log token_wait."""
        now = time.time()
        # remaining = 200s, required = 1320s
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 200,
        }
        decl = self._make_decl(verification_timeout_s=900)

        with patch("talos.executor.spawn.log_event") as mock_log:
            with pytest.raises(TokenExpiryError) as exc_info:
                check_flow_token_expiry(decl, token_data)

            # Should have logged a token_wait event
            log_calls = mock_log.call_args_list
            event_names = [c[0][0] if c[0] else c[1].get("event", "") for c in log_calls]
            assert any("token_wait" in str(name) for name in event_names), \
                f"Expected token_wait event, got: {event_names}"

    def test_case2_expired_refresh_succeeds(self):
        """Case 2: token expired → refresh → expires_at changed → dispatch."""
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now - 100,  # expired 100s ago
        }
        decl = self._make_decl(verification_timeout_s=900)

        refreshed_data = {
            "access_token": "flow_oauth_new_token",
            "expires_at": now + 3600,  # new expiry
        }

        with patch("talos.executor.spawn._refresh_flow_token", return_value=refreshed_data) as mock_refresh:
            result = check_flow_token_expiry(decl, token_data)
            mock_refresh.assert_called_once()
            assert result["expires_at"] == now + 3600

    def test_case2_expired_refresh_fails(self):
        """Case 2: token expired → refresh returns None → TokenExpiryError."""
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now - 100,  # expired
        }
        decl = self._make_decl(verification_timeout_s=900)

        with patch("talos.executor.spawn._refresh_flow_token", return_value=None):
            with pytest.raises(TokenExpiryError) as exc_info:
                check_flow_token_expiry(decl, token_data)
            assert "刷新失败" in str(exc_info.value) or "refresh" in str(exc_info.value).lower()

    def test_case2_expired_refresh_no_change(self):
        """Case 2: token expired → refresh called but expires_at didn't change → fail."""
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now - 100,  # expired
        }
        decl = self._make_decl(verification_timeout_s=900)

        # _refresh_flow_token returns data with same expires_at (didn't actually refresh)
        stale_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now - 100,  # same as before
        }

        with patch("talos.executor.spawn._refresh_flow_token", return_value=stale_data):
            with pytest.raises(TokenExpiryError):
                check_flow_token_expiry(decl, token_data)

    def test_no_platform_credentials_skips_check(self):
        """Task without platform credentials → no check needed."""
        decl = MagicMock()
        decl.credentials = [{"kind": "git"}]
        decl.verification = MagicMock()
        decl.verification.required = True
        decl.verification.timeout_s = 900
        token_data = {"access_token": "x", "expires_at": time.time() + 10}
        check_flow_token_expiry(decl, token_data)  # no exception

    def test_max_runtime_exceeds_limit_rejected(self):
        """Task with task_max_runtime > 2700s (45min) → declaration error."""
        # verification_timeout_s = 2700 → task_max_runtime = 60 + 2700 + 60 = 2820s > 2700s
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 7200,
        }
        decl = self._make_decl(verification_timeout_s=2700)

        with pytest.raises(TokenExpiryError) as exc_info:
            check_flow_token_expiry(decl, token_data)
        assert "2700" in str(exc_info.value) or "45" in str(exc_info.value)


class TestRefreshFlowTokenRealCall:
    """Real call test: uses a temporary copy of the host's Flow token cache
    with expires_at set to the past to simulate expiry.

    This forces the MCP OAuth client to actually refresh the token.
    """

    def test_real_refresh_on_expired_token(self):
        """When token is expired, _refresh_flow_token triggers a real OAuth
        refresh and expires_at changes to a newer value."""
        import subprocess
        import tempfile

        real_token_path = Path.home() / ".hermes" / "mcp-tokens" / "flow.json"
        if not real_token_path.exists():
            pytest.skip("No flow.json token cache — run 'hermes mcp login flow' first")

        real_data = json.loads(real_token_path.read_text())
        if "refresh_token" not in real_data:
            pytest.skip("No refresh_token in flow.json — cannot auto-refresh")

        hermes_python = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python"
        if not hermes_python.exists():
            pytest.skip("hermes venv python not found")

        repo_path = str(Path(__file__).resolve().parents[1])

        # The script creates a temp HERMES_HOME, copies flow.json there with
        # expired expires_at, then calls _refresh_flow_token
        script = f"""
import sys, os, json, shutil, tempfile, time
sys.path.insert(0, '{repo_path}')

# Create temp HERMES_HOME — must set AFTER sys.path is configured
tmp_home = tempfile.mkdtemp(prefix="talos-token-test-")
os.environ['HERMES_HOME'] = tmp_home
os.environ['HERMES_KANBAN_DB'] = '/Users/zhaoc/.hermes/kanban/kanban.db'

# Copy real token to temp location with expired expires_at
real_token = json.loads(open(os.path.expanduser('~/.hermes/mcp-tokens/flow.json')).read())
# Set expires_at to 10 minutes ago to force refresh
real_token['expires_at'] = time.time() - 600

token_dir = os.path.join(tmp_home, 'mcp-tokens')
os.makedirs(token_dir, exist_ok=True)
token_path = os.path.join(token_dir, 'flow.json')
with open(token_path, 'w') as f:
    json.dump(real_token, f)

# Also copy client.json and meta.json (needed for OAuth)
for fname in ['flow.client.json', 'flow.meta.json']:
    src = os.path.expanduser(f'~/.hermes/mcp-tokens/{{fname}}')
    if os.path.exists(src):
        shutil.copy2(src, os.path.join(token_dir, fname))

old_expires = real_token['expires_at']
print(f'old_expires: {{old_expires}}', flush=True)

from talos.executor.spawn import _refresh_flow_token
result = _refresh_flow_token()

if result is None:
    print(json.dumps({{'ok': False, 'error': 'returned None'}}))
else:
    new_expires = result.get('expires_at', 0)
    print(f'new_expires: {{new_expires}}', flush=True)
    print(json.dumps({{
        'ok': new_expires > old_expires,
        'has_token': bool(result.get('access_token')),
        'old_expires': old_expires,
        'new_expires': new_expires,
    }}))

# Cleanup
shutil.rmtree(tmp_home, ignore_errors=True)
"""

        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(script)
            script_path = f.name

        try:
            clean_env = dict(os.environ)
            clean_env.pop("PYTHONPATH", None)
            clean_env["HERMES_HOME"] = str(Path.home() / ".hermes")
            result = subprocess.run(
                [str(hermes_python), script_path],
                capture_output=True, text=True, timeout=30,
                env=clean_env,
            )
        finally:
            os.unlink(script_path)

        if result.returncode != 0:
            if "WouldBlock" in result.stderr:
                pytest.fail(f"Flow MCP WouldBlock (token may need re-auth): {result.stderr[-300:]}")
            pytest.fail(f"hermes venv python failed: {result.stderr[-300:]}")

        # Parse the last JSON line from stdout
        lines = result.stdout.strip().split("\n")
        json_line = None
        for line in reversed(lines):
            line = line.strip()
            if line.startswith("{"):
                json_line = line
                break

        if json_line is None:
            pytest.fail(f"No JSON in stdout: {result.stdout[-300:]}")

        data = json.loads(json_line)
        assert data["ok"], \
            f"Refresh did not change expires_at (old={data.get('old_expires')} new={data.get('new_expires')})"
        assert data["has_token"], "Result missing access_token"
