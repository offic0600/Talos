"""Scheduler constants and event logging.

Separate from executor constants — scheduler has its own log file
and its own set of tunables (§7.3, §9).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Optional

# ── Paths ────────────────────────────────────────────────────────────────

HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))

TALOS_HOME = Path(os.environ.get("TALOS_HOME", HOME / "talos"))

#: Scheduler event log (§9): JSONL with one line per lifecycle event.
SCHEDULER_LOG = TALOS_HOME / "scheduler.jsonl"

#: Decision audit trail (§9): full decision JSON per requirement.
DECISIONS_DIR = TALOS_HOME / "scheduler" / "decisions"

#: Orchestrator prompt file.
PROMPT_PATH = Path(__file__).parent / "prompts" / "orchestrator.md"

# ── Flow MCP ─────────────────────────────────────────────────────────────

FLOW_MCP_URL = os.environ.get(
    "TALOS_FLOW_MCP_URL", "https://aidp.haier.net/mcp"
)

FLOW_TEAM = os.environ.get("TALOS_FLOW_TEAM", "")

#: Whether to write state changes to Flow (§5).
#: 2026-12-07 默认改为 true：历史 §8 状态写入问题已不存在（实测
#: save_issue 直接接受 identifier），且用户要求事项状态随生命周期流转
#: （规划→进行中，交付→待验收）。设 TALOS_FLOW_STATE_WRITE=false 可关闭。
FLOW_STATE_WRITE = os.environ.get("TALOS_FLOW_STATE_WRITE", "true").lower() in (
    "true", "1", "yes",
)

# ── Model ────────────────────────────────────────────────────────────────

SCHEDULER_MODEL = os.environ.get("TALOS_SCHEDULER_MODEL", "")
MODEL = os.environ.get("TALOS_MODEL", "")
MODEL_BASE_URL = os.environ.get("TALOS_MODEL_BASE_URL", "")
MODEL_KEY_ENV = os.environ.get("TALOS_MODEL_KEY_ENV", "API_SERVER_KEY")

# ── Tick ─────────────────────────────────────────────────────────────────

SCHEDULER_TICK = float(os.environ.get("TALOS_SCHEDULER_TICK", "30"))

#: Max tasks per decision (V10).
MAX_TASKS_PER_DECISION = int(os.environ.get("TALOS_MAX_TASKS", "8"))

#: Model call timeout (seconds).
MODEL_TIMEOUT = 120

# ── Kanban ───────────────────────────────────────────────────────────────

def _resolve_kanban_db() -> Path:
    raw = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if not raw:
        raise RuntimeError("HERMES_KANBAN_DB is not set")
    return Path(raw)

KANBAN_DB: Optional[Path] = None
try:
    KANBAN_DB = _resolve_kanban_db()
except RuntimeError:
    pass

#: Scheduler author tag for kanban comments.
SCHEDULER_AUTHOR = "talos-scheduler"

#: Writeback alert timeout in seconds (§5, v1.1 — was WRITEBACK_ALERT_THRESHOLD).
WRITEBACK_ALERT_TIMEOUT_SECONDS = 300


# ── Event log ────────────────────────────────────────────────────────────

def log_event(
    kind: str,
    *,
    duration_ms: Optional[float] = None,
    **extra: Any,
) -> None:
    """Append one JSONL line to scheduler.jsonl (§9)."""
    record: dict[str, Any] = {
        "ts": time.time(),
        "kind": kind,
        "pid": os.getpid(),
    }
    if duration_ms is not None:
        record["duration_ms"] = round(duration_ms, 1)
    record.update(extra)

    SCHEDULER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(SCHEDULER_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
