"""Tests for Flow token expiry check — three-case dispatch logic.

Three cases:
1. remaining >= task_max_runtime + 300s → dispatch (OK)
2. token expired (remaining <= 0) → try refresh via Flow client, only dispatch if expires_at changed
3. not expired but insufficient (0 < remaining < required) → don't dispatch, log token_wait, retry next tick

Also: tasks requiring platform credentials with task_max_runtime > 2700s (45min)
are rejected as declaration errors before dispatch.

NOTE: No test in this file performs a real OAuth refresh or touches the host's
flow.json. The "expired + refresh succeeds" case is tested with mocks only.
A manual check script at scripts/check_flow_refresh.py covers the real refresh
path — run it by hand when the host token is actually expired.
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
        """Case 2: token expired → refresh → expires_at changed → dispatch.

        This test uses a mock for _refresh_flow_token — no real OAuth refresh
        is performed. The real refresh path is covered by the manual check
        script at scripts/check_flow_refresh.py.
        """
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
