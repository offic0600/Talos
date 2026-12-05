"""Scheduler entry point and self-check (设计 §7.1).

Self-check items:
  1. Kanban DB path (hard fail)
  2. Roster non-empty (hard fail)
  3. Model config available (hard fail)
  4. Flow reachable (warn)
  5. Team key exists (warn — a hard fail + launchd KeepAlive restart-loops and
     hammers the Flow API; runtime Flow degradation already covers this case)
  6. Deploy script sha256 matches repo (warn)
"""
from __future__ import annotations

import os
import sys
import time

from talos.scheduler.constants import (
    FLOW_MCP_URL,
    FLOW_TEAM,
    KANBAN_DB,
    MODEL,
    MODEL_BASE_URL,
    SCHEDULER_LOG,
    SCHEDULER_TICK,
    TALOS_HOME,
    log_event,
)


def acquire_scheduler_lock(lock_path: "Path | None" = None) -> int | None:
    """Acquire exclusive flock on .scheduler.lock (design v1.4 §6).

    Uses ``fcntl.flock(LOCK_EX|LOCK_NB)`` — non-blocking.
    Returns the fd on success (keep it open to hold the lock).
    Returns None if the lock is already held by another process.
    """
    import fcntl
    from pathlib import Path

    if lock_path is None:
        lock_path = TALOS_HOME / ".scheduler.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        # Lock held by another process
        return None


def self_check() -> bool:
    """Run startup self-checks. Returns True if all hard checks pass."""
    ok = True

    # 1. Kanban DB path
    if KANBAN_DB is None or not KANBAN_DB.exists():
        print(f"[talos-scheduler] self-check (1/5) kanban DB: FAIL — {KANBAN_DB}")
        ok = False
    else:
        print(f"[talos-scheduler] self-check (1/5) kanban DB: OK")

    # 2. Roster non-empty
    try:
        from talos.scheduler.board import get_roster
        roster = get_roster()
        if not roster:
            print("[talos-scheduler] self-check (2/5) roster: FAIL — no skills found")
            ok = False
        else:
            names = [r["name"] for r in roster]
            print(f"[talos-scheduler] self-check (2/5) roster: OK ({len(roster)} skills: {names})")
    except Exception as e:
        print(f"[talos-scheduler] self-check (2/5) roster: FAIL — {e}")
        ok = False

    # 3. Model config
    from talos.scheduler.constants import SCHEDULER_MODEL
    model = SCHEDULER_MODEL or MODEL
    if not model or not MODEL_BASE_URL:
        print(f"[talos-scheduler] self-check (3/5) model config: FAIL — model={model}, base_url={MODEL_BASE_URL}")
        ok = False
    else:
        print(f"[talos-scheduler] self-check (3/5) model config: OK (model={model})")

    # 4. Flow reachable (warn only)
    try:
        from talos.scheduler.flow import SchedulerFlowClient
        client = SchedulerFlowClient()
        import asyncio
        asyncio.run(client._call_tool("list_teams", {"limit": 1}))
        print(f"[talos-scheduler] self-check (4/5) Flow reachable: OK")
    except Exception as e:
        print(f"[talos-scheduler] self-check (4/5) Flow reachable: WARN — {e}")

    # 5. Team key exists
    if not FLOW_TEAM:
        print("[talos-scheduler] self-check (5/5) team key: FAIL — TALOS_FLOW_TEAM not set")
        ok = False
    else:
        try:
            from talos.scheduler.flow import SchedulerFlowClient
            client = SchedulerFlowClient()
            import asyncio
            result = asyncio.run(client._call_tool("list_teams", {"limit": 50}))
            # Parse teams
            from talos.flow.client import FlowClient
            teams = FlowClient._parse_issues_result(result)
            matching = [t for t in teams if t.get("identifier") == FLOW_TEAM or t.get("key") == FLOW_TEAM]
            if len(matching) == 1:
                print(f"[talos-scheduler] self-check (5/5) team key: OK ({FLOW_TEAM})")
            elif len(matching) == 0:
                # WARN, not FAIL: exiting here + KeepAlive restart-loops (2026-12-04:
                # 75+ restarts in 19 min, ~20 production API calls/min). A wrong team
                # is already handled at runtime by the Flow degradation path
                # (skip + failure counter + single alert), so the loop keeps running.
                print(f"[talos-scheduler] self-check (5/5) team key: WARN — team {FLOW_TEAM} not found")
            else:
                print(f"[talos-scheduler] self-check (5/5) team key: WARN — multiple matches for {FLOW_TEAM}")
        except Exception as e:
            print(f"[talos-scheduler] self-check (5/5) team key: WARN — cannot verify (Flow unreachable): {e}")

    # 6. Deploy script sha256 matches repo (warn only)
    import hashlib
    from pathlib import Path
    deployed = TALOS_HOME / "run-scheduler.sh"
    repo_script = Path(os.environ.get("TALOS_REPO_DIR", str(Path(__file__).resolve().parent.parent.parent))) / "deploy" / "run-scheduler.sh"
    try:
        if deployed.exists() and repo_script.exists():
            d_sha = hashlib.sha256(deployed.read_bytes()).hexdigest()
            r_sha = hashlib.sha256(repo_script.read_bytes()).hexdigest()
            if d_sha == r_sha:
                print(f"[talos-scheduler] self-check (6/6) deploy script sha256: OK (match)")
            else:
                print(f"[talos-scheduler] self-check (6/6) deploy script sha256: WARN — deployed ({d_sha[:8]}) differs from repo ({r_sha[:8]})")
        else:
            print(f"[talos-scheduler] self-check (6/6) deploy script sha256: WARN — script not found")
    except Exception as e:
        print(f"[talos-scheduler] self-check (6/6) deploy script sha256: WARN — {e}")

    return ok


def run() -> None:
    """Main scheduler loop."""
    import argparse
    parser = argparse.ArgumentParser(description="Talos scheduler")
    parser.add_argument("--once", action="store_true", help="Run one tick then exit")
    args = parser.parse_args()

    log_event("self_check", result="start")

    # v1.4 §6: Single-instance lock — hard fail if held by another process
    _scheduler_lock_fd = acquire_scheduler_lock()
    if _scheduler_lock_fd is None:
        lock_path = TALOS_HOME / ".scheduler.lock"
        print(
            f"[talos-scheduler] self-check: FAIL — "
            f"scheduler lock {lock_path} is held by another process"
        )
        log_event("self_check", result="fail", reason="lock_held")
        sys.exit(1)

    if not self_check():
        log_event("self_check", result="fail")
        print("[talos-scheduler] self-check FAILED, exiting")
        sys.exit(1)

    log_event("self_check", result="ok")
    print(f"[talos-scheduler] self-check OK, starting loop (tick={SCHEDULER_TICK}s)")

    from talos.scheduler.loop import tick
    from talos.scheduler.flow import SchedulerFlowClient

    if args.once:
        print("[talos-scheduler] --once: running single tick")
        client = SchedulerFlowClient()
        try:
            tick(client)
        except Exception as e:
            log_event("error", msg=f"tick crashed: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)
        print("[talos-scheduler] --once: tick complete, exiting")
        return

    client = SchedulerFlowClient()

    while True:
        try:
            tick(client)
        except KeyboardInterrupt:
            print("[talos-scheduler] interrupted, exiting")
            break
        except Exception as e:
            log_event("error", msg=f"tick crashed: {e}")
            import traceback
            traceback.print_exc()

        time.sleep(SCHEDULER_TICK)


if __name__ == "__main__":
    run()
