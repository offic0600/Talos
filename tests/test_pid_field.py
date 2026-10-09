"""Test: every log_event record includes a pid field."""
from __future__ import annotations

import json
import os
from unittest.mock import patch

from talos.scheduler import constants as sched_const
from talos.scheduler.constants import log_event as sched_log_event


class TestPidField:
    """Each log event must include pid=os.getpid()."""

    def test_scheduler_log_event_has_pid(self, tmp_path, monkeypatch):
        """scheduler.log_event writes a 'pid' field equal to os.getpid()."""
        tmp_log = tmp_path / "scheduler.jsonl"
        monkeypatch.setattr(sched_const, "SCHEDULER_LOG", tmp_log)
        sched_log_event("tick", duration_ms=1.0, extra={"ready": 0})
        lines = tmp_log.read_text().strip().split("\n")
        rec = json.loads(lines[-1])
        assert "pid" in rec, f"pid field missing from record: {rec}"
        assert rec["pid"] == os.getpid()

    def test_executor_log_event_has_pid(self, tmp_path, monkeypatch):
        """executor.log_event writes a 'pid' field equal to os.getpid()."""
        from talos.executor import constants as exec_const
        from talos.executor.constants import log_event as exec_log_event
        tmp_log = tmp_path / "executor.jsonl"
        monkeypatch.setattr(exec_const, "EXECUTOR_LOG", tmp_log)
        exec_log_event("dispatched", task_id="t_test", run_id=1, duration_ms=5.0)
        lines = tmp_log.read_text().strip().split("\n")
        rec = json.loads(lines[-1])
        assert "pid" in rec, f"pid field missing from record: {rec}"
        assert rec["pid"] == os.getpid()
