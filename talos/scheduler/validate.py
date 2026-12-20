"""Decision validation V1–V12 (提示词 v1 §4, 设计 §4).

Each rule is a fail-closed check. If any rule fails, the entire decision
is rejected and the requirement is routed to human intervention.

V11 (idempotency) is replaced by I17 (board_has_tasks check before model call).
V11/V12 cover clarification: per-task assumptions and action classes.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from talos.scheduler.constants import MAX_TASKS_PER_DECISION

# ── Credential patterns for V9 ───────────────────────────────────────────

_CRED_PATTERNS = [
    re.compile(r"glpat-"),
    re.compile(r"oauth2:"),
    re.compile(r"token="),
    re.compile(r"Bearer\s"),
    re.compile(r"://[^/]+:[^@]+@"),  # user:pass@host in URL
]


class ValidationError(Exception):
    """Raised when a decision fails V1–V10 validation.

    The message is the failing rule name + detail, used for the
    human_intervention summary.
    """

    def __init__(self, rule: str, detail: str = ""):
        self.rule = rule
        self.detail = detail
        super().__init__(f"{rule}: {detail}" if detail else rule)


def validate(decision: dict, envelope: dict, clarification=None) -> None:
    """Run all V1–V12 checks. Raises ValidationError on first failure.

    Args:
        decision: The parsed JSON from the LLM.
        envelope: The input envelope that was sent to the LLM.
        clarification: ClarificationRules; when None, V11/V12 are skipped
            (kept for older tests that only exercise V1–V10).
    """
    V1_is_valid_json_schema(decision, envelope)
    V2_decision_event_consistency(decision, envelope)
    V3_decision_task_consistency(decision)
    V4_skill_in_roster(decision, envelope)
    V5_requires_satisfied(decision, envelope)
    V6_bindings_values_match(decision, envelope)
    V7_key_unique_acyclic(decision)
    V8_body_has_acceptance(decision)
    V9_no_credentials(decision)
    V10_task_count_limit(decision)
    if clarification is not None:
        V11_assumptions_present(decision, clarification)
        V12_actions_valid(decision, clarification)
    V13_rejection_feedback_in_body(decision, envelope)


def V1_is_valid_json_schema(decision: dict, envelope: dict) -> None:
    """V1: is pure JSON; schema=1; event/platform_id match input."""
    if not isinstance(decision, dict):
        raise ValidationError("V1", "输出不是 JSON 对象")
    if decision.get("schema") != 1:
        raise ValidationError("V1", f"schema={decision.get('schema')}，应为 1")
    if decision.get("event") != envelope.get("event"):
        raise ValidationError("V1", f"event={decision.get('event')} 与输入 {envelope.get('event')} 不一致")
    if decision.get("platform_id") != envelope["requirement"]["platform_id"]:
        raise ValidationError("V1", "platform_id 与输入不一致")


def V2_decision_event_consistency(decision: dict, envelope: dict) -> None:
    """V2: decision ∈ {plan, human, discard}; blocked→human; discard→proposed_subtask only."""
    d = decision.get("decision")
    if d not in ("plan", "human", "discard"):
        raise ValidationError("V2", f"decision={d}，应为 plan/human/discard")

    event = envelope.get("event")
    if event == "blocked_task" and d != "human":
        raise ValidationError("V2", "blocked_task 事件下 decision 只能是 human")
    if d == "discard" and event != "proposed_subtask":
        raise ValidationError("V2", "discard 只能在 proposed_subtask 事件下使用")


def V3_decision_task_consistency(decision: dict) -> None:
    """V3: plan→tasks non-empty, human→tasks empty + human_intervention complete; discard→tasks empty."""
    d = decision.get("decision")
    tasks = decision.get("tasks", [])
    hi = decision.get("human_intervention")

    if d == "plan":
        if not tasks or not isinstance(tasks, list):
            raise ValidationError("V3", "plan 需要 tasks 非空")
        if hi is not None:
            raise ValidationError("V3", "plan 时 human_intervention 必须为 null")
    elif d == "human":
        if tasks:
            raise ValidationError("V3", "human 时 tasks 必须为空")
        if not isinstance(hi, dict):
            raise ValidationError("V3", "human 需要 human_intervention 完整")
        if not hi.get("category"):
            raise ValidationError("V3", "human_intervention 缺 category")
        if not hi.get("summary"):
            raise ValidationError("V3", "human_intervention 缺 summary")
    elif d == "discard":
        if tasks:
            raise ValidationError("V3", "discard 时 tasks 必须为空")


def V4_skill_in_roster(decision: dict, envelope: dict) -> None:
    """V4: each task has exactly one skill ∈ roster.name."""
    roster_names = {r["name"] for r in envelope.get("roster", [])}
    for i, task in enumerate(decision.get("tasks", [])):
        skill = task.get("skill")
        if not skill or not isinstance(skill, str):
            raise ValidationError("V4", f"task[{i}] 缺 skill 或不是字符串")
        if skill not in roster_names:
            raise ValidationError("V4", f"task[{i}] skill={skill} 不在花名册")


def V5_requires_satisfied(decision: dict, envelope: dict) -> None:
    """V5: roster[skill].requires − {branch, workdir, upstream, platform_id, platform_url, tenant} ⊆ task.bindings keys."""
    roster = {r["name"]: r for r in envelope.get("roster", [])}
    shell_provided = {"branch", "workdir", "upstream", "platform_id", "platform_url", "tenant"}

    for i, task in enumerate(decision.get("tasks", [])):
        skill = task.get("skill", "")
        req = roster.get(skill, {}).get("requires", [])
        task_bindings = set(task.get("bindings", {}).keys())
        missing = set(req) - shell_provided - task_bindings
        if missing:
            raise ValidationError("V5", f"task[{i}] 缺绑定: {missing}")


def V6_bindings_values_match(decision: dict, envelope: dict) -> None:
    """V6: task.bindings each value ∈ requirement.bindings values (exact string match)."""
    req_bindings = envelope["requirement"]["bindings"]
    req_values = set(str(v) for v in req_bindings.values())

    for i, task in enumerate(decision.get("tasks", [])):
        for bk, bv in task.get("bindings", {}).items():
            if str(bv) not in req_values:
                raise ValidationError("V6", f"task[{i}].bindings.{bk}={bv} 不在需求绑定值集合")


def V7_key_unique_acyclic(decision: dict) -> None:
    """V7: key unique; depends_on references exist; no cycles."""
    tasks = decision.get("tasks", [])
    keys = [t.get("key") for t in tasks]
    # Unique
    if len(keys) != len(set(keys)):
        raise ValidationError("V7", "key 不唯一")
    key_set = set(keys)
    # depends_on references exist
    for i, task in enumerate(tasks):
        for dep in task.get("depends_on", []):
            if dep not in key_set:
                raise ValidationError("V7", f"task[{i}] depends_on={dep} 不存在")
    # No cycles (simple DFS)
    adj = {t.get("key"): set(t.get("depends_on", [])) for t in tasks}
    visiting: set[str] = set()
    visited: set[str] = set()

    def has_cycle(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dep in adj.get(node, set()):
            if has_cycle(dep):
                return True
        visiting.discard(node)
        visited.add(node)
        return False

    for key in keys:
        if has_cycle(key):
            raise ValidationError("V7", f"检测到依赖环（起点: {key}）")


def V8_body_has_acceptance(decision: dict) -> None:
    """V8: body contains「## 验收条件」with at least one「- 」line; title ≤ 60 chars."""
    for i, task in enumerate(decision.get("tasks", [])):
        body = task.get("body", "")
        if "## 验收条件" not in body:
            raise ValidationError("V8", f"task[{i}] body 缺「## 验收条件」")
        # Check at least one line starts with "- " after the header
        lines = body.split("\n")
        in_section = False
        found = False
        for line in lines:
            if line.strip().startswith("## ") and "验收条件" in line:
                in_section = True
                continue
            if in_section:
                if line.strip().startswith("## "):
                    break  # next section
                if line.strip().startswith("- ") and len(line.strip()) > 2:
                    found = True
                    break
        if not found:
            raise ValidationError("V8", f"task[{i}] 验收条件下无「- 」开头的非空行")

        title = task.get("title", "")
        if len(title) > 60:
            raise ValidationError("V8", f"task[{i}] title={len(title)} 字，超过 60 字")


def V9_no_credentials(decision: dict) -> None:
    """V9: regex scan for credential patterns; no matches allowed."""
    text = str(decision)
    for pattern in _CRED_PATTERNS:
        match = pattern.search(text)
        if match:
            raise ValidationError(
                "V9",
                f"检测到凭据样式: {pattern.pattern}（位置: {match.start()}）"
            )


def V10_task_count_limit(decision: dict) -> None:
    """V10: tasks count ≤ limit (default 8)."""
    tasks = decision.get("tasks", [])
    if len(tasks) > MAX_TASKS_PER_DECISION:
        raise ValidationError("V10", f"tasks={len(tasks)}，超过上限 {MAX_TASKS_PER_DECISION}")


def V11_assumptions_present(decision: dict, clarification) -> None:
    """V11: plan → every task has 1..assumption_max non-empty assumptions."""
    if decision.get("decision") != "plan":
        return
    limit = clarification.assumption_max
    for i, task in enumerate(decision.get("tasks", [])):
        assumptions = task.get("assumptions")
        if not isinstance(assumptions, list) or not assumptions:
            raise ValidationError(
                "V11", f"task[{i}] 的 assumptions 必须是非空列表")
        if len(assumptions) > limit:
            raise ValidationError(
                "V11",
                f"task[{i}] 的 assumptions 有 {len(assumptions)} 条，超过上限 {limit}")
        for j, item in enumerate(assumptions):
            if not isinstance(item, str) or not item.strip():
                raise ValidationError(
                    "V11", f"task[{i}].assumptions[{j}] 必须是去空白后非空的字符串")


def V12_actions_valid(decision: dict, clarification) -> None:
    """V12: plan → every task has non-empty, unique, closed-set action ids."""
    if decision.get("decision") != "plan":
        return
    for i, task in enumerate(decision.get("tasks", [])):
        actions = task.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValidationError(
                "V12", f"task[{i}] 的 actions 必须是非空列表")
        seen: set[str] = set()
        for j, action in enumerate(actions):
            if not isinstance(action, str) or action not in clarification.action_ids:
                raise ValidationError(
                    "V12",
                    f"task[{i}].actions[{j}]={action!r} 不在动作类闭集"
                    f" {sorted(clarification.action_ids)}")
            if action in seen:
                raise ValidationError(
                    "V12", f"task[{i}].actions[{j}]={action!r} 重复")
            seen.add(action)


def V13_rejection_feedback_in_body(decision: dict, envelope: dict) -> None:
    """V13: 重做（信封含 rejection）且 decision=plan 时，正文必须回应退回意见。

    decision=human 允许模型判断无法重做，不强制正文。
    """
    if not envelope.get("rejection"):
        return
    if decision.get("decision") != "plan":
        return
    for i, task in enumerate(decision.get("tasks", [])):
        body = task.get("body", "") or ""
        if "## 本次退回意见" not in body:
            raise ValidationError(
                "V13", "重做任务正文缺少「## 本次退回意见」")
