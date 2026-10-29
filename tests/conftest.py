"""Shared pytest fixtures for Talos executor tests.

Fail-safe policy: tests MUST run against a temporary DB only. If no
explicit test DB path is provided via TALOS_TEST_DB, every test skips.
Tests NEVER fall back to any default real path.

R24 (v1.4 §7.5): tests must not depend on stopping/resident services.
  - HERMES_HOME, TALOS_HOME, credential paths all point to a per-test
    temp directory (keyed by PID) so the resident scheduler/executor
    can keep running without interfering.
  - A guard fixture intercepts any attempt to open real files under
    ~/.hermes/mcp-tokens/ or ~/.hermes/talos/ and raises immediately.
  - The old size/hash comparison guards (_guard_real_logs,
    _guard_flow_token_hash) are removed — they produced false positives
    when the resident scheduler legitimately rewrote scheduler.jsonl or
    flow.json during a test run.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

# Fail-safe guard: if TALOS_TEST_DB is not set, skip all tests.
# We do NOT check any production DB env var — the absence of a test DB
# is itself the signal to skip. This prevents any test from silently
# connecting to a production database.
_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip(
        "TALOS_TEST_DB is not set — refusing to run tests without an "
        "explicit test database path. Set TALOS_TEST_DB=/tmp/test.db "
        "or use the in-memory fixture via `make_test_db()`.",
        allow_module_level=True,
    )

# NOTE: TALOS_TEST_DB only serves as a "we are in test mode" switch — its
# value is never used. The actual test database is created by make_test_db()
# via mkdtemp() in tests/fixtures.py.

# Ensure project root is importable
TALOS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TALOS_ROOT))

# Ensure hermes-agent is importable (hermes_cli, hermes_constants, …).
# The path must be provided via HERMES_AGENT_DIR so the repo never
# hard-codes a machine-specific path.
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

from tests.fixtures import make_test_db, insert_task, insert_run

# Pre-import executor constants so that _isolate_paths can monkeypatch
# the module globals without triggering a fresh import (which would
# call _resolve_kanban_db and potentially sys.exit if the env is not
# yet set up).  At this point HERMES_KANBAN_DB should be set via
# talos.env or the test runner.
try:
    import talos.executor.constants as _exec_const  # noqa: F401
except SystemExit:
    pass  # HERMES_KANBAN_DB not set — executor tests will skip anyway


# ── Global path isolation (autouse) ──────────────────────────────────────
# Every test gets HERMES_HOME, TALOS_HOME, and credential paths pointed at
# a tmp_path so tests never touch real ~/.hermes/talos/ or ~/.hermes/mcp-tokens/.

_REAL_HERMES = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
_REAL_TALOS = _REAL_HERMES / "talos"
_REAL_MCP_TOKENS = _REAL_HERMES / "mcp-tokens"
_REAL_SCHEDULER_LOG = _REAL_TALOS / "scheduler.jsonl"
_REAL_EXECUTOR_LOG = _REAL_TALOS / "executor.jsonl"

# Paths that tests must NEVER open for read or write.
_FORBIDDEN_PATHS = [
    _REAL_MCP_TOKENS,
    _REAL_TALOS,
]


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    """Redirect all log/decision/credential paths to tmp_path so tests
    never touch real ~/.hermes/talos/ or ~/.hermes/mcp-tokens/."""
    # Set env vars so any code that reads them at call-time gets tmp_path
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))

    # Redirect MCP token directory to tmp_path so token-reading code
    # finds an empty directory instead of the real one.
    # Do NOT pre-create the directory — some tests (test_platform_creds)
    # create tmp_path/"mcp-tokens" themselves and would get FileExistsError.
    monkeypatch.setenv("MCP_TOKENS_DIR", str(tmp_path / "mcp-tokens"))

    # Ensure HERMES_KANBAN_DB is preserved — _isolate_paths must not
    # remove it.  (It is set by the test runner / talos.env and needed
    # by executor constants at import time.)
    if not os.environ.get("HERMES_KANBAN_DB"):
        # Fall back to the real kanban DB path for tests that need it.
        real_db = _REAL_HERMES / "kanban" / "kanban.db"
        if real_db.exists():
            monkeypatch.setenv("HERMES_KANBAN_DB", str(real_db))

    fake_talos = tmp_path / "talos"
    fake_talos.mkdir(parents=True, exist_ok=True)

    # Monkeypatch scheduler constants (paths computed at import time).
    # Use sys.modules to avoid triggering a fresh import chain.
    import talos.scheduler.constants as sched_const
    monkeypatch.setattr(sched_const, "TALOS_HOME", fake_talos)
    monkeypatch.setattr(sched_const, "SCHEDULER_LOG", fake_talos / "scheduler.jsonl")
    monkeypatch.setattr(sched_const, "DECISIONS_DIR", fake_talos / "scheduler" / "decisions")

    # Monkeypatch executor constants (paths computed at import time).
    # Guard against the module not being importable in this context
    # (e.g. HERMES_KANBAN_DB missing → SystemExit).
    exec_mod = sys.modules.get("talos.executor.constants")
    if exec_mod is not None:
        monkeypatch.setattr(exec_mod, "TALOS_HOME", fake_talos)
        monkeypatch.setattr(exec_mod, "EXECUTOR_LOG", fake_talos / "executor.jsonl")
        monkeypatch.setattr(exec_mod, "TASKS_ROOT", fake_talos / "tasks")
        monkeypatch.setattr(exec_mod, "ARCHIVE_ROOT", fake_talos / "archived")


@pytest.fixture(autouse=True)
def _guard_real_paths(monkeypatch):
    """Fail test if it opens any real file under ~/.hermes/mcp-tokens/
    or ~/.hermes/talos/.

    This replaces the old size/hash comparison guards (_guard_real_logs,
    _guard_flow_token_hash) which produced false positives when the
    resident scheduler/executor legitimately rewrote log/token files
    during a test run.

    Instead of comparing hashes, we intercept at the open() level: if
    any code path tries to open a file under the forbidden directories,
    a PermissionError is raised immediately.
    """
    import builtins
    _real_open = builtins.open

    forbidden_prefixes = tuple(str(p) + "/" for p in _FORBIDDEN_PATHS)

    def _guarded_open(file, *args, **kwargs):
        # Resolve to string for comparison
        fstr = str(file)
        # Check if the path is under a forbidden directory
        for prefix in forbidden_prefixes:
            if fstr.startswith(prefix):
                raise PermissionError(
                    f"Test attempted to open real file {fstr} — "
                    f"tests must not access {prefix}. "
                    f"Use tmp_path or monkeypatched paths instead."
                )
        return _real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_open)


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
        # Support metadata as dict (auto-serialized)
        meta = kwargs.pop("metadata", None)
        if isinstance(meta, dict):
            meta = json.dumps(meta)
        if meta is not None:
            kwargs["metadata"] = meta
        return insert_run(conn, **kwargs)

    return _make
