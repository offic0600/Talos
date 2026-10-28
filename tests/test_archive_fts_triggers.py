"""Tests for archive _redact_sqlite: full redaction order + real schema.

Tests:
1. test_redact_with_real_schema: build a DB from tests/fixtures/worker_state_schema.sql,
   insert a message containing a flow_oauth_ token, run _redact_sqlite, assert:
   - no error
   - byte-grep flow_oauth_ == 0
   - all triggers dropped
   - all views dropped
   - all FTS tables dropped
   - verdict.json can be written

2. test_redact_failure_no_state_db: force a redaction failure (corrupt DB),
   assert: state.db is NOT in the archive dir, but verdict.json IS present.
"""
import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from talos.executor.archive import _redact_sqlite, RedactError, archive
from talos.executor.adjudicate import Verdict
from talos.executor.collect import CollectedBundle

FIXTURE_SCHEMA = Path(__file__).parent / "fixtures" / "worker_state_schema.sql"


def _build_db_from_schema(path: Path, token: str = "flow_oauth_secret_token_abc123"):
    """Create a state.db using the real worker schema fixture, then insert
    a message containing a flow_oauth_ token."""
    schema_sql = FIXTURE_SCHEMA.read_text(encoding="utf-8")
    # Filter out internal SQLite tables (sqlite_sequence etc.)
    lines = [line for line in schema_sql.splitlines()
             if not line.strip().upper().startswith("CREATE TABLE SQLITE_")]
    clean_schema = "\n".join(lines)
    conn = sqlite3.connect(str(path))
    conn.executescript(clean_schema)

    # Insert a session and a message containing the token
    conn.execute(
        "INSERT OR IGNORE INTO sessions (id, source, created_source, model_config) "
        "VALUES ('s1', 'cli', 'test', '{}')"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) "
        "VALUES ('s1', 'user', ?, 1234567890.0)",
        (f"Here is the token: {token}",),
    )
    conn.commit()
    conn.close()


def test_redact_with_real_schema():
    """Build DB from real schema, insert token, redact, verify clean."""
    if not FIXTURE_SCHEMA.exists():
        pytest.fail(f"Fixture not found: {FIXTURE_SCHEMA}")

    token = "flow_oauth_secret_token_abc123"
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        src = tmpdir / "state.db"
        dest = tmpdir / "archived.db"

        _build_db_from_schema(src, token)

        # Run redaction — should NOT raise
        _redact_sqlite(src, dest, [token])

        # Assert: file exists
        assert dest.exists(), "archived state.db should exist"

        # Assert: byte-grep flow_oauth_ == 0
        raw = dest.read_bytes()
        assert b"flow_oauth_" not in raw, "flow_oauth_ found in archived state.db"

        # Assert: no triggers remain
        conn = sqlite3.connect(str(dest))
        triggers = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        assert len(triggers) == 0, f"Triggers should all be dropped: {[t[0] for t in triggers]}"

        # Assert: no views remain
        views = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='view'"
        ).fetchall()
        assert len(views) == 0, f"Views should all be dropped: {[v[0] for v in views]}"

        # Assert: no FTS tables remain
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        table_names = [t[0] for t in tables]
        assert not any("_fts" in t.lower() for t in table_names), \
            f"FTS tables should be dropped: {table_names}"

        # Assert: token is redacted in messages
        msg = conn.execute(
            "SELECT content FROM messages WHERE role='user' LIMIT 1"
        ).fetchone()
        if msg:
            assert "flow_oauth_" not in msg[0], f"Token not redacted: {msg[0][:80]}"

        conn.close()


def test_redact_failure_no_state_db_but_verdict_present():
    """Force a redaction failure via archive(), assert state.db is NOT in
    archive dir but verdict.json IS present."""
    import os
    from talos.executor.constants import task_dir, archive_dir

    task_id = "test_fail_task"
    run_id = 99999

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        # Create a fake tdir with a state.db that contains flow_oauth_
        tdir = tmpdir / "tasks" / task_id / str(run_id)
        tdir.mkdir(parents=True)
        state_db = tdir / "state.db"
        conn = sqlite3.connect(str(state_db))
        conn.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT);")
        conn.execute(
            "INSERT INTO messages (id, content) VALUES (1, 'flow_oauth_short')"
        )
        conn.commit()
        conn.close()

        # Override paths so archive() uses our tmpdir
        # We need to monkeypatch archive_dir and task_dir
        import talos.executor.archive as arch_mod

        orig_archive_dir = arch_mod.archive_dir
        orig_task_dir = arch_mod.task_dir

        arch_mod.archive_dir = lambda tid, rid: tmpdir / "archived" / tid / str(rid)
        arch_mod.task_dir = lambda tid, rid: tdir

        try:
            # Create a minimal bundle
            bundle = CollectedBundle(
                task_id=task_id,
                run_id=run_id,
                tdir=tdir,
                result_path=None,
                inspect={},
                workspace_path=None,
            )
            verdict = Verdict(
                status="done",
                problems=[],
                defects=[],
            )

            arch_mod.archive(task_id, run_id, bundle, verdict)

            adir = tmpdir / "archived" / task_id / str(run_id)

            # state.db should NOT exist (redaction failed, token still in DB)
            assert not (adir / "state.db").exists(), \
                "state.db should be deleted on redaction failure"

            # verdict.json should exist
            assert (adir / "verdict.json").exists(), \
                "verdict.json should be written even on redaction failure"

            # verdict should have the defect
            vdata = json.loads((adir / "verdict.json").read_text())
            defect_texts = " ".join(vdata.get("defects", []))
            assert "归档脱敏失败" in defect_texts, \
                f"defect should mention redaction failure: {vdata.get('defects')}"

        finally:
            arch_mod.archive_dir = orig_archive_dir
            arch_mod.task_dir = orig_task_dir
