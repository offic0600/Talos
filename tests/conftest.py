"""Shared pytest fixtures for Talos executor tests.

Fail-safe policy: tests MUST run against a temporary DB only. If no
explicit test DB path is provided via TALOS_TEST_DB, every test skips.
Tests NEVER fall back to any default real path.

R24 (v1.4 §7.5): tests must not depend on stopping/resident services.
  - HERMES_HOME, TALOS_HOME, HERMES_KANBAN_DB, TALOS_MCP_TOKENS_DIR all point
    to a session-level temp directory (keyed by PID) so the resident
    scheduler/executor can keep running without interfering.
  - An audit hook (sys.addaudithook) intercepts ALL file access patterns
    (builtins.open, pathlib, os.open, sqlite3.connect, os.rename,
    os.remove, shutil.rmtree) against real ~/.hermes paths.
  - Limitation: subprocesses are NOT protected by the audit hook.
    Tests rely on environment variables pointing to tmp_path so
    subprocess code also uses temp paths.

Kanban DB isolation (评审一):
  - HERMES_KANBAN_DB is set to a session-level temp path BEFORE any
    talos module is imported, so scheduler/constants.py and
    executor/constants.py resolve the temp path at import time.
  - The schema is created via the kernel's public init_db()
    (hermes_cli/kanban_db_connect.py:755), not hand-written DDL.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

# Fail-safe guard: if TALOS_TEST_DB is not set, skip all tests.
_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip(
        "TALOS_TEST_DB is not set — refusing to run tests without an "
        "explicit test database path. Set TALOS_TEST_DB=/tmp/test.db "
        "or use the in-memory fixture via `make_test_db()`.",
        allow_module_level=True,
    )

# Ensure project root is importable
TALOS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TALOS_ROOT))

# Ensure hermes-agent is importable (hermes_cli, hermes_constants, …).
_hermes_dir = os.environ.get("HERMES_AGENT_DIR")
if not _hermes_dir:
    pytest.exit(
        "HERMES_AGENT_DIR is not set — tests need the hermes-agent checkout\n"
        "to import hermes_cli. Set it before running pytest, e.g.:\n\n"
        '  export HERMES_AGENT_DIR="$HOME/.hermes/hermes-agent"\n'
        "  pytest tests/",
        returncode=2,
    )
sys.path.insert(0, str(Path(_hermes_dir).resolve()))  # type: ignore[arg-type]

# ── Session-level temp dir + env vars (BEFORE any talos import) ──────────
# Per 评审一.1: set HERMES_KANBAN_DB / HERMES_HOME / TALOS_MCP_TOKENS_DIR to a
# session-level temp directory BEFORE importing any talos module, so that
# module-level constants (scheduler/constants.py:69, executor/constants.py:72)
# resolve to the temp path at import time.
_SESSION_TMP = Path(tempfile.mkdtemp(prefix=f"talos-pytest-{os.getpid()}-"))
_SESSION_KANBAN_DB = _SESSION_TMP / "kanban.db"
_SESSION_TALOS_HOME = _SESSION_TMP / "talos"
_SESSION_TALOS_HOME.mkdir(parents=True, exist_ok=True)

os.environ["HERMES_HOME"] = str(_SESSION_TMP)
os.environ["TALOS_HOME"] = str(_SESSION_TALOS_HOME)
os.environ["HERMES_KANBAN_DB"] = str(_SESSION_KANBAN_DB)
os.environ["TALOS_MCP_TOKENS_DIR"] = str(_SESSION_TMP / "mcp-tokens")
os.environ["TALOS_WORKER_PREFIX"] = "talos-test-"

# ── Create kanban schema via kernel public API (评审一.2) ─────────────────
# init_db() is at hermes_cli/kanban_db_connect.py:755.
# It creates all tables (tasks, task_links, task_comments, task_events,
# task_runs, task_attachments, kanban_notify_subs) via SCHEMA_SQL
# (kanban_db.py:874) and runs migration passes.
from hermes_cli.kanban_db_connect import init_db as _init_db  # noqa: E402

_init_db(_SESSION_KANBAN_DB)

# ── Now safe to import talos modules ─────────────────────────────────────
from tests.fixtures import make_test_db, insert_task, insert_run  # noqa: E402

import talos.executor.constants as _exec_const  # noqa: E402, F401
import talos.scheduler.constants as _sched_const  # noqa: E402, F401


# ── Audit-hook guard (installed once at configure time) ──────────────────
#
# Resolve the REAL forbidden directories BEFORE any test fixture patches
# HOME / HERMES_HOME.  We use Path.home() which reads the real os.environ
# at import time — at this point no monkeypatch has run yet.

_REAL_HOME = Path.home()
_REAL_HERMES = _REAL_HOME / ".hermes"
_REAL_MCP_TOKENS = (_REAL_HERMES / "mcp-tokens").resolve()
_REAL_TALOS = (_REAL_HERMES / "talos").resolve()
_REAL_KANBAN = (_REAL_HERMES / "kanban").resolve()

_FORBIDDEN_PREFIXES = tuple(
    str(p) + "/" for p in (_REAL_MCP_TOKENS, _REAL_TALOS, _REAL_KANBAN)
)

_GUARDED_EVENTS = frozenset({
    "open",               # builtins.open, io.open, pathlib open
    "os.open",            # low-level os.open
    "sqlite3.connect",    # sqlite3.connect
    "os.rename",          # os.rename(src, dst)
    "os.remove",          # os.remove(path)
    "shutil.rmtree",      # shutil.rmtree(path)
})


def _path_is_forbidden(path_str: str) -> bool:
    """Check if a path falls under any forbidden directory."""
    try:
        resolved = str(Path(path_str).resolve())
    except Exception:
        resolved = path_str
    for prefix in _FORBIDDEN_PREFIXES:
        if resolved.startswith(prefix) or path_str.startswith(prefix):
            return True
    return False


def _audit_hook(event, args):
    """Audit hook that blocks file access to real ~/.hermes paths."""
    if event not in _GUARDED_EVENTS:
        return
    paths_to_check = []
    if event in ("os.rename",):
        if len(args) >= 1:
            paths_to_check.append(str(args[0]))
        if len(args) >= 2:
            paths_to_check.append(str(args[1]))
    else:
        if len(args) >= 1:
            paths_to_check.append(str(args[0]))

    for p in paths_to_check:
        if _path_is_forbidden(p):
            raise PermissionError(
                f"Test audit-hook guard: blocked {event} on {p} — "
                f"tests must not access real ~/.hermes paths. "
                f"Use tmp_path or monkeypatched paths instead."
            )


# Install the audit hook ONCE at module import time.
sys.addaudithook(_audit_hook)


# ── Global path isolation (autouse) — second layer of defense (评审一.3) ──

@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    """Redirect all log/decision/credential paths to tmp_path so tests
    never touch real ~/.hermes/talos/ or ~/.hermes/mcp-tokens/.

    This is the second layer of defense:
      - Layer 1: session-level env vars set before talos import (above)
      - Layer 2: per-test monkeypatch of module-level constants (here)
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))
    monkeypatch.setenv("TALOS_MCP_TOKENS_DIR", str(tmp_path / "mcp-tokens"))

    # Point HERMES_KANBAN_DB at the session-level temp DB so code that
    # reads the env var at call-time (not import-time) also gets the
    # temp path.
    monkeypatch.setenv("HERMES_KANBAN_DB", str(_SESSION_KANBAN_DB))

    fake_talos = tmp_path / "talos"
    fake_talos.mkdir(parents=True, exist_ok=True)

    # Monkeypatch scheduler constants (paths computed at import time).
    monkeypatch.setattr(_sched_const, "TALOS_HOME", fake_talos)
    monkeypatch.setattr(_sched_const, "SCHEDULER_LOG", fake_talos / "scheduler.jsonl")
    monkeypatch.setattr(_sched_const, "DECISIONS_DIR", fake_talos / "scheduler" / "decisions")
    # Also patch KANBAN_DB in case board.py imported it by value.
    monkeypatch.setattr(_sched_const, "KANBAN_DB", _SESSION_KANBAN_DB)

    # Monkeypatch executor constants (paths computed at import time).
    monkeypatch.setattr(_exec_const, "TALOS_HOME", fake_talos)
    monkeypatch.setattr(_exec_const, "EXECUTOR_LOG", fake_talos / "executor.jsonl")
    monkeypatch.setattr(_exec_const, "TASKS_ROOT", fake_talos / "tasks")
    monkeypatch.setattr(_exec_const, "ARCHIVE_ROOT", fake_talos / "archived")
    monkeypatch.setattr(_exec_const, "KANBAN_DB", _SESSION_KANBAN_DB)

    # Patch board.KANBAN_DB (imported from scheduler.constants at import time).
    import talos.scheduler.board as _board
    monkeypatch.setattr(_board, "KANBAN_DB", _SESSION_KANBAN_DB)

    # Set test container prefix
    monkeypatch.setenv("TALOS_WORKER_PREFIX", "talos-test-")
    monkeypatch.setattr(_exec_const, "WORKER_PREFIX", "talos-test-")


@pytest.fixture
def conn():
    """Provide a fresh temporary kanban DB with real schema."""
    conn, _db_path = make_test_db()
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def make_task(conn):
    """Insert a task and return its id."""
    created = []

    def _make(**kwargs) -> str:
        task_id = insert_task(conn, **kwargs)
        created.append(task_id)
        return task_id

    return _make


@pytest.fixture
def make_run(conn):
    """Insert a task_runs row and return its id."""
    def _make(**kwargs) -> int:
        meta = kwargs.pop("metadata", None)
        if isinstance(meta, dict):
            meta = json.dumps(meta)
        if meta is not None:
            kwargs["metadata"] = meta
        return insert_run(conn, **kwargs)

    return _make
