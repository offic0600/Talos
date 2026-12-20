"""Board queries — read-only access to the kanban DB (I2′).

The scheduler only reads from the board; it writes via create_task (公开 API).
This module provides:
  - board_has_tasks(prefix): check if tasks exist for a requirement (I17)
  - get_roster(): build skill roster from SKILL.md frontmatter (§4)
  - get_existing_tasks(platform_id): tasks with matching idempotency_key prefix
  - get_triage_tasks(): tasks in triage status
  - get_blocked_tasks(): scheduler-created blocked tasks
  - requirements_all_done(platform_id): check if all tasks for a requirement are done
  - get_task_comments(task_id): read comments for writeback tracking (I20)
  - get_stagnation_candidates(): tasks in triage/running plus last dwell-reset event
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

import yaml

from talos.scheduler.constants import (
    HOME,
    KANBAN_DB,
    SCHEDULER_AUTHOR,
    log_event,
)


def _connect() -> sqlite3.Connection:
    """Connect to the kanban DB (read-only)."""
    if KANBAN_DB is None:
        raise RuntimeError("KANBAN_DB not configured")
    conn = sqlite3.connect(str(KANBAN_DB))
    conn.row_factory = sqlite3.Row
    return conn


def board_has_tasks(prefix: str) -> bool:
    """Check if the board has any task with idempotency_key starting with prefix.

    Used for I17: if tasks or placeholder exist, don't call model again.
    prefix is typically "<platform_id>#" e.g. "XN3RJ-75756#".
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM tasks WHERE idempotency_key LIKE ? || '%' AND status != 'archived'",
            (prefix,)
        ).fetchone()
        return row["cnt"] > 0
    finally:
        conn.close()


def board_has_real_tasks(platform_id: str) -> bool:
    """Check if the board has non-placeholder tasks (#1+) for a requirement.

    A placeholder has idempotency_key ending in '#0'.
    Uses prefix '<pid>#' (v1.3 R13) so XN3RJ-1 doesn't match XN3RJ-10.
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM tasks "
            "WHERE idempotency_key LIKE ? || '%' "
            "AND idempotency_key NOT LIKE '%#0' "
            "AND status != 'archived'",
            (f"{platform_id}#",)
        ).fetchone()
        return row["cnt"] > 0
    finally:
        conn.close()


def get_placeholder_task(platform_id: str) -> Optional[dict]:
    """Get the active (non-archived) placeholder task #0 for a requirement."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id, title, body, status, idempotency_key, created_at, created_by "
            "FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
            (f"{platform_id}#0",)
        ).fetchone()
        if row:
            return {
                "id": row["id"],
                "title": row["title"],
                "body": row["body"] or "",
                "status": row["status"],
                "idempotency_key": row["idempotency_key"],
                "created_at": row["created_at"],
                "created_by": row["created_by"],
            }
        return None
    finally:
        conn.close()


def get_task(task_id: str) -> Optional[dict]:
    """Read one task by id (read-only).

    Returns id/title/body/status/idempotency_key, or None if absent.
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id, title, body, status, idempotency_key "
            "FROM tasks WHERE id = ?",
            (task_id,)
        ).fetchone()
        if row:
            return {
                "id": row["id"],
                "title": row["title"],
                "body": row["body"] or "",
                "status": row["status"],
                "idempotency_key": row["idempotency_key"] or "",
            }
        return None
    finally:
        conn.close()


def get_roster() -> list[dict]:
    """Build the skill roster from ~/.hermes/skills/*/SKILL.md frontmatter.

    Same source as executor self-check (5). Each entry has:
    name, description, requires, deliverables, verification_source, credentials.
    """
    skills_dir = HOME / "skills"
    if not skills_dir.exists():
        return []

    roster: list[dict] = []
    for skill_dir in sorted(skills_dir.iterdir()):
        if not skill_dir.is_dir():
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue
        try:
            entry = _parse_skill_md(skill_md)
            if entry:
                roster.append(entry)
        except Exception as e:
            log_event("warn", msg=f"roster: failed to parse {skill_dir.name}: {e}")

    return roster


def _parse_skill_md(path: Path) -> Optional[dict]:
    """Parse SKILL.md frontmatter into a roster entry."""
    text = path.read_text(encoding="utf-8")
    # Extract YAML frontmatter
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    frontmatter_text = text[3:end].strip()
    fm = yaml.safe_load(frontmatter_text)
    if not isinstance(fm, dict):
        return None

    name = fm.get("name", path.parent.name)
    description = fm.get("description", "")

    # Parse requires — list of binding names
    requires_raw = fm.get("requires", [])
    if isinstance(requires_raw, list):
        requires = [str(r) for r in requires_raw]
    elif isinstance(requires_raw, str):
        requires = [requires_raw]
    else:
        requires = []

    # Parse deliverables — list of dicts with kind
    deliverables_raw = fm.get("deliverables", [])
    deliverables = []
    if isinstance(deliverables_raw, list):
        for d in deliverables_raw:
            if isinstance(d, dict) and "kind" in d:
                deliverables.append(d["kind"])
            elif isinstance(d, str):
                deliverables.append(d)

    # Parse completion_contract for verification_source
    cc = fm.get("completion_contract", {})
    verification = cc.get("verification", {}) if isinstance(cc, dict) else {}
    verification_source = verification.get("source", "none") if isinstance(verification, dict) else "none"

    # Parse credentials
    creds_raw = fm.get("credentials", [])
    if isinstance(creds_raw, list):
        credentials = [c.get("kind", "") if isinstance(c, dict) else str(c) for c in creds_raw]
    else:
        credentials = []

    # Parse resources for max_runtime_seconds
    resources = fm.get("resources", {}) if isinstance(fm.get("resources"), dict) else {}
    max_runtime = resources.get("max_runtime_seconds")

    return {
        "name": name,
        "description": description,
        "requires": requires,
        "deliverables": deliverables,
        "verification_source": verification_source,
        "credentials": credentials,
        "max_runtime_seconds": max_runtime,
    }


def get_existing_tasks(platform_id: str) -> list[dict]:
    """Get all tasks with idempotency_key prefix matching platform_id (§4).

    Uses prefix '<pid>#' (v1.3 R13) so XN3RJ-1 doesn't match XN3RJ-10.
    Used for existing_tasks in the envelope (judging duplicates).
    """
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, title, status, skills, idempotency_key, assignee "
            "FROM tasks WHERE idempotency_key LIKE ? || '%'",
            (f"{platform_id}#",)
        ).fetchall()
        result = []
        for row in rows:
            result.append({
                "task_id": row["id"],
                "platform_id": platform_id,
                "title": row["title"],
                "status": row["status"],
                "skill": row["skills"] if row["skills"] else "",
                "idempotency_key": row["idempotency_key"] if row["idempotency_key"] else "",
            })
        return result
    finally:
        conn.close()


#: 会重置停滞停留起点的事件类型（见 talos.scheduler.stagnation）。
STAGNATION_EVENT_KINDS = ("status", "blocked", "promoted", "reclaimed", "unblocked")


def get_stagnation_candidates() -> list[dict]:
    """Read-only: tasks in triage/running with their latest dwell-reset event.

    ``last_event_at`` is the newest ``task_events.created_at`` among
    STAGNATION_EVENT_KINDS, or None when the task has no such event.
    """
    conn = _connect()
    try:
        placeholders = ", ".join("?" for _ in STAGNATION_EVENT_KINDS)
        rows = conn.execute(
            "SELECT t.id, t.title, t.status, t.body, t.created_at, t.started_at, "
            "t.idempotency_key, "
            "(SELECT MAX(e.created_at) FROM task_events e "
            f" WHERE e.task_id = t.id AND e.kind IN ({placeholders})) AS last_event_at "
            "FROM tasks t WHERE t.status IN ('triage', 'running')",
            STAGNATION_EVENT_KINDS,
        ).fetchall()
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "status": row["status"],
                "body": row["body"] or "",
                "created_at": row["created_at"],
                "started_at": row["started_at"],
                "idempotency_key": row["idempotency_key"] or "",
                "last_event_at": row["last_event_at"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def get_triage_tasks() -> list[dict]:
    """Get all tasks in triage status (§3.1 — proposed subtasks / block loops)."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, title, body, status, idempotency_key "
            "FROM tasks WHERE status = 'triage'"
        ).fetchall()
        result = []
        for row in rows:
            result.append({
                "id": row["id"],
                "title": row["title"],
                "body": row["body"] or "",
                "status": row["status"],
                "idempotency_key": row["idempotency_key"] or "",
            })
        return result
    finally:
        conn.close()


def get_blocked_tasks() -> list[dict]:
    """Get scheduler-created blocked tasks (§3.1 — writeback handling)."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, title, body, status, idempotency_key "
            "FROM tasks WHERE status = 'blocked' AND created_by = ? "
            "AND idempotency_key NOT LIKE '%#0'",
            (SCHEDULER_AUTHOR,)
        ).fetchall()
        result = []
        for row in rows:
            result.append({
                "id": row["id"],
                "title": row["title"],
                "body": row["body"] or "",
                "status": row["status"],
                "idempotency_key": row["idempotency_key"] or "",
            })
        return result
    finally:
        conn.close()


def requirements_all_done(platform_id: str) -> bool:
    """Check if all tasks for a requirement are done (§3.1 writeback delivered).

    Excludes #0 placeholder tasks (NOT LIKE '%#0') and archived tasks.
    Uses prefix '<pid>#' (v1.3 R13) so XN3RJ-1 doesn't match XN3RJ-10.
    Archived proposals (e.g. XN3RJ-PROP#prop1) should not block delivered writeback.
    """
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT status FROM tasks WHERE idempotency_key LIKE ? || '%' "
            "AND idempotency_key NOT LIKE '%#0' "
            "AND status != 'archived'",
            (f"{platform_id}#",)
        ).fetchall()
        if not rows:
            return False
        return all(row["status"] == "done" for row in rows)
    finally:
        conn.close()


def get_task_comments(task_id: str) -> list[str]:
    """Read comments on a task (for writeback tracking, I20)."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? ORDER BY created_at",
            (task_id,)
        ).fetchall()
        return [row["body"] for row in rows]
    except sqlite3.OperationalError:
        # task_comments table may not exist in test DB
        return []
    finally:
        conn.close()


def has_writeback_marker(task_id: str, kind: str, key: str) -> bool:
    """Check if a writeback has already been recorded (I20).

    Looks for comment: [调度器] 已回写 <kind> <key>
    """
    comments = get_task_comments(task_id)
    marker = f"[调度器] 已回写 {kind} {key}"
    return any(marker in c for c in comments)


def is_block_loop(task: dict) -> bool:
    """Check if a triage task is a block loop (§3.6).

    A block loop is detected when a task enters triage due to repeated
    blocking (second time same reason → kernel moves to triage).
    """
    # Check if body or idempotency_key indicates block loop
    body = task.get("body", "")
    # If the task was previously blocked and has block_loop_detected events
    # For now, check if it has block_loop in its history
    # This is a heuristic — the kernel sets block_loop_detected as an event
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND kind = 'block_loop_detected'",
            (task["id"],)
        ).fetchall()
        return len(rows) > 0
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def is_proposal(task: dict) -> bool:
    """Check if a triage task is an instance-proposed subtask (§3.7).

    Proposal tasks have proposal_of in their binding block.
    """
    body = task.get("body", "")
    return "proposal_of:" in body


def get_latest_fingerprint(task_id: str) -> Optional[str]:
    """Read the latest fingerprint comment from a placeholder task (v1.4 §3.3 R17).

    Looks for comments matching "[调度器] 需求指纹 <hex>".
    Returns the hex digest of the most recent one, or None if no fingerprint
    comment exists.
    """
    comments = get_task_comments(task_id)
    prefix = "[调度器] 需求指纹 "
    for c in reversed(comments):  # most recent first
        if c.startswith(prefix):
            return c[len(prefix):].strip()
    return None


# ── 重做轮次（第 4 阶段） ──────────────────────────────────────────────────
# 幂等键后缀 → 轮次：裸数字 #1/#2 → 首轮 0；#rN、#rN-K → 第 N 轮；
# #p<task_id> 为提案任务，始终归当前轮；#0 为人工占位，不参与轮次。

_ROUND_KEY_RE = re.compile(r"^r(\d+)(?:-(\d+))?$")


def _round_suffix(idempotency_key: str, platform_id: str) -> str:
    """取幂等键去掉 '<platform_id>#' 前缀后的后缀；无法归属时返回空串。"""
    key = idempotency_key or ""
    if not key:
        return ""
    prefix = f"{platform_id}#" if platform_id else ""
    if prefix and key.startswith(prefix):
        return key[len(prefix):]
    if key.startswith("#"):
        # 也接受直接传后缀（如 "#r1"），便于纯函数单测与复用。
        return key[1:]
    return ""


def _is_proposal_suffix(suffix: str) -> bool:
    """提案任务后缀：p 开头且后面有任务号。"""
    return suffix.startswith("p") and len(suffix) > 1


def get_round_tasks(platform_id: str) -> list[dict]:
    """返回该需求下非归档、非 #0 的任务，含最新一次运行的摘要。

    摘要用于重做时把上一轮交付物交给模型；读取失败（旧测试库缺
    task_runs 表）时按空摘要处理，不影响任务本身的读取。
    """
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, title, status, idempotency_key, created_at "
            "FROM tasks WHERE idempotency_key LIKE ? || '%' "
            "AND idempotency_key NOT LIKE '%#0' AND status != 'archived' "
            "ORDER BY idempotency_key, id",
            (f"{platform_id}#",)
        ).fetchall()
        result = []
        for row in rows:
            item = {
                "id": row["id"],
                "title": row["title"],
                "status": row["status"],
                "idempotency_key": row["idempotency_key"] or "",
                "created_at": row["created_at"],
                "last_summary": "",
            }
            try:
                run = conn.execute(
                    "SELECT summary FROM task_runs WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (row["id"],)
                ).fetchone()
                if run and run["summary"]:
                    item["last_summary"] = run["summary"]
            except sqlite3.OperationalError:
                pass
            result.append(item)
        return result
    finally:
        conn.close()


def parse_round_key(idempotency_key: str, platform_id: str) -> Optional[int]:
    """解析轮次：#1..#n → 0；#rN、#rN-K → N；#p... / #0 / 无法解析 → None。"""
    suffix = _round_suffix(idempotency_key, platform_id)
    if not suffix:
        return None
    if suffix.isdigit():
        # 首轮任务 #1..#n 归第 0 轮；#0 是人工占位，不参与轮次。
        return 0 if int(suffix) > 0 else None
    match = _ROUND_KEY_RE.match(suffix)
    if not match:
        return None
    return int(match.group(1))


def current_round_number(tasks: list[dict], platform_id: str) -> int:
    """非提案任务里解析出的最大轮次；没有 #rN 时为 0。"""
    rounds: list[int] = []
    for task in tasks:
        suffix = _round_suffix(task.get("idempotency_key", ""), platform_id)
        if _is_proposal_suffix(suffix):
            continue
        rnd = parse_round_key(task.get("idempotency_key", ""), platform_id)
        if rnd is not None:
            rounds.append(rnd)
    return max(rounds) if rounds else 0


def current_round_tasks(tasks: list[dict], platform_id: str) -> list[dict]:
    """当前轮任务 + 所有 #p 提案任务；排除归档任务与 #0。"""
    rnd = current_round_number(tasks, platform_id)
    result: list[dict] = []
    for task in tasks:
        if task.get("status") == "archived":
            continue
        suffix = _round_suffix(task.get("idempotency_key", ""), platform_id)
        if not suffix or suffix == "0":
            continue
        if _is_proposal_suffix(suffix):
            result.append(task)
            continue
        if parse_round_key(task.get("idempotency_key", ""), platform_id) == rnd:
            result.append(task)
    return result


def delivery_anchor(tasks: list[dict]) -> Optional[dict]:
    """当前轮任务里幂等键字典序最小者；同键取任务 id 最小者。

    锚点必须稳定：交付后再产生提案任务也不能换锚点，否则会重复交付评论。
    """
    if not tasks:
        return None
    return min(
        tasks,
        key=lambda t: (t.get("idempotency_key") or "", t.get("id") or ""),
    )


def get_latest_block_event_id(task_id: str) -> Optional[int]:
    """Get the latest block event id from task_events (v1.3 §3.6).

    Returns the task_events.id of the most recent 'blocked' or
    'block_loop_detected' event (kernel uses 'block_loop_detected' when
    a task is blocked twice for the same reason and moves to triage).
    Returns None if no block event exists.
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id FROM task_events WHERE task_id = ? "
            "AND kind IN ('blocked', 'block_loop_detected') "
            "ORDER BY id DESC LIMIT 1",
            (task_id,)
        ).fetchone()
        return row["id"] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
