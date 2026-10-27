"""Test: container crash with no state.db → instance_not_started (environment block).

When the worker container crashes before hermes can initialize (e.g.
PermissionError on HERMES_HOME), no state.db is created. The current
check_model_calls silently passes when state.db is missing, causing the
verdict to fall through to "unmet" (retried) instead of
"instance_not_started" (blocked as environment problem).

This test verifies:
  1. When state.db is missing AND exit_code≠0/137/143 → returns error string
  2. When state.db is missing AND exit_code=0 → returns defect (not silent)
  3. When exit_code=137 (docker stop) → still passes (no error, no defect)
"""
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip("TALOS_TEST_DB not set", allow_module_level=True)

TALOS_ROOT = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))

from talos.executor.adjudicate import check_model_calls
from talos.executor.collect import CollectedBundle
from talos.executor.declarations import Declaration, ResourceSpec


def _make_decl() -> Declaration:
    """Minimal declaration with requires_model_call=True."""
    return Declaration(
        resources=ResourceSpec(memory_mb=512, cpus=0.5),
        requires_model_call=True,
    )


def test_crash_no_state_db_nonzero_exit_returns_error():
    """Container crashed (exit_code=1) and no state.db → should return error.

    This is the PermissionError scenario: hermes never started, so no
    state.db exists. The current code returns None (silently passes),
    causing the verdict to be "unmet" instead of "instance_not_started".
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tdir = Path(tmpdir)
        bundle = CollectedBundle(
            task_id="t_test_crash",
            run_id=1,
            tdir=tdir,
            workspace_path=tdir / "work",
            exit_code=1,  # Container crashed (not 137/143 which are docker stop)
        )
        # No state.db created in tdir or workspace_path

        decl = _make_decl()
        error, defects = check_model_calls(decl, bundle)

        # SHOULD return an error string (not None)
        assert error is not None, (
            "check_model_calls returned None when state.db is missing and "
            "exit_code=1. Container crashed before hermes could initialize — "
            "this should be flagged as 'instance_not_started' (environment "
            "problem), not silently passed."
        )
        assert "exit" in error.lower() or "crash" in error.lower() or "state" in error.lower(), (
            f"Error message should mention the crash/state.db absence: {error}"
        )


def test_no_state_db_zero_exit_returns_defect():
    """When exit_code=0 and no state.db, return a defect (not silent).

    A clean exit without state.db means we can't verify model calls.
    Previously this was silently skipped; now it must produce a defect
    so the verdict has a trace.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tdir = Path(tmpdir)
        bundle = CollectedBundle(
            task_id="t_test_clean",
            run_id=1,
            tdir=tdir,
            workspace_path=tdir / "work",
            exit_code=0,  # Clean exit
        )

        decl = _make_decl()
        error, defects = check_model_calls(decl, bundle)
        assert error is None, (
            f"check_model_calls should not return error when exit_code=0: {error}"
        )
        assert len(defects) > 0, (
            "check_model_calls should return a defect when state.db is missing "
            "and exit_code=0. Previously this was silently skipped — now it "
            "must produce a defect for traceability."
        )
        assert "state.db" in defects[0] or "模型调用" in defects[0], (
            f"Defect should mention state.db or model calls: {defects}"
        )


def test_no_state_db_docker_stop_still_passes():
    """When exit_code=137 (docker stop) and no state.db, still pass.

    137=SIGKILL is the normal exit code from `docker stop`. It doesn't
    indicate a crash — the container was healthy but externally stopped.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tdir = Path(tmpdir)
        bundle = CollectedBundle(
            task_id="t_test_stop",
            run_id=1,
            tdir=tdir,
            workspace_path=tdir / "work",
            exit_code=137,  # docker stop (SIGKILL)
        )

        decl = _make_decl()
        error, defects = check_model_calls(decl, bundle)
        assert error is None, (
            f"check_model_calls should pass when exit_code=137 (docker stop): {error}"
        )
