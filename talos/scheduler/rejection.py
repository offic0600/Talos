"""验收退回检测与两轮重做（第 4 阶段）。

判定口径（与需求方确认）：
- 本轮已交付（当前轮任务有 delivered 回写标记），且平台状态既不是「待验收」
  也不是完成/取消 → 视为退回。
- 退回意见 = 最后一次「已交付」评论之后的、非调度器写的评论，取最近 5 条。
- 状态变更时间必须晚于交付评论时间，排除“交付时状态写入失败”的误判。
- 最多自动重做 rejection_replan_max 轮；再无意见或缺意见 → 转人工。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from talos.scheduler.board import (
    current_round_number,
    current_round_tasks,
    get_placeholder_task,
    get_round_tasks,
    has_writeback_marker,
    requirements_all_done,
)
from talos.scheduler.constants import log_event

PENDING_ACCEPTANCE = "待验收"
DELIVERED_PREFIX = "[Talos] 已交付"
SCHEDULER_PREFIXES = ("[Talos]", "[调度器]")
MAX_FEEDBACK_COMMENTS = 5

#: 合成的退回意见总长上限（字符）。
MAX_FEEDBACK_CHARS = 2000

_FINISHED_NAMES = frozenset({"已完成", "已取消", "Duplicate"})
_FINISHED_TYPES = frozenset({"completed", "canceled", "cancelled"})

#: 已提示过的 (平台号, 轮次, 原因)，避免每 tick 刷同一行日志。
_notified: set[tuple[str, int, str]] = set()

#: 框架未加载的日志只记一次；框架恢复后复位。
_framework_missing_logged = False


def parse_flow_time(value: Any) -> Optional[datetime]:
    """解析 Flow 的 ISO 8601 时间；小数秒截到 6 位、Z 换成 +00:00。

    解析失败返回 None。无时区的时间按 UTC 处理，保证可比较。
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        # Flow 的 createdAt 带纳秒（9 位），Python 只接受 3/6 位小数。
        match = re.search(r"\.(\d+)", text)
        if match:
            fraction = match.group(1)[:6].ljust(6, "0")
            text = text[:match.start()] + "." + fraction + text[match.end():]
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def extract_feedback(comments: list[dict], delivered_at: datetime) -> list[str]:
    """交付评论之后、非调度器前缀、非空的评论正文，最多最近 5 条。"""
    if delivered_at is None:
        return []
    feedback: list[str] = []
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        if not body.strip():
            continue
        if body.startswith(SCHEDULER_PREFIXES):
            continue
        created_at = parse_flow_time(comment.get("createdAt"))
        if created_at is None or created_at <= delivered_at:
            continue
        feedback.append(body)
    return feedback[-MAX_FEEDBACK_COMMENTS:]


def _join_feedback(items: list[str]) -> str:
    """按原顺序拼接退回意见；超长时截断，不改写原文。"""
    return "\n\n".join(items)[:MAX_FEEDBACK_CHARS]


def _last_delivered_at(comments: list[dict]) -> Optional[datetime]:
    """最近一条「已交付」评论的时间；没有则 None。"""
    latest: Optional[datetime] = None
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        if not body.startswith(DELIVERED_PREFIX):
            continue
        created_at = parse_flow_time(comment.get("createdAt"))
        if created_at is None:
            continue
        if latest is None or created_at > latest:
            latest = created_at
    return latest


def _is_finished(req: dict) -> bool:
    """完成/取消的平台状态；tick 第 1 步已过滤，这里再兜一层。"""
    state = req.get("state")
    if not isinstance(state, dict):
        return False
    state_type = str(state.get("type") or "").strip().lower()
    if state_type in _FINISHED_TYPES:
        return True
    return str(state.get("name") or "").strip() in _FINISHED_NAMES


def _state_name(req: dict) -> str:
    state = req.get("state")
    if not isinstance(state, dict):
        return ""
    return str(state.get("name") or "").strip()


def _previous_tasks(scoped: list[dict]) -> list[dict]:
    return [
        {
            "task_id": task.get("id", ""),
            "idempotency_key": task.get("idempotency_key", ""),
            "title": task.get("title", ""),
            "status": task.get("status", ""),
        }
        for task in scoped
    ]


def _previous_artifacts(scoped: list[dict]) -> list[dict]:
    """从当前轮各任务最新运行摘要里解析上一轮交付物（可以为空）。"""
    from talos.scheduler.loop import _read_artifacts_from_summary

    artifacts: list[dict] = []
    for task in scoped:
        summary = task.get("last_summary") or ""
        if summary:
            artifacts.extend(_read_artifacts_from_summary(summary))
    return artifacts


def detect_rejection(
    req: dict,
    tasks: list[dict],
    comments: list[dict],
    max_replans: int,
) -> dict:
    """纯函数：判定一个需求是否需要重做或转人。

    返回以下之一：
    - {"action": "skip", "reason": "..."}
    - {"action": "human", "category": ..., "summary": ..., "needed": ...}
    - {"action": "replan", "round": n, "feedback": ..., "previous_tasks": [...],
       "previous_artifacts": [...]}
    """
    platform_id = req.get("identifier", "")

    state_name = _state_name(req)
    if not state_name or state_name == PENDING_ACCEPTANCE or _is_finished(req):
        return {"action": "skip", "reason": "state_not_rejected"}

    scoped = current_round_tasks(tasks, platform_id)
    if not scoped:
        return {"action": "skip", "reason": "no_round_tasks"}

    delivered_at = _last_delivered_at(comments)
    if delivered_at is None:
        return {"action": "skip", "reason": "no_delivered_comment"}

    changed_at = parse_flow_time(req.get("statusChangedAt"))
    if changed_at is None:
        return {"action": "skip", "reason": "missing_status_changed_at"}
    if changed_at <= delivered_at:
        # 状态不是交付之后改的：更像交付时状态写入失败，不能当退回。
        return {"action": "skip", "reason": "status_not_changed_after_delivery"}

    feedback_items = extract_feedback(comments, delivered_at)
    if not feedback_items:
        return {
            "action": "human",
            "category": "rejection_no_feedback",
            "summary": "该需求被退回，但退回意见为空，系统没有直接重做",
            "needed": "请在需求下写明要改什么，再交由系统处理",
        }

    rnd = current_round_number(tasks, platform_id)
    if rnd >= max_replans:
        return {
            "action": "human",
            "category": "rejection_exceeded",
            "summary": f"该需求已重做 {rnd} 次仍未通过验收，需要人工处理",
            "needed": "请人工确认下一步，系统不再自动重做",
        }

    return {
        "action": "replan",
        "round": rnd + 1,
        "feedback": _join_feedback(feedback_items),
        "previous_tasks": _previous_tasks(scoped),
        "previous_artifacts": _previous_artifacts(scoped),
    }


def _log_once(
    platform_id: str,
    round_no: int,
    reason: str,
    kind: str = "rejection_skip",
    **extra: Any,
) -> bool:
    """同一 (平台号, 轮次, 原因) 只记一次日志。"""
    key = (platform_id, round_no, reason)
    if key in _notified:
        return False
    _notified.add(key)
    log_event(kind, platform_id=platform_id, round=round_no, reason=reason, **extra)
    return True


def _has_delivered_marker(scoped: list[dict], platform_id: str) -> bool:
    """当前轮是否已有本需求号的 delivered 回写标记。"""
    return any(
        has_writeback_marker(task.get("id", ""), "delivered", platform_id)
        for task in scoped
    )


def _to_human(
    client: Any,
    platform_id: str,
    req: dict,
    category: str,
    summary: str,
    needed: str,
) -> None:
    """先建 #0 占位，再回写平台；占位存在时调用方已跳过，不会重复建。"""
    from talos.scheduler.loop import _create_placeholder
    from talos.scheduler.writeback import writeback_needs_human

    placeholder_id = _create_placeholder(
        client, platform_id, req,
        category=category, summary=summary, needed=needed,
    )
    writeback_needs_human(client, platform_id, placeholder_id, summary, needed)


def check_rejections(
    client: Any,
    reqs: list[dict],
    roster: list[dict],
    policy: Any,
    delivery_fw: Any,
) -> None:
    """每个 tick 调一次：逐个需求判断退回并执行重做或转人。"""
    global _framework_missing_logged

    if delivery_fw is None:
        if not _framework_missing_logged:
            log_event("rejection_framework_missing")
            _framework_missing_logged = True
        return
    _framework_missing_logged = False

    max_replans = int(delivery_fw.machine_rules.get("rejection_replan_max", 2))

    for req in reqs or []:
        if not isinstance(req, dict):
            continue
        platform_id = req.get("identifier", "")
        if not platform_id:
            continue

        state_name = _state_name(req)
        if not state_name or state_name == PENDING_ACCEPTANCE or _is_finished(req):
            continue

        # 人工占位已存在 → 人正在处理，不再重复判断。
        if get_placeholder_task(platform_id):
            continue

        tasks = get_round_tasks(platform_id)
        if not tasks:
            continue
        if not requirements_all_done(platform_id):
            continue

        rnd = current_round_number(tasks, platform_id)
        scoped = current_round_tasks(tasks, platform_id)
        if not scoped:
            continue

        # 这一轮还没交付，不可能是“验收退回”。
        if not _has_delivered_marker(scoped, platform_id):
            continue

        # 与 tick 第 1 步同口径的策略闸门；拿不到路由就不动。
        if policy is None:
            continue
        decision = policy.classify(req.get("labels"))
        if decision is None or getattr(decision, "route", "") == "no_route":
            continue

        # 只有走到这里才读平台评论，避免对无关需求产生 Flow 调用。
        try:
            comments = client.list_comments_sync(platform_id)
        except Exception as e:
            _log_once(
                platform_id, rnd, "comment_read_failed",
                kind="rejection_comment_read_failed", error=str(e),
            )
            continue

        result = detect_rejection(req, tasks, comments, max_replans)
        action = result.get("action")

        if action == "skip":
            reason = result.get("reason", "")
            if reason == "missing_status_changed_at":
                _log_once(platform_id, rnd, reason)
            elif reason == "no_delivered_comment":
                _log_once(
                    platform_id, rnd, reason, kind="warn",
                    msg=f"rejection: no delivered comment for {platform_id}",
                )
            continue

        if action == "human":
            category = result["category"]
            _to_human(
                client, platform_id, req, category,
                result["summary"], result["needed"],
            )
            if category == "rejection_exceeded":
                _log_once(
                    platform_id, rnd, "exceeded", kind="rejection_exceeded",
                    max_replans=max_replans,
                )
            continue

        if action == "replan":
            round_no = int(result["round"])
            rejection = {
                "round": round_no,
                "max_rounds": max_replans,
                "feedback": result["feedback"],
                "previous_tasks": result["previous_tasks"],
                "previous_artifacts": result["previous_artifacts"],
            }
            from talos.scheduler.loop import plan_requirement

            try:
                outcome = plan_requirement(
                    client, req, roster,
                    issue_type=getattr(decision, "route", ""),
                    delivery_fw=delivery_fw,
                    rejection=rejection,
                    round_no=round_no,
                )
            except Exception as e:
                log_event(
                    "error",
                    msg=f"rejection replan failed for {platform_id}: {e}",
                )
                continue
            log_event(
                "rejection_replan",
                platform_id=platform_id,
                round=round_no,
                result=outcome,
            )


def reset_notified() -> None:
    """清空进程内日志去重状态（仅供测试）。"""
    global _framework_missing_logged

    _notified.clear()
    _framework_missing_logged = False
