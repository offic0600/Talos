"""Tests for Flow token expiry check — proactive refresh via ensure_flow_token_fresh.

Three cases:
1. remaining >= task_max_runtime + 300s → dispatch (OK)
2. remaining < required → proactive refresh via ensure_flow_token_fresh;
   if succeeds, re-check and dispatch; if fails, TokenExpiryError
3. task_max_runtime > 2700s (45min) → declaration error, reject

NOTE: No test in this file performs a real OAuth refresh or touches the host's
flow.json. The "refresh succeeds" case is tested with mocks only.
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
    """Token expiry check with proactive refresh."""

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

    def test_case2_insufficient_refresh_succeeds(self):
        """Case 2: remaining < required → refresh succeeds → dispatch."""
        now = time.time()
        # remaining = 200s, required = 1320s
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now + 200,
        }
        decl = self._make_decl(verification_timeout_s=900)

        # Mock ensure_flow_token_fresh to succeed
        # Also need to mock the re-read of the token file
        refreshed_data = {
            "access_token": "flow_oauth_new_token",
            "expires_at": now + 3600,
        }

        def mock_ensure(min_remaining, **kw):
            return True

        mock_open = MagicMock()
        mock_open.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_open.return_value.__exit__ = MagicMock(return_value=False)
        mock_open.return_value.__enter__.return_value.read.return_value = json.dumps(refreshed_data)

        with patch("talos.flow.token.ensure_flow_token_fresh", side_effect=mock_ensure):
            with patch("builtins.open", mock_open):
                result = check_flow_token_expiry(decl, token_data)
                assert result["expires_at"] == now + 3600

    def test_case2_insufficient_refresh_fails(self):
        """Case 2: remaining < required → refresh fails → TokenExpiryError."""
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now + 200,
        }
        decl = self._make_decl(verification_timeout_s=900)

        with patch("talos.flow.token.ensure_flow_token_fresh", return_value=False):
            with pytest.raises(TokenExpiryError) as exc_info:
                check_flow_token_expiry(decl, token_data)
            assert "续期失败" in str(exc_info.value) or "refresh" in str(exc_info.value).lower()

    def test_case2_refresh_succeeds_but_still_insufficient(self):
        """Case 2: refresh succeeds but new token still doesn't have enough time."""
        now = time.time()
        token_data = {
            "access_token": "flow_oauth_old_token",
            "expires_at": now + 200,
        }
        decl = self._make_decl(verification_timeout_s=900)
        # required = 1320s; refreshed has only 500s
        refreshed_data = {
            "access_token": "flow_oauth_new_token",
            "expires_at": now + 500,
        }

        mock_open = MagicMock()
        mock_open.return_value.__enter__ = MagicMock(return_value=MagicMock())
        mock_open.return_value.__exit__ = MagicMock(return_value=False)
        mock_open.return_value.__enter__.return_value.read.return_value = json.dumps(refreshed_data)

        with patch("talos.flow.token.ensure_flow_token_fresh", return_value=True):
            with patch("builtins.open", mock_open):
                with pytest.raises(TokenExpiryError) as exc_info:
                    check_flow_token_expiry(decl, token_data)
                assert "仍不足" in str(exc_info.value)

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
