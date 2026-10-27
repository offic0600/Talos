"""Test that archive always writes verdict.json even when state.db redaction fails.

Root cause: _redact_sqlite uses "SELECT rowid, ..." which fails on WITHOUT ROWID
tables (e.g. messages_fts_config in Hermes state.db). The exception propagates
through _redact_file → archive, skipping verdict.json and inspect.json writes.
"""
import json
import sqlite3
from pathlib import Path

import pytest

from talos.executor.archive import archive, _redact_sqlite
from talos.executor.collect import CollectedBundle
from talos.executor.adjudicate import Verdict
from talos.executor.constants import TASKS_ROOT, ARCHIVE_ROOT


def _make_state_db_with_fts(path: Path):
    """Create a state.db with a WITHOUT ROWID table (reproduces the bug)."""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
    conn.execute("INSERT INTO messages (content) VALUES ('hello flow_oauth_test12345678 world')")
    # FTS config table — this triggers "no such column: rowid"
    conn.execute("CREATE TABLE messages_fts_config (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
    conn.execute("INSERT INTO messages_fts_config (k, v) VALUES ('version', '4')")
    conn.commit()
    conn.close()


class TestRedactSqliteWithoutRowid:
    """_redact_sqlite must handle WITHOUT ROWID tables gracefully."""

    def test_without_rowid_table_does_not_crash(self, tmp_path):
        """_redact_sqlite must not crash on WITHOUT ROWID tables."""
        src = tmp_path / "state.db"
        _make_state_db_with_fts(src)
        dest = tmp_path / "state_redacted.db"

        # Must not raise
        _redact_sqlite(src, dest, [])

        # The regular table data must be preserved
        conn = sqlite3.connect(str(dest))
        rows = conn.execute("SELECT content FROM messages").fetchall()
        conn.close()
        assert len(rows) == 1
        assert "hello" in rows[0][0]


class TestArchiveVerdictAlwaysWritten:
    """verdict.json must always be written, even if state.db redaction has issues."""

    def test_verdict_json_written_with_real_state_db(self, tmp_path, monkeypatch):
        """Full archive flow with a state.db containing WITHOUT ROWID tables."""
        # Override TALOS_HOME so paths resolve under tmp_path
        monkeypatch.setattr("talos.executor.constants.TALOS_HOME", tmp_path / "talos")
        monkeypatch.setattr("talos.executor.constants.TASKS_ROOT", tmp_path / "talos" / "tasks")
        monkeypatch.setattr("talos.executor.constants.ARCHIVE_ROOT", tmp_path / "talos" / "archived")

        tdir = tmp_path / "talos" / "tasks" / "t_test" / "1"
        tdir.mkdir(parents=True)
        state_db = tdir / "state.db"
        _make_state_db_with_fts(state_db)

        result_path = tdir / "out" / "result.json"
        result_path.parent.mkdir(parents=True)
        result_path.write_text(json.dumps({"schema": 1, "status": "done", "summary": "test"}))

        bundle = CollectedBundle(
            task_id="t_test",
            run_id=1,
            tdir=tdir,
            result_path=result_path,
            workspace_path=None,
            inspect={"exit_code": 0},
        )
        verdict = Verdict(status="unmet", problems=["test problem"])

        archive_dir = archive("t_test", 1, bundle, verdict)

        assert (archive_dir / "verdict.json").exists(), (
            "verdict.json must exist in archive even when state.db has WITHOUT ROWID tables"
        )
        verdict_data = json.loads((archive_dir / "verdict.json").read_text())
        assert verdict_data["status"] == "unmet"
