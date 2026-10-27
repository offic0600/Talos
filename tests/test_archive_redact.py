"""Tests for archive-time desensitization of platform tokens (E5 §9 I6).

The archive must not contain access_token originals in:
  1. state.db (SQLite binary)
  2. trace.jsonl (text)

This test constructs a fake state.db with a token string, archives it,
and asserts the token is gone but other content survives.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from talos.executor.archive import archive
from talos.executor.collect import CollectedBundle
from talos.executor.redact import redact_flow_token_in_bytes


# A fake token that looks like a real Flow OAuth token.
FAKE_TOKEN = "flow_oauth_fake_test_token_1234567890abc"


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
        ("assistant", f'cat /tmp/hermes-worker-home/mcp-tokens/flow.json | access_token={token}', 1234567890.0),
    )
    conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("user", "hello world", 1234567891.0),
    )
    conn.commit()
    conn.close()


def _make_trace_file(path: Path, token: str) -> None:
    """Create a trace.jsonl with a token in a request header."""
    lines = [
        json.dumps({"request": {"headers": {"Authorization": f"Bearer {token}"}}}),
        json.dumps({"response": {"status": 200, "body": "ok"}}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestRedactFlowToken:
    """Unit tests for redact_flow_token_in_bytes."""

    def test_replaces_token_in_bytes(self):
        original = f"some prefix {FAKE_TOKEN} some suffix".encode("utf-8")
        redacted = redact_flow_token_in_bytes(original, FAKE_TOKEN)
        assert FAKE_TOKEN.encode() not in redacted
        assert b"***" in redacted
        assert b"some prefix" in redacted
        assert b"some suffix" in redacted

    def test_no_token_no_change(self):
        original = b"no token here at all"
        redacted = redact_flow_token_in_bytes(original, FAKE_TOKEN)
        assert redacted == original

    def test_multiple_occurrences_all_replaced(self):
        original = f"{FAKE_TOKEN} and {FAKE_TOKEN} again".encode("utf-8")
        redacted = redact_flow_token_in_bytes(original, FAKE_TOKEN)
        count = redacted.count(b"***")
        assert count == 2
        assert FAKE_TOKEN.encode() not in redacted


class TestArchiveStateDbRedaction:
    """Archive must strip access_token from state.db before writing."""

    def test_state_db_token_redacted_after_archive(self, tmp_path, monkeypatch):
        """Construct state.db with token, archive it, assert token gone."""
        monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))
        # Reload constants so task_dir/archive_dir use the new TALOS_HOME
        import importlib
        from talos.executor import constants as const_mod
        importlib.reload(const_mod)
        from talos.executor import archive as arch_mod
        importlib.reload(arch_mod)
        from talos.executor.archive import archive as archive_fn

        # task_dir returns TALOS_HOME/tasks/<task_id>/<run_id>
        tdir = tmp_path / "talos" / "tasks" / "t_test" / "1"
        tdir.mkdir(parents=True)
        state_db_path = tdir / "state.db"
        _make_state_db(state_db_path, FAKE_TOKEN)

        # Create a minimal bundle
        bundle = CollectedBundle(
            task_id="t_test",
            run_id=1,
            tdir=tdir,
            result_json=None,
            result_raw=None,
            result_path=None,
            workspace_path=None,
            exit_code=0,
        )

        # Archive with token redaction enabled
        with patch("talos.executor.archive._get_flow_access_token", return_value=FAKE_TOKEN):
            adir = archive_fn("t_test", 1, bundle)

        # Read archived state.db
        archived_db = adir / "state.db"
        assert archived_db.exists(), "state.db should be archived"

        conn = sqlite3.connect(str(archived_db))
        rows = conn.execute("SELECT content FROM messages").fetchall()
        conn.close()

        all_content = " ".join(r[0] for r in rows)
        assert FAKE_TOKEN not in all_content, "Token must not appear in archived state.db"
        assert "***" in all_content, "Token should be replaced with ***"
        assert "hello world" in all_content, "Non-token content must survive"

    def test_trace_file_token_redacted_after_archive(self, tmp_path, monkeypatch):
        """Construct trace.jsonl with token, archive it, assert token gone."""
        monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))
        import importlib
        from talos.executor import constants as const_mod
        importlib.reload(const_mod)
        from talos.executor import archive as arch_mod
        importlib.reload(arch_mod)
        from talos.executor.archive import archive as archive_fn

        tdir = tmp_path / "talos" / "tasks" / "t_test" / "1"
        tdir.mkdir(parents=True)
        trace_dir = tdir / "trace"
        trace_dir.mkdir()
        _make_trace_file(trace_dir / "trace.jsonl", FAKE_TOKEN)

        bundle = CollectedBundle(
            task_id="t_test",
            run_id=1,
            tdir=tdir,
            result_json=None,
            result_raw=None,
            result_path=None,
            workspace_path=None,
            exit_code=0,
        )

        with patch("talos.executor.archive._get_flow_access_token", return_value=FAKE_TOKEN):
            adir = archive_fn("t_test", 1, bundle)

        trace_archived = adir / "trace.jsonl"
        assert trace_archived.exists(), "trace.jsonl should be archived"
        content = trace_archived.read_text(encoding="utf-8")
        assert FAKE_TOKEN not in content, "Token must not appear in archived trace"
        assert "***" in content, "Token should be replaced with ***"
        assert "ok" in content, "Non-token content must survive"
