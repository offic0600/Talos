"""Tests for E7: tick duration_ms + warn if >60000.

E7: tick 事件加 duration_ms（已有）；> 60000 记 warn。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

from talos.executor.constants import EXECUTOR_LOG, log_event


class TestTickDurationWarn:
    """E7: tick events have duration_ms; >60000 logs a warn."""

    def test_tick_has_duration_ms(self):
        """tick event already has duration_ms field — verify it's present."""
        # This is already implemented; just verify the field exists in a tick event
        log_event("tick", duration_ms=42.0, extra={"ready": 0, "spawned": 0})
        # Read the last line of executor.jsonl
        lines = EXECUTOR_LOG.read_text().strip().split("\n")
        last = json.loads(lines[-1])
        assert last["kind"] == "tick"
        assert "duration_ms" in last

    def test_tick_over_60s_logs_warn(self):
        """When tick duration_ms > 60000, a warn event should be logged."""
        # We need to verify that the tick function logs a warn when duration > 60s
        # We'll test the _check_tick_slow helper directly
        from talos.executor.loop import _check_tick_slow
        _check_tick_slow(65000.0)
        lines = EXECUTOR_LOG.read_text().strip().split("\n")
        last = json.loads(lines[-1])
        assert last["kind"] == "warn"
        assert "tick_slow" in last.get("msg", "") or "65000" in last.get("msg", "")

    def test_tick_under_60s_no_warn(self):
        """When tick duration_ms <= 60000, no warn event should be logged."""
        from talos.executor.loop import _check_tick_slow
        before_count = len(EXECUTOR_LOG.read_text().strip().split("\n"))
        _check_tick_slow(30000.0)
        after_count = len(EXECUTOR_LOG.read_text().strip().split("\n"))
        # No new warn event should have been added
        assert after_count == before_count, "no warn should be logged for tick < 60s"
