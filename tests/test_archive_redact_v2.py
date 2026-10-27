"""Tests for archive redaction using both host and per-task tokens + prefix wildcard.

E5 §9 I6: Archive redaction must cover:
  1. Host's current access_token (may have been refreshed since dispatch)
  2. Per-task token (tdir/creds/mcp-tokens/flow.json — the one used at dispatch)
  3. Any string matching the flow_oauth_ prefix (wildcard catch-all)

This prevents old tokens from surviving in archives when the host token
has already been refreshed to a new value.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from talos.executor.redact import redact_flow_token_in_bytes, redact_flow_prefix
from talos.executor.archive import _get_all_flow_tokens, _redact_sqlite, _redact_file


FAKE_TOKEN_OLD = "flow_oauth_old_dispatched_token_abc123"
FAKE_TOKEN_NEW = "flow_oauth_new_refreshed_token_xyz789"


def _make_state_db(path: Path, token: str) -> None:
    """Create a minimal state.db with a token embedded in a message."""
    conn = sqlite3.connect(str(path))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY,
            role TEXT,
            content TEXT,
            timestamp REAL
        )
    """)
    conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("assistant", f'cat mcp-tokens/flow.json | access_token={token}', 1234567890.0),
    )
    conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("user", "hello world", 1234567891.0),
    )
    conn.commit()
    conn.close()


class TestRedactFlowPrefix:
    """Unit tests for prefix-based wildcard redaction."""

    def test_replaces_flow_oauth_prefix(self):
        """Any string starting with flow_oauth_ gets replaced."""
        text = f"Bearer {FAKE_TOKEN_OLD} and also {FAKE_TOKEN_NEW}"
        result = redact_flow_prefix(text)
        assert "flow_oauth_" not in result
        assert FAKE_TOKEN_OLD not in result
        assert FAKE_TOKEN_NEW not in result

    def test_preserves_non_token_text(self):
        """Non-token text survives."""
        text = f"hello world {FAKE_TOKEN_OLD} goodbye"
        result = redact_flow_prefix(text)
        assert "hello world" in result
        assert "goodbye" in result

    def test_no_prefix_no_change(self):
        """Text without flow_oauth_ is unchanged."""
        text = "no tokens here at all"
        result = redact_flow_prefix(text)
        assert result == text


class TestGetAllFlowTokens:
    """Test that both host and per-task tokens are collected."""

    def test_returns_both_host_and_task_tokens(self, tmp_path):
        """Host token + per-task token are both returned."""
        # Host token
        host_tokens_dir = tmp_path / "host-tokens"
        host_tokens_dir.mkdir()
        (host_tokens_dir / "flow.json").write_text(
            json.dumps({"access_token": FAKE_TOKEN_NEW}), encoding="utf-8"
        )

        # Per-task token (in tdir/creds/mcp-tokens)
        tdir = tmp_path / "talos" / "tasks" / "t_test" / "1"
        creds_dir = tdir / "creds"
        task_tokens_dir = creds_dir / "mcp-tokens"
        task_tokens_dir.mkdir(parents=True)
        (task_tokens_dir / "flow.json").write_text(
            json.dumps({"access_token": FAKE_TOKEN_OLD}), encoding="utf-8"
        )

        with patch("talos.executor.archive._get_host_tokens_dir", return_value=host_tokens_dir):
            tokens = _get_all_flow_tokens(tdir)

        assert FAKE_TOKEN_OLD in tokens, "Per-task (dispatched) token must be collected"
        assert FAKE_TOKEN_NEW in tokens, "Host (current) token must be collected"

    def test_empty_when_no_token_files(self, tmp_path):
        """Returns empty list when no token files exist."""
        tdir = tmp_path / "tdir"
        tdir.mkdir()
        with patch("talos.executor.archive._get_host_tokens_dir", return_value=tmp_path / "noexist"):
            tokens = _get_all_flow_tokens(tdir)
        assert tokens == []


class TestArchiveRedactsOldToken:
    """When host token is refreshed, archive must still redact the old token."""

    def test_old_token_redacted_with_per_task_token(self, tmp_path, monkeypatch):
        """Host has new token, but state.db has old token → old token redacted."""
        monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))
        import importlib
        from talos.executor import constants as const_mod
        importlib.reload(const_mod)
        from talos.executor import archive as arch_mod
        importlib.reload(arch_mod)
        from talos.executor.archive import archive as archive_fn

        # Set up tdir
        tdir = tmp_path / "talos" / "tasks" / "t_test" / "1"
        tdir.mkdir(parents=True)

        # state.db has OLD token
        _make_state_db(tdir / "state.db", FAKE_TOKEN_OLD)

        # Per-task creds has OLD token
        creds_dir = tdir / "creds"
        task_tokens = creds_dir / "mcp-tokens"
        task_tokens.mkdir(parents=True)
        (task_tokens / "flow.json").write_text(
            json.dumps({"access_token": FAKE_TOKEN_OLD}), encoding="utf-8"
        )

        # Host token is NEW (refreshed)
        host_tokens = tmp_path / "host-tokens"
        host_tokens.mkdir()
        (host_tokens / "flow.json").write_text(
            json.dumps({"access_token": FAKE_TOKEN_NEW}), encoding="utf-8"
        )

        from talos.executor.collect import CollectedBundle
        bundle = CollectedBundle(
            task_id="t_test", run_id=1, tdir=tdir,
            result_json=None, result_raw=None, result_path=None,
            workspace_path=None, exit_code=0,
        )

        with patch("talos.executor.archive._get_host_tokens_dir", return_value=host_tokens):
            adir = archive_fn("t_test", 1, bundle)

        archived_db = adir / "state.db"
        assert archived_db.exists()
        conn = sqlite3.connect(str(archived_db))
        rows = conn.execute("SELECT content FROM messages").fetchall()
        conn.close()

        all_content = " ".join(r[0] for r in rows)
        assert FAKE_TOKEN_OLD not in all_content, \
            "Old (dispatched) token must be redacted even when host token changed"
        assert "flow_oauth_" not in all_content, \
            "flow_oauth_ prefix must not appear (wildcard redaction)"
        assert "hello world" in all_content, "Non-token content must survive"
