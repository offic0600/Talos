"""Tests for Flow token expiry check before dispatching platform-credential tasks.

Before dispatching a task that declares credentials: platform, the executor
checks the host Flow token's remaining validity:
  - If remaining > task_max_runtime + 300s → proceed (OK)
  - If remaining <= task_max_runtime + 300s → try to refresh
  - If refresh fails → don't dispatch, log error, retry next tick

Design ref: E5 §3 — token refresh before dispatch.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from talos.executor.credentials import TokenExpiryError
from talos.executor.spawn import check_flow_token_expiry


class TestCheckFlowTokenExpiry:
    """Three scenarios: sufficient, needs refresh, refresh fails."""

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
        """Token about to expire → refresh succeeds → returns OK."""
        now = time.time()
        # task_max_runtime = 60 + 900 + 60 = 1020s
        # need > 1320s, but token only has 100s left
        token_data = {
            "access_token": "flow_oauth_fake_token_12345",
            "expires_at": now + 100,
        }
        decl = self._make_decl(verification_timeout_s=900)

        # Mock the refresh function to return a new token with extended expiry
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
        """Token about to expire → refresh fails → raises TokenExpiryError."""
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
