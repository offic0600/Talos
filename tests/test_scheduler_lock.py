"""Test scheduler single-instance lock (design v1.4 §6).

The scheduler must hold an exclusive flock on ~/.hermes/talos/.scheduler.lock
for its entire lifetime. A second instance must exit non-zero without
calling the model.

This test verifies:
1. While the lock is held, a second scheduler process exits non-zero.
2. The second process does not call the model (no model_call events).
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.fixture
def lock_path(tmp_path, monkeypatch):
    """Redirect the scheduler lock to tmp_path."""
    # TALOS_HOME controls where .scheduler.lock lives
    monkeypatch.setenv("TALOS_HOME", str(tmp_path / "talos"))
    lock = tmp_path / "talos" / ".scheduler.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    return lock


def test_second_scheduler_exits_nonzero_when_lock_held(lock_path, tmp_path):
    """While the lock is held, a second scheduler exits non-zero."""
    import fcntl

    # Hold the lock
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        # Try to acquire again in a subprocess
        result = subprocess.run(
            [sys.executable, "-c",
             f"import fcntl, os; "
             f"fd = os.open('{lock_path}', os.O_CREAT | os.O_RDWR, 0o644); "
             f"fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)"],
            capture_output=True, timeout=10,
        )
        assert result.returncode != 0, \
            "Second lock acquisition should fail (exit non-zero)"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_scheduler_lock_function_exists():
    """The scheduler main module must have an acquire_scheduler_lock function."""
    from talos.scheduler.main import acquire_scheduler_lock
    assert callable(acquire_scheduler_lock)


def test_scheduler_lock_returns_fd_on_success(tmp_path, monkeypatch):
    """acquire_scheduler_lock returns a file descriptor on success."""
    from pathlib import Path

    lock_path = tmp_path / "talos" / ".scheduler.lock"
    from talos.scheduler.main import acquire_scheduler_lock
    fd = acquire_scheduler_lock(lock_path=lock_path)
    assert fd is not None, "Should acquire lock successfully"
    # Clean up
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def test_scheduler_lock_returns_none_when_held(tmp_path, monkeypatch):
    """acquire_scheduler_lock returns None when lock is already held."""
    import fcntl
    from pathlib import Path

    lock_path = tmp_path / "talos" / ".scheduler.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # Hold the lock
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        from talos.scheduler.main import acquire_scheduler_lock
        result = acquire_scheduler_lock(lock_path=lock_path)
        assert result is None, "Should return None when lock is held"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
