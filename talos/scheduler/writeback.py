"""Platform writeback (设计 §5).

Writes comments and labels to Flow issues. State changes are gated by
TALOS_FLOW_STATE_WRITE (default false, §8 Flow status bug).

Writeback tracking (I20): success is recorded as a kanban comment on the
corresponding task. If the marker is absent, the next tick retries.

I19 retry (v1.2): Before writing to Flow, a "pending writeback" comment is
written to the kanban task containing the full Flow comment text. If the
Flow write fails, the next tick reads this pending comment and replays the
exact same text — no reconstruction from task body.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from talos.scheduler.constants import (
    FLOW_STATE_WRITE,
    SCHEDULER_AUTHOR,
    log_event,
)
from talos.scheduler.flow import SchedulerFlowClient
from talos.scheduler.board import has_writeback_marker, get_task_comments
from talos.executor.constants import normalize_git_web_url


# Label name for human intervention (§5)
HUMAN_LABEL = "需人工介入"


# ── Pending writeback markers (I19 v1.2) ──────────────────────────────────
# Before writing to Flow, we record the full comment text as a kanban comment:
#   [调度器] 待回写 <kind> <platform_id>: <full text>
# On success, we write:
#   [调度器] 已回写 <kind> <platform_id>
# On replay, we read the pending comment to get the exact original text.


def _record_pending_writeback(task_id: str, kind: str, key: str, body: str) -> None:
    """Record pending writeback with full comment text (I19 v1.2)."""
    from hermes_cli.kanban_db import add_comment
    import sqlite3
    from talos.scheduler.constants import KANBAN_DB

    marker = f"[调度器] 待回写 {kind} {key}: {body}"
    try:
        if KANBAN_DB is None:
            raise RuntimeError("KANBAN_DB not configured")
        conn = sqlite3.connect(str(KANBAN_DB))
        conn.row_factory = sqlite3.Row
        try:
            add_comment(conn, task_id, SCHEDULER_AUTHOR, marker)
        finally:
            conn.close()
    except Exception as e:
        log_event("error", msg=f"failed to record pending writeback: {e}")


def _get_pending_writeback(task_id: str, kind: str, key: str) -> Optional[str]:
    """Read the pending writeback comment and extract the full text.

    Returns the original Flow comment text, or None if no pending comment exists.
    """
    comments = get_task_comments(task_id)
    prefix = f"[调度器] 待回写 {kind} {key}: "
    for c in comments:
        if c.startswith(prefix):
            return c[len(prefix):]
    return None


def _get_all_pending_writebacks(task_id: str, kind: str) -> list[tuple[str, str]]:
    """Find all pending writebacks for a kind on a task (v1.3 §5).

    For blocked kind, key is event_id (varies per block event), so we can't
    search by a single key. This scans all comments and extracts every
    (key, text) pair that has a pending marker but no matching done marker.

    Returns list of (key, full_text) tuples.
    """
    comments = get_task_comments(task_id)
    prefix = f"[调度器] 待回写 {kind} "
    done_marker_prefix = f"[调度器] 已回写 {kind} "

    done_keys = set()
    for c in comments:
        if c.startswith(done_marker_prefix):
            # Extract key (everything after prefix, no trailing colon/text)
            key_part = c[len(done_marker_prefix):].strip()
            done_keys.add(key_part)

    results = []
    for c in comments:
        if c.startswith(prefix):
            # Format: [调度器] 待回写 <kind> <key>: <text>
            rest = c[len(prefix):]
            # Split on first ": " to separate key from text
            if ": " in rest:
                key, text = rest.split(": ", 1)
            else:
                key = rest
                text = ""
            if key not in done_keys:
                results.append((key, text))
    return results


def _comment_exists_on_flow(
    client: SchedulerFlowClient,
    platform_id: str,
    body: str,
) -> bool:
    """判断远端是否已有正文完全相同的评论（回写去重）。

    读取失败时返回 False：不能因为查不到就把一条从未写成功的评论
    当成已写，阻断正常回写。失败本身记一条 warn，带
    ``remote_check_failed=True``，便于审计。
    """
    try:
        comments = client.list_comments_sync(platform_id)
    except Exception as e:
        log_event(
            "warn",
            msg=f"remote comment check failed for {platform_id}: {e}",
            platform_id=platform_id,
            remote_check_failed=True,
        )
        return False
    for comment in comments:
        if isinstance(comment, dict) and comment.get("body") == body:
            return True
    return False


def _recover_existing_writeback(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    kind: str,
    key: str,
    body: str,
) -> bool:
    """重试路径：远端已有同文时直接记为已回写，不再重复发送。

    只有本地存在「待回写」标记（说明此前尝试过）时才查远端。
    返回 True 表示已恢复完成，调用方应立即返回 True。
    """
    if _get_pending_writeback(task_id, kind, key) is None:
        return False
    if not _comment_exists_on_flow(client, platform_id, body):
        return False
    _record_writeback(task_id, kind, key)
    log_event(
        "writeback_ok",
        writeback_kind=kind,
        platform_id=platform_id,
        recovered=True,
    )
    return True


def _ensure_human_label(client: SchedulerFlowClient, platform_id: str) -> None:
    """合并语义加「需人工介入」标签；标签不存在时先创建再重试。"""
    try:
        client.add_issue_label_sync(platform_id, HUMAN_LABEL)
    except RuntimeError:
        # Label might not exist — try creating it first
        try:
            client.create_issue_label_sync(HUMAN_LABEL)
            client.add_issue_label_sync(platform_id, HUMAN_LABEL)
        except RuntimeError as le:
            log_event("warn", msg=f"label creation failed: {le}")


def replay_comment(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    kind: str,
    key: str,
    body: str,
) -> bool:
    """重放一条「待回写」评论（I19），远端已有同文时不再发送。

    返回 True 表示已回写（含远端核对恢复），False 表示发送失败。
    """
    extra = {"event_id": key} if kind == "blocked" else {}
    if _comment_exists_on_flow(client, platform_id, body):
        _record_writeback(task_id, kind, key)
        log_event("writeback_ok", writeback_kind=kind, platform_id=platform_id,
                  recovered=True, replay=True, **extra)
        return True
    try:
        client.save_comment_sync(platform_id, body)
    except Exception as e:
        log_event("writeback_failed", writeback_kind=kind, platform_id=platform_id,
                  error=str(e), replay=True, **extra)
        return False
    _record_writeback(task_id, kind, key)
    log_event("writeback_ok", writeback_kind=kind, platform_id=platform_id,
              replay=True, **extra)
    return True


def writeback_planned(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    tasks: list[dict],
    reason: str,
    key: Optional[str] = None,
) -> bool:
    """Write planned comment to Flow (§5).

    key: 回写去重键，默认 platform_id。重做轮传 '<pid>#r<N>'，让每一轮
    都有独立的「已规划」标记与状态写入，不会被首轮标记吞掉。

    Returns True on success, False on failure (will retry next tick).
    """
    wb_key = key if key is not None else platform_id
    if has_writeback_marker(task_id, "planned", wb_key):
        return True  # Already done

    titles = "; ".join(f"{t.get('title', '')} ({t.get('task_id', '')})" for t in tasks)
    body = f"[Talos] 已规划 {len(tasks)} 个任务：{titles}；理由：{reason}"

    # 重试路径：上次已写入但回执丢失时，远端核对后直接记完成
    if _recover_existing_writeback(client, platform_id, task_id, "planned", wb_key, body):
        if FLOW_STATE_WRITE:
            _try_state_write(client, platform_id, "进行中")
        return True

    # I19: record pending writeback with full text before attempting Flow
    _record_pending_writeback(task_id, "planned", wb_key, body)

    try:
        client.save_comment_sync(platform_id, body)
        _record_writeback(task_id, "planned", wb_key)
        if FLOW_STATE_WRITE:
            _try_state_write(client, platform_id, "进行中")
        log_event("writeback_ok", writeback_kind="planned", platform_id=platform_id)
        return True
    except Exception as e:
        # 写入抛异常但远端已有同文（上游已落库、回执丢失）→ 视为成功
        if _comment_exists_on_flow(client, platform_id, body):
            _record_writeback(task_id, "planned", wb_key)
            if FLOW_STATE_WRITE:
                _try_state_write(client, platform_id, "进行中")
            log_event("writeback_ok", writeback_kind="planned",
                      platform_id=platform_id, recovered=True)
            return True
        log_event("writeback_failed", writeback_kind="planned", platform_id=platform_id, error=str(e))
        return False


def writeback_needs_human(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    summary: str = "",
    needed: str = "",
    raw_body: Optional[str] = None,
    key: Optional[str] = None,
) -> bool:
    """Write needs_human comment + label to Flow (§5).

    If raw_body is provided, use it verbatim as the Flow comment instead of
    building the default "[Talos] 需人工介入：{summary}；需要：{needed}" format.
    This is used by S7 fallback (v1.2 §5) where the comment text is fixed.

    key: writeback dedup key (v1.3 §5). Defaults to platform_id (需求号).
    For proposal fallback, pass key=task_id (提案任务号).
    """
    wb_key = key if key is not None else platform_id
    if has_writeback_marker(task_id, "needs_human", wb_key):
        return True

    body = raw_body if raw_body is not None else f"[Talos] 需人工介入：{summary}；需要：{needed}"

    # 重试路径：上次已写入但回执丢失时，远端核对后直接记完成
    if _recover_existing_writeback(client, platform_id, task_id, "needs_human", wb_key, body):
        _ensure_human_label(client, platform_id)
        return True

    # I19: record pending writeback with full text before attempting Flow
    _record_pending_writeback(task_id, "needs_human", wb_key, body)

    try:
        client.save_comment_sync(platform_id, body)
        # 合并语义加"需人工介入"标签（2026-12-07 修复：整体覆盖会抹掉
        # 事项类型标签等用户标签；先读当前标签再合并写回）
        _ensure_human_label(client, platform_id)
        _record_writeback(task_id, "needs_human", wb_key)
        log_event("writeback_ok", writeback_kind="needs_human", platform_id=platform_id)
        return True
    except Exception as e:
        # 写入抛异常但远端已有同文（上游已落库、回执丢失）→ 视为成功
        if _comment_exists_on_flow(client, platform_id, body):
            _record_writeback(task_id, "needs_human", wb_key)
            _ensure_human_label(client, platform_id)
            log_event("writeback_ok", writeback_kind="needs_human",
                      platform_id=platform_id, recovered=True)
            return True
        log_event("writeback_failed", writeback_kind="needs_human", platform_id=platform_id, error=str(e))
        return False


def writeback_blocked(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    event_id: Optional[str] = None,
    raw_body: Optional[str] = None,
    summary: str = "",
    needed: str = "",
) -> bool:
    """Write blocked comment to Flow (§3.6, v1.3 §5).

    key = event_id (the blocked event's task_events.id), per v1.3 §3.6.
    If event_id is None, falls back to platform_id (legacy, should not happen).
    Records on the blocked task, NOT a placeholder.
    """
    key = event_id if event_id is not None else platform_id
    if has_writeback_marker(task_id, "blocked", key):
        return True

    body = raw_body if raw_body is not None else f"[Talos] 需人工介入：{summary}；需要：{needed}"

    # 重试路径：上次已写入但回执丢失时，远端核对后直接记完成
    if _recover_existing_writeback(client, platform_id, task_id, "blocked", key, body):
        _ensure_human_label(client, platform_id)
        return True

    # I19: record pending writeback with full text before attempting Flow
    _record_pending_writeback(task_id, "blocked", key, body)

    try:
        client.save_comment_sync(platform_id, body)
        # 合并语义加"需人工介入"标签（同 needs_human，保留原有标签）
        _ensure_human_label(client, platform_id)
        _record_writeback(task_id, "blocked", key)
        log_event("writeback_ok", writeback_kind="blocked", platform_id=platform_id,
                  event_id=event_id)
        return True
    except Exception as e:
        # 写入抛异常但远端已有同文（上游已落库、回执丢失）→ 视为成功
        if _comment_exists_on_flow(client, platform_id, body):
            _record_writeback(task_id, "blocked", key)
            _ensure_human_label(client, platform_id)
            log_event("writeback_ok", writeback_kind="blocked",
                      platform_id=platform_id, event_id=event_id, recovered=True)
            return True
        log_event("writeback_failed", writeback_kind="blocked", platform_id=platform_id,
                  event_id=event_id, error=str(e))
        return False


def writeback_delivered(
    client: SchedulerFlowClient,
    platform_id: str,
    task_id: str,
    artifacts: list[dict],
) -> bool:
    """Write delivered comment to Flow (§5).

    artifacts must be non-empty — read from task_runs.summary (E6 block).
    If artifacts is empty, log error and return False (don't write "无制品").
    """
    if has_writeback_marker(task_id, "delivered", platform_id):
        return True

    parts = []
    for art in artifacts:
        if art.get("kind") == "git_branch":
            repo = normalize_git_web_url(art.get("repo", ""))
            branch = art.get("branch", "")
            parts.append(f"分支: {repo}/-/tree/{branch}")
        elif art.get("kind") == "pipeline":
            parts.append(f"流水线: {art.get('web_url', '')}")
        elif art.get("kind") == "platform_attachment":
            parts.append(f"附件: {art.get('title', art.get('name', ''))}")

    if not parts:
        # No artifacts found — don't write "无制品", log error and skip.
        # 二.1: After 300s of continuous failures, write one alert comment
        # and stop logging error every tick.
        comments = get_task_comments(task_id)
        alert_marker = "[调度器] 交付回写缺制品"
        if any(alert_marker in c for c in comments):
            # Alert already written — stop retrying silently
            return False
        log_event(
            "error",
            msg=f"writeback_delivered: no artifacts found for task {task_id}, "
                f"skipping comment (will retry next tick)",
            platform_id=platform_id,
        )
        return False

    body = f"[Talos] 已交付：{'; '.join(parts)}"

    # 重试路径：上次已写入但回执丢失时，远端核对后直接记完成
    if _recover_existing_writeback(client, platform_id, task_id, "delivered", platform_id, body):
        if FLOW_STATE_WRITE:
            _try_state_write(client, platform_id, "待验收")
        return True

    # I19: record pending writeback with full text before attempting Flow
    _record_pending_writeback(task_id, "delivered", platform_id, body)

    try:
        client.save_comment_sync(platform_id, body)
        # 剔除语义移除"需人工介入"标签（2026-12-07 修复：原来写空列表
        # 会清掉全部标签；现在仅移除该标签，保留类型标签等用户标签）
        try:
            client.remove_issue_label_sync(platform_id, HUMAN_LABEL)
        except RuntimeError:
            pass  # Best effort
        _record_writeback(task_id, "delivered", platform_id)
        if FLOW_STATE_WRITE:
            _try_state_write(client, platform_id, "待验收")
        log_event("writeback_ok", writeback_kind="delivered", platform_id=platform_id)
        return True
    except Exception as e:
        # 写入抛异常但远端已有同文（上游已落库、回执丢失）→ 视为成功
        if _comment_exists_on_flow(client, platform_id, body):
            _record_writeback(task_id, "delivered", platform_id)
            if FLOW_STATE_WRITE:
                _try_state_write(client, platform_id, "待验收")
            log_event("writeback_ok", writeback_kind="delivered",
                      platform_id=platform_id, recovered=True)
            return True
        log_event("writeback_failed", writeback_kind="delivered", platform_id=platform_id, error=str(e))
        return False


def _try_state_write(client: SchedulerFlowClient, platform_id: str, state: str) -> None:
    """Attempt to write state to Flow (gated by TALOS_FLOW_STATE_WRITE).

    2026-12-07：改用 set_issue_state_sync（save_issue 直接接受 identifier，
    实测 X9EZE-31377 验证通过）；历史 §8 状态写入问题已不存在。
    状态写入失败只记警告，不影响回写成功。
    """
    try:
        client.set_issue_state_sync(platform_id, state)
    except RuntimeError:
        log_event("warn", msg=f"Flow state write failed for {platform_id}")


def _record_writeback(task_id: str, kind: str, key: str) -> None:
    """Record writeback marker as a kanban comment (I20)."""
    from hermes_cli.kanban_db import add_comment
    import sqlite3
    from talos.scheduler.constants import KANBAN_DB

    marker = f"[调度器] 已回写 {kind} {key}"
    try:
        if KANBAN_DB is None:
            raise RuntimeError("KANBAN_DB not configured")
        conn = sqlite3.connect(str(KANBAN_DB))
        conn.row_factory = sqlite3.Row
        try:
            add_comment(conn, task_id, SCHEDULER_AUTHOR, marker)
        finally:
            conn.close()
    except Exception as e:
        log_event("error", msg=f"failed to record writeback marker: {e}")


def _check_writeback_alert(
    task_id: str,
    platform_id: str,
    wb_kind: str,
    now_fn=time.time,
    first_failure_time: Optional[float] = None,
) -> None:
    """I19 (v1.1): if writeback has been failing for ≥300 seconds, write one alert comment.

    The alert is written once — a comment containing '[调度器] 回写告警' marks it done.
    Uses time-based threshold (300s) instead of failure count.
    """
    from hermes_cli.kanban_db import add_comment
    from talos.scheduler.board import get_task_comments
    import sqlite3
    from talos.scheduler.constants import KANBAN_DB, WRITEBACK_ALERT_TIMEOUT_SECONDS

    if first_failure_time is None:
        return

    now = now_fn()
    elapsed = now - first_failure_time
    if elapsed < WRITEBACK_ALERT_TIMEOUT_SECONDS:
        return

    # Check if alert already written
    try:
        comments = get_task_comments(task_id)
        for c in comments:
            if "[调度器] 回写告警" in c:
                return  # Already alerted
    except Exception:
        pass

    alert = (f"[调度器] 回写告警：{wb_kind} 回写已连续失败 {int(elapsed)} 秒，"
             f"需求 {platform_id}。请检查 Flow MCP 可用性。")
    try:
        if KANBAN_DB is None:
            raise RuntimeError("KANBAN_DB not configured")
        conn = sqlite3.connect(str(KANBAN_DB))
        conn.row_factory = sqlite3.Row
        try:
            add_comment(conn, task_id, SCHEDULER_AUTHOR, alert)
        finally:
            conn.close()
        log_event("writeback_alert", platform_id=platform_id,
                  writeback_kind=wb_kind, elapsed_seconds=int(elapsed))
    except Exception as e:
        log_event("error", msg=f"failed to write writeback alert: {e}")
