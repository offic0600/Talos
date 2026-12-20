"""停滞检测与平台通知（第 3 阶段）。

只覆盖看板能直接算出停留时长的两步：

- ``triage`` → 规划 ``planning``
- ``running`` → 执行 ``execution``

判定阈值一律用秒（``>= max_seconds``），通知只写平台评论，不写看板、
不改状态、不重试。同一任务同一步骤在进程内只通知一次；首次命中时先读
平台评论，已有带「停滞」与任务号的评论则视为已通知，避免重启后重复打扰。
"""
from __future__ import annotations

import time
from typing import Any, Optional

from talos.executor.declarations import parse_binding_block
from talos.scheduler.board import STAGNATION_EVENT_KINDS, get_stagnation_candidates
from talos.scheduler.constants import log_event

#: 看板状态 → 对应交付步骤。
WATCHED: tuple[tuple[str, str], ...] = (
    ("triage", "planning"),
    ("running", "execution"),
)
_STEP_BY_STATUS = dict(WATCHED)

#: 会重置停留起点的任务事件类型。
DWELL_EVENT_KINDS = frozenset(STAGNATION_EVENT_KINDS)

#: 超时动作分级：提醒 / 转人。
_LEVEL_BY_ACTION = {
    "remind_human": "remind",
    "alert": "remind",
    "retry_then_human": "escalate",
    "fail_validation": "escalate",
}

#: 进程内已通知的 (任务号, 步骤号)。
_notified: set[tuple[str, str]] = set()

#: 已记过「无需求编号」跳过日志的任务号（同一进程只记一次）。
_no_platform_logged: set[str] = set()

#: 框架未加载的日志是否已记过；框架可用后复位，下次状态切换再记。
_framework_unavailable_logged = False


def dwell_seconds(task: dict, now: float) -> int:
    """当前状态已停留的秒数：取 created_at / started_at / last_event_at 的最大值。"""
    starts: list[float] = []
    for key in ("created_at", "started_at", "last_event_at"):
        value = task.get(key)
        if value is None:
            continue
        try:
            starts.append(float(value))
        except (TypeError, ValueError):
            continue
    if not starts:
        return 0
    return max(0, int(now - max(starts)))


def find_stagnant(tasks: list[dict], now: float, framework: Any) -> list[dict]:
    """返回达到停滞上限的任务（纯函数）；只处理 WATCHED 中的状态。"""
    hits: list[dict] = []
    for task in tasks:
        step_id = _STEP_BY_STATUS.get(task.get("status"))
        if step_id is None:
            continue
        step = framework.step(step_id)
        dwell = dwell_seconds(task, now)
        limit = step.stagnation.max_seconds
        if dwell < limit:
            continue
        on_timeout = step.stagnation.on_timeout
        platform_id = parse_binding_block(task.get("body") or "").get("platform_id", "")
        hits.append({
            "task_id": task.get("id", ""),
            "title": task.get("title", ""),
            "platform_id": platform_id,
            "step_id": step_id,
            "step_name": step.name,
            "dwell_seconds": dwell,
            "limit_seconds": limit,
            "level": _LEVEL_BY_ACTION[on_timeout],
            "on_timeout": on_timeout,
        })
    return hits


def check_stagnation(client: Any, framework: Any) -> int:
    """检测停滞并写平台评论，返回本次新通知条数。"""
    global _framework_unavailable_logged

    if framework is None:
        if not _framework_unavailable_logged:
            log_event("stagnation_skip", reason="framework_unavailable")
            _framework_unavailable_logged = True
        return 0
    _framework_unavailable_logged = False

    now = time.time()
    hits = find_stagnant(get_stagnation_candidates(), now, framework)
    written = 0
    for hit in hits:
        task_id = hit["task_id"]
        key = (task_id, hit["step_id"])
        if key in _notified:
            continue

        platform_id = hit["platform_id"]
        if not platform_id:
            if task_id not in _no_platform_logged:
                log_event("stagnation_skip", task_id=task_id, reason="no_platform_id")
                _no_platform_logged.add(task_id)
            continue

        try:
            comments = client.list_comments_sync(platform_id)
        except Exception as e:
            log_event(
                "warn",
                msg=f"stagnation: read comments failed for task {task_id}: {e}",
                task_id=task_id,
                platform_id=platform_id,
            )
            continue

        if _has_stagnation_comment(comments, task_id):
            _notified.add(key)
            log_event("stagnation_skip", task_id=task_id, reason="already_notified")
            continue

        try:
            client.save_comment_sync(platform_id, _notification_body(hit))
        except Exception as e:
            log_event(
                "warn",
                msg=f"stagnation: write comment failed for task {task_id}: {e}",
                task_id=task_id,
                platform_id=platform_id,
            )
            continue

        _notified.add(key)
        log_event(
            "stagnation_remind" if hit["level"] == "remind" else "stagnation_escalate",
            task_id=task_id,
            step=hit["step_id"],
            dwell_seconds=hit["dwell_seconds"],
            limit_seconds=hit["limit_seconds"],
        )
        written += 1
    return written


def reset_notified() -> None:
    """清空进程内去重集合（仅供测试）。"""
    global _framework_unavailable_logged

    _notified.clear()
    _no_platform_logged.clear()
    _framework_unavailable_logged = False


def _has_stagnation_comment(comments: list[dict], task_id: str) -> bool:
    """平台评论里已有该任务的「停滞」通知。"""
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        if "停滞" in body and task_id in body:
            return True
    return False


def _notification_body(hit: dict) -> str:
    minutes = hit["dwell_seconds"] // 60
    limit_minutes = hit["limit_seconds"] // 60
    if hit["level"] == "remind":
        return (f"[Talos] 停滞提醒：任务 {hit['task_id']}「{hit['title']}」在"
                f"「{hit['step_name']}」已停留 {minutes} 分钟，超过该步上限 "
                f"{limit_minutes} 分钟。任务状态未改；如无进展，请人工确认。")
    return (f"[Talos] 停滞转人：任务 {hit['task_id']}「{hit['title']}」在"
            f"「{hit['step_name']}」已停留 {minutes} 分钟，超过该步上限 "
            f"{limit_minutes} 分钟，需要人工处理。")
