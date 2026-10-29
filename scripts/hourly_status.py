#!/usr/bin/env python3
"""Hourly status collector for Talos runtime.

Produces a single-line JSON snapshot with:
- ts: actual collection time (ISO 8601)
- hour_start / hour_end: the 1-hour window this snapshot covers
- scheduler_pid / executor_pid: PIDs from launchctl
- scheduler_tick_count: number of scheduler ticks in this hour
- executor_tick_count: number of executor ticks in this hour
- error_count_new: errors that appeared in this hour (not cumulative)
- token_renewal_failed_new: token renewal failures in this hour (not cumulative)
- ready_tasks: tasks currently in 'ready' status
- running_tasks: tasks currently in 'running' status
- blocked_tasks: tasks currently in 'blocked' status
- active_containers: from latest executor tick

Usage:
  python3 scripts/hourly_status.py [--jsonl /path/to/output.jsonl]

Reads from:
  ~/.hermes/talos/scheduler.jsonl
  ~/.hermes/talos/executor.jsonl
  ~/.hermes/kanban/kanban.db (read-only)
  launchctl list
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

TALOS_HOME = Path(os.environ.get("TALOS_HOME", str(Path.home() / ".hermes" / "talos")))
KANBAN_DB = Path(os.environ.get("HERMES_KANBAN_DB", str(Path.home() / ".hermes" / "kanban" / "kanban.db")))
SCHEDULER_LOG = TALOS_HOME / "scheduler.jsonl"
EXECUTOR_LOG = TALOS_HOME / "executor.jsonl"
DEFAULT_OUTPUT = TALOS_HOME / "hourly_status.jsonl"


def _now_ts():
    return int(time.time())


def _hour_bounds(ts):
    """Return (hour_start_ts, hour_end_ts) for the hour containing ts."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    hour_start = dt.replace(minute=0, second=0, microsecond=0)
    hour_end = hour_start + timedelta(hours=1)
    return int(hour_start.timestamp()), int(hour_end.timestamp())


def _count_events_in_hour(log_path, kind_filter, hour_start, hour_end):
    """Count events matching kind_filter in [hour_start, hour_end)."""
    if not log_path.exists():
        return 0
    count = 0
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                ts = d.get("ts", 0)
                if ts < hour_start or ts >= hour_end:
                    continue
                if kind_filter(d):
                    count += 1
            except (json.JSONDecodeError, KeyError):
                continue
    return count


def _latest_executor_tick():
    """Get the latest executor tick event."""
    if not EXECUTOR_LOG.exists():
        return None
    latest = None
    with open(EXECUTOR_LOG, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                if d.get("kind") == "tick":
                    latest = d
            except (json.JSONDecodeError, KeyError):
                continue
    return latest


def _launchctl_pid(label):
    """Get PID for a launchctl label."""
    try:
        r = subprocess.run(
            ["launchctl", "list", label],
            capture_output=True, text=True, timeout=5
        )
        for line in r.stdout.splitlines():
            if "PID" in line:
                parts = line.split()
                if len(parts) >= 2:
                    return parts[-1]
    except Exception:
        pass
    return None


def _count_tasks_by_status():
    """Count tasks by status from kanban DB (read-only)."""
    if not KANBAN_DB.exists():
        return {}
    conn = sqlite3.connect(str(KANBAN_DB))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status"
        ).fetchall()
        return {r["status"]: r["cnt"] for r in rows}
    finally:
        conn.close()


def collect():
    """Collect one status snapshot."""
    ts = _now_ts()
    hour_start, hour_end = _hour_bounds(ts)
    now_str = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8))).strftime(
        "%Y-%m-%d %H:%M:%S CST"
    )

    # Count errors in this hour (executor + scheduler)
    executor_errors = _count_events_in_hour(
        EXECUTOR_LOG,
        lambda d: d.get("kind") == "error",
        hour_start, hour_end
    )
    scheduler_errors = _count_events_in_hour(
        SCHEDULER_LOG,
        lambda d: d.get("kind") == "error",
        hour_start, hour_end
    )

    # Count token renewal failures in this hour
    token_failures = _count_events_in_hour(
        EXECUTOR_LOG,
        lambda d: "token" in d.get("msg", "").lower() and "fail" in d.get("msg", "").lower(),
        hour_start, hour_end
    ) + _count_events_in_hour(
        SCHEDULER_LOG,
        lambda d: "token" in d.get("msg", "").lower() and "fail" in d.get("msg", "").lower(),
        hour_start, hour_end
    )

    # Tick counts
    scheduler_ticks = _count_events_in_hour(
        SCHEDULER_LOG,
        lambda d: d.get("kind") == "tick",
        hour_start, hour_end
    )
    executor_ticks = _count_events_in_hour(
        EXECUTOR_LOG,
        lambda d: d.get("kind") == "tick",
        hour_start, hour_end
    )

    # Latest executor tick info
    latest_tick = _latest_executor_tick()
    active_containers = None
    if latest_tick:
        extra = latest_tick.get("extra", {})
        active_containers = extra.get("active_containers")

    # Task counts
    status_counts = _count_tasks_by_status()

    # PIDs
    scheduler_pid = _launchctl_pid("com.talos.scheduler")
    executor_pid = _launchctl_pid("com.talos.executor")

    snapshot = {
        "ts": now_str,
        "hour_start": datetime.fromtimestamp(hour_start, tz=timezone(timedelta(hours=8))).strftime("%H:00"),
        "hour_end": datetime.fromtimestamp(hour_end, tz=timezone(timedelta(hours=8))).strftime("%H:00"),
        "scheduler_pid": scheduler_pid,
        "executor_pid": executor_pid,
        "scheduler_ticks": scheduler_ticks,
        "executor_ticks": executor_ticks,
        "errors_new": executor_errors + scheduler_errors,
        "token_renewal_failed_new": token_failures,
        "ready_tasks": status_counts.get("ready", 0),
        "running_tasks": status_counts.get("running", 0),
        "blocked_tasks": status_counts.get("blocked", 0),
        "done_tasks": status_counts.get("done", 0),
        "active_containers": active_containers,
    }
    return snapshot


def main():
    parser = argparse.ArgumentParser(description="Hourly status collector")
    parser.add_argument("--jsonl", default=str(DEFAULT_OUTPUT),
                        help="Output JSONL file (default: ~/.hermes/talos/hourly_status.jsonl)")
    parser.add_argument("--print", action="store_true",
                        help="Also print to stdout")
    args = parser.parse_args()

    snapshot = collect()
    line = json.dumps(snapshot, ensure_ascii=False)

    output = Path(args.jsonl)
    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "a", encoding="utf-8") as f:
        f.write(line + "\n")

    if args.print:
        print(line)


if __name__ == "__main__":
    main()
