"""Tests for E7: tick duration_ms + warn if >60000.

E7: tick 事件加 duration_ms（已有）；> 60000 记 warn。

Uses tmp_path to isolate from the real executor log file.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

from talos.executor import constants as exec_constants
from talos.executor.constants import log_event


class TestTickDurationWarn:
    """E7: tick events have duration_ms; >60000 logs a warn."""

    def test_tick_has_duration_ms(self, tmp_path, monkeypatch):
        """tick event already has duration_ms field — verify it's present."""
        # Redirect EXECUTOR_LOG to a temp file to avoid clobbering the real log
        tmp_log = tmp_path / "executor.jsonl"
        monkeypatch.setattr(exec_constants, "EXECUTOR_LOG", tmp_log)
        log_event("tick", duration_ms=42.0, extra={"ready": 0, "spawned": 0})
        # Read the last line of executor.jsonl
        lines = tmp_log.read_text().strip().split("\n")
        last = json.loads(lines[-1])
        assert last["kind"] == "tick"
        assert "duration_ms" in last

    def test_tick_over_60s_logs_warn(self, tmp_path, monkeypatch):
        """When tick duration_ms > 60000, a warn event should be logged."""
        tmp_log = tmp_path / "executor.jsonl"
        monkeypatch.setattr(exec_constants, "EXECUTOR_LOG", tmp_log)
        from talos.executor.loop import _check_tick_slow
        _check_tick_slow(65000.0)
        lines = tmp_log.read_text().strip().split("\n")
        last = json.loads(lines[-1])
        assert last["kind"] == "warn"
        assert "tick_slow" in last.get("msg", "") or "65000" in last.get("msg", "")

    def test_tick_under_60s_no_warn(self, tmp_path, monkeypatch):
        """When tick duration_ms <= 60000, no warn event should be logged."""
        tmp_log = tmp_path / "executor.jsonl"
        # Pre-write a tick event so the file has content
        monkeypatch.setattr(exec_constants, "EXECUTOR_LOG", tmp_log)
        log_event("tick", duration_ms=1000.0, extra={"ready": 0, "spawned": 0})
        before_count = len(tmp_log.read_text().strip().split("\n"))
        from talos.executor.loop import _check_tick_slow
        _check_tick_slow(30000.0)
        after_count = len(tmp_log.read_text().strip().split("\n"))
        # No new warn event should have been added
        assert after_count == before_count, "no warn should be logged for tick < 60s"
