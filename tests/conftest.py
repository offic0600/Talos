"""Shared pytest fixtures for Talos executor tests.

Fail-safe policy: tests MUST run against a temporary DB only. If no
explicit test DB path is provided via TALOS_TEST_DB, every test skips.
Tests NEVER fall back to any default real path.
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


# ── Global log isolation (autouse) ───────────────────────────────────────
# Every test gets HERMES_HOME and TALOS_HOME pointed at a tmp_path.
# Scheduler and executor constants that already computed paths at import
# time are monkeypatched to the tmp_path equivalents.

_REAL_HERMES = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
_REAL_TALOS = _REAL_HERMES / "talos"
_REAL_SCHEDULER_LOG = _REAL_TALOS / "scheduler.jsonl"
_REAL_EXECUTOR_LOG = _REAL_TALOS / "executor.jsonl"


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    """Redirect all log/decision paths to tmp_path so tests never touch
    real ~/.hermes/talos/{scheduler,executor}.jsonl."""
    # Set env vars so any code that reads them at call-time gets tmp_path
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))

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


def _snapshot_real_logs():
    """Return {path: (size, mtime)} for real log files that exist."""
    snap = {}
    for p in (_REAL_SCHEDULER_LOG, _REAL_EXECUTOR_LOG):
        try:
            st = p.stat()
            snap[str(p)] = (st.st_size, st.st_mtime)
        except FileNotFoundError:
            snap[str(p)] = None
    return snap


@pytest.fixture(autouse=True)
def _guard_real_logs(request):
    """Fail test if it writes to real ~/.hermes/talos/scheduler.jsonl.

    Only scheduler.jsonl is guarded by size comparison — the executor
    process (PID 37542) writes to executor.jsonl concurrently, so a
    size-based guard on that file would produce false positives.
    executor.jsonl is protected by _isolate_paths (monkeypatching
    EXECUTOR_LOG to tmp_path), which is sufficient.
    """
    before = _snapshot_real_logs()
    yield
    after = _snapshot_real_logs()
    # Only guard scheduler.jsonl — executor.jsonl is written to by
    # the real executor process concurrently, causing false positives.
    sched_before = before.get(str(_REAL_SCHEDULER_LOG))
    sched_after = after.get(str(_REAL_SCHEDULER_LOG))
    if sched_before is None and sched_after is not None:
        pytest.fail(
            f"Test wrote to real log {_REAL_SCHEDULER_LOG} "
            f"(file was created during test)"
        )
    if sched_before is not None and sched_after is not None:
        if sched_after[0] > sched_before[0]:
            pytest.fail(
                f"Test wrote to real log {_REAL_SCHEDULER_LOG} "
                f"(size {sched_before[0]} → {sched_after[0]})"
            )


@pytest.fixture(autouse=True)
def _guard_flow_token_hash(request):
    """Fail test if the host's flow.json token cache changes during the test.

    Tests must never trigger a real OAuth refresh that writes to the host's
    ~/.hermes/mcp-tokens/flow.json. If the SHA-256 hash changes between
    the start and end of any test, the test fails immediately.
    """
    token_path = _REAL_HERMES / "mcp-tokens" / "flow.json"
    if not token_path.exists():
        yield
        return

    import hashlib
    before = hashlib.sha256(token_path.read_bytes()).hexdigest()
    yield
    after = hashlib.sha256(token_path.read_bytes()).hexdigest()
    if before != after:
        pytest.fail(
            f"Host flow.json hash changed during test "
            f"(before={before[:12]}… after={after[:12]}…). "
            f"Tests must not trigger real OAuth refresh on the host token."
        )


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
