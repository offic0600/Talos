"""Tests for archive FTS trigger handling.

When state.db has FTS virtual tables AND triggers that reference them,
_redact_sqlite must drop the triggers BEFORE dropping the FTS tables.
Otherwise, column-level REPLACE on messages table fires triggers that
try to INSERT INTO the already-dropped FTS table → OperationalError.
"""
import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from talos.executor.archive import _redact_sqlite, RedactError


def _make_state_db_with_fts_and_triggers(path: Path):
    """Create a state.db with FTS tables, shadow tables, and triggers
    that reference the FTS tables — mimicking real hermes state.db structure."""
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id INTEGER,
            role TEXT,
            content TEXT,
            tool_name TEXT,
            tool_calls TEXT,
            message_uid TEXT,
            display_order INTEGER,
            display_identity TEXT,
            display_kind TEXT,
            active INTEGER DEFAULT 1,
            compacted INTEGER DEFAULT 0,
            timestamp TEXT
        );

        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY,
            source TEXT,
            model_config TEXT DEFAULT '{}'
        );

        CREATE TABLE state_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        -- FTS5 virtual table
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            content, tool_name, tool_calls,
            content='messages', content_rowid='id'
        );

        -- FTS5 trigram virtual table
        CREATE VIRTUAL TABLE messages_fts_trigram USING fts5(
            content, tool_name,
            content='messages', content_rowid='id',
            tokenize='trigram'
        );

        -- Triggers that reference FTS tables (these are the problem)
        CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages
        BEGIN
            INSERT INTO messages_fts(rowid, content, tool_name, tool_calls)
            VALUES (new.id, new.content, new.tool_name, new.tool_calls);
        END;

        CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages
        BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls)
            VALUES ('delete', old.id, old.content, old.tool_name, old.tool_calls);
        END;

        CREATE TRIGGER messages_fts_trigram_insert AFTER INSERT ON messages
        WHEN new.role <> 'tool'
        BEGIN
            INSERT INTO messages_fts_trigram(rowid, content, tool_name)
            VALUES (new.id, new.content, new.tool_name);
        END;

        CREATE TRIGGER messages_fts_trigram_delete AFTER DELETE ON messages
        WHEN old.role <> 'tool'
        BEGIN
            INSERT INTO messages_fts_trigram(messages_fts_trigram, rowid, content, tool_name)
            VALUES ('delete', old.id, old.content, old.tool_name);
        END;
    """)
    # Insert a token in messages content
    conn.execute(
        "INSERT INTO sessions (id, source, model_config) VALUES (1, 'cli', '{}')"
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, content) VALUES (1, 1, 'user', 'flow_oauth_secret_token_here')"
    )
    conn.commit()
    conn.close()


def test_redact_sqlite_drops_fts_triggers_before_tables():
    """_redact_sqlite must drop triggers that reference FTS tables before
    dropping the FTS tables, otherwise UPDATE on messages fires triggers
    that try to INSERT into already-dropped FTS tables."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        src = tmpdir / "state.db"
        dest = tmpdir / "archived.db"

        _make_state_db_with_fts_and_triggers(src)

        # This should NOT raise OperationalError: no such table: messages_fts_trigram
        _redact_sqlite(src, dest, ["flow_oauth_secret_token_here"])

        # Verify: dest exists, no FTS tables, no triggers, no token
        conn = sqlite3.connect(str(dest))
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        table_names = [t[0] for t in tables]

        # No FTS tables should remain
        assert not any("_fts" in t for t in table_names), \
            f"FTS tables should be dropped: {table_names}"

        # No triggers should reference FTS tables
        triggers = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        for tname, tsql in triggers:
            assert "messages_fts" not in (tsql or ""), \
                f"Trigger {tname} still references FTS table"

        # Token should be redacted
        msg = conn.execute(
            "SELECT content FROM messages WHERE id=1"
        ).fetchone()
        assert "flow_oauth_" not in msg[0], \
            f"Token not redacted: {msg[0][:50]}"

        conn.close()

        # Byte-level: no flow_oauth_
        raw = dest.read_bytes()
        assert b"flow_oauth_" not in raw, "flow_oauth_ found in archived state.db"


def test_redact_sqlite_preserves_non_fts_triggers():
    """Triggers that don't reference FTS tables should be preserved."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        src = tmpdir / "state.db"
        dest = tmpdir / "archived.db"

        conn = sqlite3.connect(str(src))
        conn.executescript("""
            CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT);
            CREATE TRIGGER messages_uid_insert AFTER INSERT ON messages
            WHEN new.content IS NOT NULL
            BEGIN
                UPDATE messages SET content = new.content || '_uid' WHERE id = new.id;
            END;
        """)
        conn.execute("INSERT INTO messages (id, content) VALUES (1, 'flow_oauth_test')")
        conn.commit()
        conn.close()

        _redact_sqlite(src, dest, ["flow_oauth_test"])

        conn = sqlite3.connect(str(dest))
        triggers = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        trigger_names = [t[0] for t in triggers]
        assert "messages_uid_insert" in trigger_names, \
            f"Non-FTS trigger should be preserved: {trigger_names}"
        conn.close()
