"""Test hourly_status.py collect() produces correct snapshot.

Verifies:
- Output has required fields
- ts is a string (actual collection time)
- error/token counts are per-hour, not cumulative
"""
import json
import os
import sys
import pathlib
import tempfile
import time

# Add repo root to path
_repo_root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_repo_root))
sys.path.insert(0, str(_repo_root / "scripts"))


def test_collect_returns_required_fields():
    """collect() must return a dict with all required fields."""
    from hourly_status import collect
    snapshot = collect()
    required = [
        "ts", "hour_start", "hour_end",
        "scheduler_pid", "executor_pid",
        "scheduler_ticks", "executor_ticks",
        "errors_new", "token_renewal_failed_new",
        "ready_tasks", "running_tasks", "blocked_tasks",
        "active_containers",
    ]
    for field in required:
        assert field in snapshot, f"Missing field: {field}"


def test_ts_is_string():
    """ts must be a human-readable string, not a raw timestamp."""
    from hourly_status import collect
    snapshot = collect()
    assert isinstance(snapshot["ts"], str)
    assert "CST" in snapshot["ts"] or "UTC" in snapshot["ts"]


def test_error_counts_are_per_hour():
    """errors_new counts only events in the current hour, not cumulative."""
    from hourly_status import collect, _count_events_in_hour
    import hourly_status

    # Create a temp log file with events from different hours
    now = int(time.time())
    one_hour_ago = now - 3600
    two_hours_ago = now - 7200

    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        # Event from 2 hours ago
        f.write(json.dumps({"ts": two_hours_ago, "kind": "error", "msg": "old"}) + "\n")
        # Event from 1 hour ago
        f.write(json.dumps({"ts": one_hour_ago, "kind": "error", "msg": "mid"}) + "\n")
        # Event from now
        f.write(json.dumps({"ts": now, "kind": "error", "msg": "recent"}) + "\n")
        temp_path = f.name

    try:
        from pathlib import Path
        log_path = Path(temp_path)
        # Count events in current hour
        from hourly_status import _hour_bounds
        hs, he = _hour_bounds(now)
        count = _count_events_in_hour(log_path, lambda d: d.get("kind") == "error", hs, he)
        # Should only count events in the current hour
        # one_hour_ago might be in the same hour or previous hour depending on timing
        # two_hours_ago is definitely in a previous hour
        assert count <= 2, f"Expected at most 2 events in current hour, got {count}"
        assert count >= 1, f"Expected at least 1 event in current hour, got {count}"
    finally:
        os.unlink(temp_path)
