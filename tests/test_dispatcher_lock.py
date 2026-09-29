"""Tests for E3: dispatcher lock via fcntl.flock.

E3: 启动时以 fcntl.flock(LOCK_EX|LOCK_NB) 持有
~/.hermes/kanban/.dispatcher.lock 至进程退出；
拿不到 → 自检硬性失败，报告持锁者提示。
"""
from __future__ import annotations

import fcntl
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from talos.executor.loop import acquire_dispatcher_lock


class TestDispatcherLock:
    """E3: fcntl.flock(LOCK_EX|LOCK_NB) on .dispatcher.lock."""

    def test_acquire_lock_succeeds_when_free(self, tmp_path):
        """Lock acquisition succeeds when no one holds it."""
        lock_path = tmp_path / ".dispatcher.lock"
        fd = acquire_dispatcher_lock(lock_path)
        assert fd is not None, "should return a valid fd when lock is free"
        os.close(fd)

    def test_acquire_lock_fails_when_held(self, tmp_path):
        """Lock acquisition fails (returns None) when another process holds it."""
        lock_path = tmp_path / ".dispatcher.lock"
        # First, hold the lock
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd1 = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd1, fcntl.LOCK_EX | fcntl.LOCK_NB)

        # Try to acquire — should fail
        fd2 = acquire_dispatcher_lock(lock_path)
        assert fd2 is None, "should return None when lock is held by another"

        fcntl.flock(fd1, fcntl.LOCK_UN)
        os.close(fd1)

    def test_lock_released_on_close(self, tmp_path):
        """After closing fd, lock is released and can be re-acquired."""
        lock_path = tmp_path / ".dispatcher.lock"
        fd1 = acquire_dispatcher_lock(lock_path)
        assert fd1 is not None
        os.close(fd1)

        # Should be able to acquire again
        fd2 = acquire_dispatcher_lock(lock_path)
        assert fd2 is not None, "should re-acquire after fd closed"
        os.close(fd2)
