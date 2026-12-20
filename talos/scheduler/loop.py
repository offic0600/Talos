"""Scheduler main loop (设计 §3).

tick() → list_issues → plan_requirement → handle_blocked → handle_proposal → writeback
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from talos.scheduler.constants import (
    DECISIONS_DIR,
    FLOW_MCP_URL,
    FLOW_TEAM,
    MODEL,
    MODEL_BASE_URL,
    MODEL_KEY_ENV,
    MODEL_TIMEOUT,
    PROMPT_PATH,
    SCHEDULER_AUTHOR,
    SCHEDULER_LOG,
    SCHEDULER_MODEL,
    SCHEDULER_TICK,
    log_event,
)
from talos.scheduler.envelope import build_envelope, extract_bindings, compute_fingerprint
from talos.scheduler.flow import SchedulerFlowClient, run_async
from talos.scheduler.board import (
    board_has_tasks,
    board_has_real_tasks,
    current_round_tasks,
    delivery_anchor,
    get_blocked_tasks,
    get_existing_tasks,
    get_latest_block_event_id,
    get_latest_fingerprint,
    get_placeholder_task,
    get_roster,
    get_round_tasks,
    get_task,
    get_task_comments,
    get_triage_tasks,
    is_block_loop,
    is_proposal,
    requirements_all_done,
)
from talos.executor.declarations import parse_binding_block
from talos.scheduler.rejection import check_rejections
from talos.scheduler.stagnation import check_stagnation
from talos.scheduler.validate import validate, ValidationError
from talos.scheduler.writeback import (
    writeback_blocked,
    writeback_delivered,
    writeback_needs_human,
    writeback_planned,
)


#: 已完成/已取消的事项不再进入规划（2026-12-17 用户决策）。
_FINISHED_STATE_TYPES = frozenset({"completed", "canceled", "cancelled"})
_FINISHED_STATE_NAMES = frozenset({"已完成", "已取消", "Duplicate"})

#: 提案转正式任务时继承/合并的绑定字段（顺序固定）。
_PROPOSAL_BINDING_FIELDS = ("platform_id", "platform_url", "repo", "tenant",
                            "issue_type")

#: 事项类型写进绑定块前的合法值形态：小写字母开头，只含小写字母、数字、下划线。
#: 不满足就省略该行，避免换行或 YAML 特殊字符污染绑定块。
_ISSUE_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*\Z")

#: 交付主框架加载成功只记一次日志（每轮 tick 都会加载）。
_delivery_framework_logged = False


def _is_finished_issue(issue: dict) -> bool:
    """判断事项是否处于已完成/已取消状态。

    Flow 的 state 可能是 dict（含 type/name），也可能缺失；缺失视为未完成。
    """
    state = issue.get("state")
    if not isinstance(state, dict):
        return False
    state_type = str(state.get("type") or "").strip().lower()
    if state_type in _FINISHED_STATE_TYPES:
        return True
    return str(state.get("name") or "").strip() in _FINISHED_STATE_NAMES


def tick(client: Optional[SchedulerFlowClient] = None) -> None:
    """One scheduler tick (设计 §3.1)."""
    t0 = time.time()

    # Proactive token refresh: ensure Flow token has ≥ 600s before any Flow calls
    try:
        from talos.flow.token import ensure_flow_token_fresh
        token_ok = ensure_flow_token_fresh(600, role="scheduler")
        if not token_ok:
            log_event("token_refresh_skipped",
                      msg="Flow token refresh failed; skipping Flow-dependent steps this tick")
    except Exception as e:
        log_event("token_refresh_skipped",
                  msg=f"ensure_flow_token_fresh raised: {e}")
        token_ok = False

    if client is None:
        client = SchedulerFlowClient()

    # v1.4 R18: clear per-tick issue cache so human edits are visible
    if hasattr(client, "clear_tick_cache"):
        client.clear_tick_cache()

    planned = 0
    human = 0
    writebacks_pending = 0

    # 1. Scan Flow for new requirements
    try:
        reqs = client.list_issues_by_state_sync(FLOW_TEAM) if hasattr(client, "list_issues_by_state_sync") else []
        if not hasattr(client, "list_issues_by_state_sync"):
            import asyncio
            reqs = asyncio.run(client.list_issues_by_state(FLOW_TEAM))
    except Exception as e:
        log_event("error", msg=f"list_issues failed: {e}")
        reqs = []

    # 只排除已完成/已取消的事项，其余状态照常进入规划。
    scanned = len(reqs)
    reqs = [req for req in reqs if not _is_finished_issue(req)]
    if len(reqs) != scanned:
        log_event("state_filter", skipped=scanned - len(reqs), kept=len(reqs))

    roster = get_roster()

    # 策略闸门（routing.yaml v1，2026-12-07 用户决策）：
    # 只处理事项类型标签为 IT需求/开发任务/测试任务/缺陷 的事项。
    # 策略加载失败 → deny-by-default，本轮全部跳过，不崩溃。
    try:
        from talos.policy import load_policy
        policy = load_policy()
    except Exception as e:
        log_event("policy_unavailable", msg=f"routing policy load failed: {e}")
        policy = None

    # 交付主框架与路由策略并列加载：失败只记录，本轮照常运行。
    global _delivery_framework_logged
    try:
        from talos.policy import load_delivery_framework
        delivery_fw = load_delivery_framework()
        if not _delivery_framework_logged:
            log_event("delivery_framework_loaded",
                      version=delivery_fw.version, steps=len(delivery_fw.steps))
            _delivery_framework_logged = True
    except Exception as e:
        log_event("delivery_unavailable",
                  msg=f"delivery framework load failed: {e}")
        delivery_fw = None

    for req in reqs:
        identifier = req.get("identifier", "")
        if not identifier:
            continue
        decision = policy.classify(req.get("labels")) if policy is not None else None
        if decision is None:
            log_event("policy_unavailable", platform_id=identifier)
            continue
        if decision.route == "no_route":
            log_event("policy_skip", platform_id=identifier, reason=decision.reason)
            continue
        # I17: skip if board already has tasks or placeholder
        if board_has_tasks(f"{identifier}#"):
            # §3.3 恢复路径 (v1.4 R17): only placeholder #0 exists (no #1+)
            # Compare content fingerprint, not updatedAt.
            if not board_has_real_tasks(identifier):
                placeholder = get_placeholder_task(identifier)
                if placeholder:
                    current_fp = compute_fingerprint(req)
                    stored_fp = get_latest_fingerprint(placeholder["id"])
                    if stored_fp is None:
                        # Old placeholder without fingerprint → write it, don't replan
                        _comment_task(placeholder["id"],
                                      f"[调度器] 需求指纹 {current_fp}")
                        log_event("fingerprint_written", platform_id=identifier)
                        _replay_writebacks(client, identifier)
                        continue
                    elif stored_fp != current_fp:
                        # Content changed → archive placeholder, re-plan
                        _archive_task(placeholder["id"])
                        log_event("replan", platform_id=identifier,
                                  reason="requirement fingerprint changed")
                        # Fall through to plan_requirement below
                    else:
                        # Same fingerprint → skip (scheduler's own writeback
                        # no longer triggers replan)
                        _replay_writebacks(client, identifier)
                        continue
                else:
                    _replay_writebacks(client, identifier)
                    continue
            else:
                _replay_writebacks(client, identifier)
                continue

        # R7: single requirement error doesn't break the whole tick
        try:
            result = plan_requirement(client, req, roster,
                                      issue_type=decision.route,
                                      delivery_fw=delivery_fw)
            if result == "plan":
                planned += 1
            elif result == "human":
                human += 1
        except Exception as e:
            log_event("error", msg=f"plan_requirement failed for {identifier}: {e}")

    # 2. Process triage tasks
    for task in get_triage_tasks():
        try:
            if is_block_loop(task):
                handle_blocked(client, task, roster)
            elif is_proposal(task):
                handle_proposal(client, task, roster, delivery_fw=delivery_fw)
        except Exception as e:
            log_event("error", msg=f"triage task {task.get('id', '?')} failed: {e}")

    # 3. Process blocked tasks (scheduler-created)
    for task in get_blocked_tasks():
        try:
            handle_blocked(client, task, roster)
        except Exception as e:
            log_event("error", msg=f"blocked task {task.get('id', '?')} failed: {e}")

    # 4. Stagnation detection — notification only (does not touch the board)
    try:
        check_stagnation(client, delivery_fw)
    except Exception as e:
        log_event("error", msg=f"stagnation check failed: {e}")

    # 5. 验收退回检测与重做（只读看板；平台写入走既有回写函数）
    try:
        check_rejections(client, reqs, roster, policy, delivery_fw)
    except Exception as e:
        log_event("error", msg=f"rejection check failed: {e}")

    # 6. Writeback delivered
    # Check all requirements that might be all-done
    # (simplified: scan existing tasks for done patterns)
    _check_delivered(client)

    elapsed_ms = (time.time() - t0) * 1000
    log_event(
        "tick",
        duration_ms=elapsed_ms,
        planned=planned,
        human=human,
        writebacks_pending=writebacks_pending,
    )

    # E7-style: warn if tick > 60s
    if elapsed_ms > 60000:
        log_event("warn", msg=f"tick took {elapsed_ms:.0f}ms (>60000)")


# ── S7: Flow comment fallback (v1.2 §5) ──────────────────────────────────
# Only used when model fails to produce a valid decision twice.
# When model gives a valid decision, its summary is used verbatim.
S7_FALLBACK_PLANNING = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
S7_FALLBACK_BLOCKED = "[Talos] 需人工介入：该任务自动执行未能完成，技术人员会在看板上处理。"


def plan_requirement(
    client: SchedulerFlowClient,
    requirement: dict,
    roster: list[dict],
    issue_type: str = "",
    delivery_fw: Any = None,
    rejection: Optional[dict] = None,
    round_no: int = 0,
) -> str:
    """Plan one requirement (设计 §3.2). Returns 'plan' | 'human'.

    rejection / round_no 非默认值时表示验收退回后的重做：信封带上退回意见，
    任务幂等键使用 #rN 后缀，回写标记按轮次独立。
    """
    identifier = requirement.get("identifier", "")
    clarification = delivery_fw.clarification if delivery_fw is not None else None

    # list_issues doesn't return 'url'; fetch full issue to get platform_url.
    # R19 (v1.4 §3.2): only take 'url' from get_issue, don't replace attachments
    # (get_issue returns contentType=null, which breaks repo identification).
    if not requirement.get("url"):
        full_issue = run_async(client.get_issue_full(identifier))
        requirement["url"] = full_issue.get("url", "")

    bindings = extract_bindings(requirement, FLOW_TEAM)
    existing = get_existing_tasks(identifier)

    delivery = (delivery_fw.inject_for_event("new_requirement", issue_type)
                if delivery_fw else None)
    env = build_envelope(
        event="new_requirement",
        requirement=requirement,
        bindings=bindings,
        roster=roster,
        existing_tasks=existing,
        delivery=delivery,
        rejection=rejection,
    )

    # Call model
    decision = call_model(env)

    # R1: model unavailable → skip, don't create placeholder or write Flow
    if decision.get("_model_unavailable"):
        log_event("model_unavailable", platform_id=identifier,
                  error_category=decision.get("error_category", "unknown"))
        _register_model_failure(decision.get("error_category", "unknown"))
        return ""

    # S7 (v1.2 §5): parse failed → retry once; still failed → fallback
    if decision.get("_parse_failed"):
        log_event("rejected", platform_id=identifier, rule="parse_error",
                  detail=decision.get("reason", ""))
        decision = call_model(env, retry_error=decision.get("reason", "parse error"))
        if decision.get("_model_unavailable"):
            log_event("model_unavailable", platform_id=identifier,
                      error_category=decision.get("error_category", "unknown"))
            _register_model_failure(decision.get("error_category", "unknown"))
            return ""
        if decision.get("_parse_failed"):
            # Two parse failures → fallback comment (v1.2 §5)
            _clear_model_failure()
            log_event("placeholder", platform_id=identifier, category="parse_error", retry=True)
            placeholder_id = _create_placeholder(client, identifier, requirement,
                                category="parse_error",
                                summary="调度器两次输出均无法解析",
                                needed="请人工拆解此需求")
            # Flow comment = fallback text verbatim via writeback_needs_human
            writeback_needs_human(client, identifier, placeholder_id,
                                summary="", needed="",
                                raw_body=S7_FALLBACK_PLANNING)
            return "human"

    # Model responded → clear failure timer
    _clear_model_failure()

    # Validate
    try:
        validate(decision, env, clarification)
    except ValidationError as e:
        log_event("rejected", platform_id=identifier, rule=e.rule, detail=e.detail)
        # Retry once with failure feedback
        env_retry = dict(env)
        env_retry["_validation_error"] = str(e)
        decision = call_model(env, retry_error=str(e))

        # R1: check model unavailable on retry
        if decision.get("_model_unavailable"):
            log_event("model_unavailable", platform_id=identifier,
                      error_category=decision.get("error_category", "unknown"))
            _register_model_failure(decision.get("error_category", "unknown"))
            return ""

        _clear_model_failure()

        try:
            validate(decision, env, clarification)
        except ValidationError as e2:
            log_event("rejected", platform_id=identifier, rule=e2.rule, detail=e2.detail, retry=True)
            placeholder_id = _create_placeholder(client, identifier, requirement,
                                category="调度器输出无效",
                                summary=f"调度器两次输出均未通过校验：{e2.rule}",
                                needed="请人工拆解此需求")
            log_event("placeholder", platform_id=identifier, category="调度器输出无效")
            # S7 (v1.2 §5): two validation failures → fallback comment
            writeback_needs_human(client, identifier, placeholder_id,
                                summary="", needed="",
                                raw_body=S7_FALLBACK_PLANNING)
            return "human"

    # Execute decision
    if decision.get("decision") == "plan":
        if clarification is None:
            log_event("clarification_rules_missing", platform_id=identifier)
            summary = "交付主框架未加载，缺少澄清分级规则，系统没有直接开工"
            needed = "请检查交付主框架配置后再试"
            placeholder_id = _create_placeholder(client, identifier, requirement,
                                category="clarification_rules_missing",
                                summary=summary, needed=needed)
            writeback_needs_human(client, identifier, placeholder_id,
                                  summary, needed)
            return "human"

        stop_ids = _stop_action_ids(decision, clarification)
        if stop_ids:
            summary, needed = _clarification_stop_text(clarification, stop_ids)
            log_event("clarification_stop", platform_id=identifier,
                      actions=stop_ids)
            placeholder_id = _create_placeholder(client, identifier, requirement,
                                category="clarification_stop",
                                summary=summary, needed=needed)
            writeback_needs_human(client, identifier, placeholder_id,
                                  summary, needed)
            return "human"

        if round_no >= 1:
            tasks = _create_tasks(client, identifier, requirement, decision,
                                  bindings, round_no=round_no,
                                  issue_type=issue_type)
        else:
            # 首次规划保持原有调用形态，行为不变。
            tasks = _create_tasks(client, identifier, requirement, decision,
                                  bindings, issue_type=issue_type)
        wb_key = f"{identifier}#r{round_no}" if round_no >= 1 else None
        writeback_planned(client, identifier, tasks[0]["task_id"] if tasks else "",
                          tasks, decision.get("reason", ""), key=wb_key)
        log_event("planned", platform_id=identifier, task_count=len(tasks),
                  round_no=round_no)
        if round_no >= 1:
            log_event("replanned", platform_id=identifier, round=round_no,
                      task_count=len(tasks))
        return "plan"
    elif decision.get("decision") == "human":
        hi = decision.get("human_intervention", {})
        placeholder_id = _create_placeholder(client, identifier, requirement,
                            category=hi.get("category", ""),
                            summary=hi.get("summary", ""),
                            needed=hi.get("needed_from_human", ""))
        writeback_needs_human(client, identifier, placeholder_id,
                              hi.get("summary", ""), hi.get("needed_from_human", ""))
        log_event("placeholder", platform_id=identifier, category=hi.get("category", ""))
        return "human"
    else:
        # discard only for proposed_subtask, shouldn't happen here
        return "human"


def call_model(envelope: dict, retry_error: Optional[str] = None) -> dict:
    """Call the LLM with the envelope (设计 §3.4). Returns parsed JSON.

    R1 (v1.1): On connection errors, TLS failures, timeouts, HTTP 5xx, or
    HTTP 429, returns {"_model_unavailable": True, "error_category": ...}
    instead of a human decision. The caller skips the requirement.
    """
    import urllib.request
    import urllib.error
    import ssl

    model = SCHEDULER_MODEL or MODEL
    base_url = MODEL_BASE_URL
    api_key = os.environ.get(MODEL_KEY_ENV, "")

    if not model or not base_url:
        log_event("error", msg="model config missing")
        return {"schema": 1, "event": envelope.get("event"), "platform_id": envelope["requirement"]["platform_id"],
                "decision": "human", "reason": "模型配置缺失",
                "tasks": [],
                "human_intervention": {"category": "no_component",
                                       "summary": "调度器模型未配置", "needed_from_human": "配置模型"}}

    prompt = PROMPT_PATH.read_text(encoding="utf-8") if PROMPT_PATH.exists() else ""

    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": json.dumps(envelope, ensure_ascii=False)},
    ]
    if retry_error:
        messages.append({"role": "assistant", "content": "{invalid}"})
        messages.append({"role": "user", "content": f"上次输出校验失败：{retry_error}。请修正后重新输出。"})

    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 4096,
    }).encode()

    url = f"{base_url}/chat/completions"
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")

    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=MODEL_TIMEOUT) as resp:
            result = json.loads(resp.read())
        elapsed_ms = (time.time() - t0) * 1000
        usage = result.get("usage", {})
        content = result["choices"][0]["message"]["content"]

        # Save decision audit trail (§9)
        _save_decision(envelope["requirement"]["platform_id"], content)

        # Parse JSON from content (strip markdown fence if present)
        try:
            decision = _parse_json_response(content)
        except (json.JSONDecodeError, KeyError, IndexError) as e:
            elapsed_ms = (time.time() - t0) * 1000
            log_event("model_call", duration_ms=elapsed_ms,
                      prompt_tokens=usage.get("prompt_tokens", 0),
                      completion_tokens=usage.get("completion_tokens", 0),
                      retry=bool(retry_error), outcome="parse_error")
            log_event("error", msg=f"model response parse failed: {e}")
            # Build detailed retry message with line/column and offending line
            if isinstance(e, json.JSONDecodeError) and e.doc:
                lines = e.doc.split("\n")
                line_text = lines[e.lineno - 1] if e.lineno and e.lineno <= len(lines) else "(line not available)"
                retry_msg = (f"第 {e.lineno} 行第 {e.colno} 列解析失败，"
                             f"该行原文是「{line_text}」，"
                             f"字符串内可能有未转义的英文双引号，请改用「」后重新输出完整 JSON。")
            else:
                retry_msg = f"模型输出解析失败: {e}"
            return {"_parse_failed": True,
                    "schema": 1, "event": envelope.get("event"),
                    "platform_id": envelope["requirement"]["platform_id"],
                    "decision": "human", "reason": retry_msg,
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "调度器模型输出无法解析", "needed_from_human": "检查模型输出格式"}}

        log_event("model_call", duration_ms=elapsed_ms,
                  prompt_tokens=usage.get("prompt_tokens", 0),
                  completion_tokens=usage.get("completion_tokens", 0),
                  retry=bool(retry_error),
                  outcome="ok")
        return decision
    except ssl.SSLError as e:
        log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                  retry=bool(retry_error), outcome="unavailable",
                  error_category="tls")
        log_event("error", msg=f"model call TLS failed: {e}")
        return {"_model_unavailable": True, "error_category": "tls"}
    except TimeoutError as e:
        log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                  retry=bool(retry_error), outcome="unavailable",
                  error_category="timeout")
        log_event("error", msg=f"model call timeout: {e}")
        return {"_model_unavailable": True, "error_category": "timeout"}
    except urllib.error.HTTPError as e:
        code = e.code
        if code == 429:
            log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                      retry=bool(retry_error), outcome="unavailable",
                      error_category="http_429")
            log_event("error", msg=f"model call HTTP 429: {e}")
            return {"_model_unavailable": True, "error_category": "http_429"}
        if 500 <= code < 600:
            log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                      retry=bool(retry_error), outcome="unavailable",
                      error_category="http_5xx")
            log_event("error", msg=f"model call HTTP {code}: {e}")
            return {"_model_unavailable": True, "error_category": "http_5xx"}
        # Other HTTP errors (4xx except 429) — treat as connection error
        log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                  retry=bool(retry_error), outcome="unavailable",
                  error_category="connection_error")
        log_event("error", msg=f"model call HTTP {code}: {e}")
        return {"_model_unavailable": True, "error_category": "connection_error"}
    except (ConnectionError, OSError) as e:
        log_event("model_call", duration_ms=(time.time() - t0) * 1000,
                  retry=bool(retry_error), outcome="unavailable",
                  error_category="connection_error")
        log_event("error", msg=f"model call connection failed: {e}")
        return {"_model_unavailable": True, "error_category": "connection_error"}


# ── R1: Model failure tracking (§3.4 v1.1) ────────────────────────────────

_model_failure_start: Optional[float] = None
_model_failure_warned: bool = False


def _register_model_failure(error_category: str, now_fn=time.time) -> None:
    """Record a model failure; warn once after 300s of continuous failure."""
    global _model_failure_start, _model_failure_warned

    now = now_fn()
    if _model_failure_start is None:
        _model_failure_start = now
        _model_failure_warned = False

    elapsed = now - _model_failure_start
    if elapsed >= 300 and not _model_failure_warned:
        log_event("warn", msg="model unavailable for 300s",
                  error_category=error_category)
        _model_failure_warned = True


def _clear_model_failure() -> None:
    """Clear model failure tracking after recovery."""
    global _model_failure_start, _model_failure_warned
    _model_failure_start = None
    _model_failure_warned = False


def handle_blocked(
    client: SchedulerFlowClient,
    task: dict,
    roster: list[dict],
) -> None:
    """Handle a blocked task — translate problems to business language (§3.6)."""
    task_id = task["id"]
    # Extract platform_id from binding block
    body = task.get("body", "")
    platform_id = _extract_platform_id_from_body(body)

    if not platform_id:
        log_event("warn", msg=f"blocked task {task_id} has no platform_id in body")
        return

    # 同一阻塞事件只处理一次：回写完成后不再逐轮调用模型。
    from talos.scheduler.board import has_writeback_marker

    event_id = get_latest_block_event_id(task_id)
    wb_key = str(event_id) if event_id else platform_id
    if has_writeback_marker(task_id, "blocked", wb_key):
        return

    # Build blocked envelope
    env = build_envelope(
        event="blocked_task",
        requirement={"identifier": platform_id, "title": task.get("title", ""), "description": ""},
        bindings={"tenant": FLOW_TEAM, "platform_id": platform_id},
        roster=roster,
        existing_tasks=[],
        blocked={
            "task_id": task_id,
            "title": task.get("title", ""),
            "skill": "",
            "runs": 0,
            "reason_kind": "contract_unmet",
            "problems": _extract_problems_from_body(body),
            "comments": [],
        },
    )

    decision = call_model(env)

    # R1: model unavailable → skip
    if decision.get("_model_unavailable"):
        log_event("model_unavailable", platform_id=platform_id,
                  error_category=decision.get("error_category", "unknown"))
        _register_model_failure(decision.get("error_category", "unknown"))
        return

    # S7 (v1.2 §5): parse failed → retry once; still failed → fallback
    if decision.get("_parse_failed"):
        log_event("rejected", platform_id=platform_id, rule="parse_error",
                  detail=decision.get("reason", ""))
        decision = call_model(env, retry_error=decision.get("reason", "parse error"))
        if decision.get("_model_unavailable"):
            log_event("model_unavailable", platform_id=platform_id,
                      error_category=decision.get("error_category", "unknown"))
            _register_model_failure(decision.get("error_category", "unknown"))
            return
        if decision.get("_parse_failed"):
            # Two parse failures → fallback comment (v1.2 §5)
            _clear_model_failure()
            event_id = get_latest_block_event_id(task_id)
            writeback_blocked(client, platform_id, task_id,
                            event_id=str(event_id) if event_id else None,
                            raw_body=S7_FALLBACK_BLOCKED)
            return

    _clear_model_failure()

    # blocked_task always → human (V2)
    if decision.get("decision") != "human":
        # Force human
        decision["decision"] = "human"
        decision["tasks"] = []
        decision["human_intervention"] = {
            "category": "blocked",
            "summary": "任务被阻塞，需要人工介入",
            "needed_from_human": "查看任务详情",
        }

    # v1.3 §3.6: blocked uses kind=blocked, key=event_id (not needs_human)
    hi = decision.get("human_intervention", {})
    event_id = get_latest_block_event_id(task_id)
    body = f"[Talos] 需人工介入：{hi.get('summary', '')}；需要：{hi.get('needed_from_human', '')}"
    writeback_blocked(client, platform_id, task_id,
                      event_id=str(event_id) if event_id else None,
                      raw_body=body)


def handle_proposal(
    client: SchedulerFlowClient,
    task: dict,
    roster: list[dict],
    delivery_fw: Any = None,
) -> None:
    """Handle an instance-proposed subtask (§3.7)."""
    task_id = task["id"]
    body = task.get("body", "")
    clarification = delivery_fw.clarification if delivery_fw is not None else None
    own_bindings = parse_binding_block(body)
    proposal_of = own_bindings.get("proposal_of") or _extract_field_from_body(
        body, "proposal_of")

    # Merge bindings: parent task first, proposal's own values override.
    bindings: dict[str, str] = {}
    parent = get_task(proposal_of) if proposal_of else None
    if parent:
        parent_bindings = parse_binding_block(parent.get("body", "") or "")
        for field in _PROPOSAL_BINDING_FIELDS:
            value = parent_bindings.get(field)
            if value:
                bindings[field] = value
    for field in _PROPOSAL_BINDING_FIELDS:
        value = own_bindings.get(field) or _extract_field_from_body(body, field)
        if value:
            bindings[field] = value
    bindings.setdefault("tenant", FLOW_TEAM)

    platform_id = bindings.get("platform_id", "")
    if not platform_id:
        log_event("warn", msg=f"proposal task {task_id} has no platform_id")
        return

    env = build_envelope(
        event="proposed_subtask",
        requirement={"identifier": platform_id, "title": task.get("title", ""), "description": body},
        bindings=bindings,
        roster=roster,
        existing_tasks=get_existing_tasks(platform_id),
        delivery=(delivery_fw.inject_for_event("proposed_subtask")
                  if delivery_fw else None),
        proposal={
            "from_task_id": proposal_of or task_id,
            "title": task.get("title", ""),
            "body": body,
            "suggested_skills": [],
        },
    )

    decision = call_model(env)

    # R1: model unavailable → skip
    if decision.get("_model_unavailable"):
        log_event("model_unavailable", platform_id=platform_id,
                  error_category=decision.get("error_category", "unknown"))
        _register_model_failure(decision.get("error_category", "unknown"))
        return

    # S7 (v1.2 §5): parse failed → retry once; still failed → fallback
    if decision.get("_parse_failed"):
        log_event("rejected", platform_id=platform_id, rule="parse_error",
                  detail=decision.get("reason", ""))
        decision = call_model(env, retry_error=decision.get("reason", "parse error"))
        if decision.get("_model_unavailable"):
            log_event("model_unavailable", platform_id=platform_id,
                      error_category=decision.get("error_category", "unknown"))
            _register_model_failure(decision.get("error_category", "unknown"))
            return
        if decision.get("_parse_failed"):
            # Two parse failures → archive proposal, write fallback on parent requirement
            # v1.2 §3.7: do NOT create #0 placeholder; write back on parent task
            _clear_model_failure()
            _archive_task(task_id)
            # Write fallback to parent requirement via writeback_needs_human
            # v1.3 §5: key=提案任务号 (task_id), not platform_id
            writeback_needs_human(client, platform_id, task_id,
                                summary="", needed="",
                                raw_body=S7_FALLBACK_PLANNING,
                                key=task_id)
            return

    _clear_model_failure()

    try:
        validate(decision, env, clarification)
    except ValidationError as e:
        log_event("rejected", platform_id=platform_id, rule=e.rule, detail=e.detail)
        # Retry once
        decision = call_model(env, retry_error=str(e))
        if decision.get("_model_unavailable"):
            log_event("model_unavailable", platform_id=platform_id,
                      error_category=decision.get("error_category", "unknown"))
            _register_model_failure(decision.get("error_category", "unknown"))
            return
        _clear_model_failure()
        try:
            validate(decision, env, clarification)
        except ValidationError as e2:
            # Two failures → archive proposal, write fallback
            # v1.2 §3.7: do NOT create #0 placeholder; write back on parent task
            log_event("rejected", platform_id=platform_id, rule=e2.rule, detail=e2.detail, retry=True)
            _archive_task(task_id)
            # v1.3 §5: key=提案任务号 (task_id)
            writeback_needs_human(client, platform_id, task_id,
                                summary="", needed="",
                                raw_body=S7_FALLBACK_PLANNING,
                                key=task_id)
            return

    d = decision.get("decision")
    if d == "plan":
        if clarification is None:
            log_event("clarification_rules_missing", platform_id=platform_id)
            summary = "交付主框架未加载，缺少澄清分级规则，系统没有直接开工"
            needed = "请检查交付主框架配置后再试"
            _archive_task(task_id)
            writeback_needs_human(client, platform_id, task_id,
                                  summary, needed, key=task_id)
            return

        stop_ids = _stop_action_ids(decision, clarification)
        if stop_ids:
            summary, needed = _clarification_stop_text(clarification, stop_ids)
            log_event("clarification_stop", platform_id=platform_id,
                      actions=stop_ids)
            _archive_task(task_id)
            writeback_needs_human(client, platform_id, task_id,
                                  summary, needed, key=task_id)
            return

        # Create formal task, archive proposal
        # v1.3 R12: idempotency_key = <pid>#p<proposal_task_id>
        _create_tasks(client, platform_id, {"identifier": platform_id}, decision,
                      bindings,
                      proposal_task_id=task_id,
                      issue_type=bindings.get("issue_type", ""))
        _archive_task(task_id)
        log_event("planned", platform_id=platform_id, source="proposal")
    elif d == "discard":
        _archive_task(task_id)
        _comment_task(task_id, f"[调度器] 提案已归档：{decision.get('reason', '')}")
    elif d == "human":
        _archive_task(task_id)
        hi = decision.get("human_intervention", {})
        # v1.3 §5: key=提案任务号 (task_id)
        writeback_needs_human(client, platform_id, task_id,
                              hi.get("summary", ""), hi.get("needed_from_human", ""),
                              key=task_id)


# ── Helpers ──────────────────────────────────────────────────────────────

def _parse_json_response(content: str) -> dict:
    """Parse JSON from LLM response, stripping markdown fence if present."""
    content = content.strip()
    if content.startswith("```"):
        # Strip ```json or ``` fence
        lines = content.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        content = "\n".join(lines)
    return json.loads(content)


def _save_decision(platform_id: str, content: str) -> None:
    """Save decision audit trail (§9)."""
    DECISIONS_DIR.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    path = DECISIONS_DIR / f"{platform_id}-{ts}.json"
    path.write_text(content, encoding="utf-8")


def _get_conn():
    """Get a kanban DB connection for kernel API calls."""
    import sqlite3
    from talos.scheduler.constants import KANBAN_DB
    if KANBAN_DB is None:
        raise RuntimeError("KANBAN_DB not configured")
    conn = sqlite3.connect(str(KANBAN_DB))
    conn.row_factory = sqlite3.Row
    return conn


def _stop_action_ids(decision: dict, clarification) -> list[str]:
    """本次决策命中的 stop 动作类，按配置顺序返回（跨任务取并集）。"""
    if clarification is None:
        return []
    used: set[str] = set()
    for task in decision.get("tasks", []) or []:
        actions = task.get("actions") or []
        if isinstance(actions, list):
            used.update(a for a in actions if isinstance(a, str))
    return [action.id for action in clarification.actions.values()
            if action.id in used and action.verdict == "stop"]


def _clarification_stop_text(clarification, stop_ids: list[str]) -> tuple[str, str]:
    """把命中的 stop 动作翻译成平台上的业务语言。"""
    labels = clarification.stop_labels(stop_ids)
    summary = f"该需求会{'、'.join(labels)}，系统没有直接开工"
    needed = "请确认是否允许这些动作，或把需求收窄到可自动执行的部分"
    return summary, needed


def _create_tasks(
    client: SchedulerFlowClient,
    platform_id: str,
    requirement: dict,
    decision: dict,
    bindings: dict,
    proposal_task_id: Optional[str] = None,
    round_no: int = 0,
    issue_type: str = "",
) -> list[dict]:
    """Create tasks on the board (设计 §3.5). Returns list of created task dicts.

    When proposal_task_id is set (§3.7), idempotency_key uses
    '<platform_id>#p<proposal_task_id>' (v1.3 R12) instead of '<platform_id>#<n>'.
    When round_no ≥ 1 (验收退回重做), keys use '<pid>#r<N>' / '<pid>#r<N>-K'.

    ``issue_type`` 非空时写进绑定块（tenant 之后），供执行器做类型化验证。
    非法值（含换行、空格、大写等）省略该行并记 warn，绝不让脏值进入绑定块。
    """
    from hermes_cli.kanban_db import create_task

    # 事项类型先校验一次：合法才写进每个任务的绑定块，非法只记一条 warn。
    issue_type_line = ""
    if issue_type:
        if _ISSUE_TYPE_RE.match(issue_type):
            issue_type_line = f"issue_type: {issue_type}"
        else:
            log_event("warn", platform_id=platform_id,
                      msg="issue_type 非法，已省略该绑定行",
                      issue_type=repr(issue_type))

    tasks_out = []
    decision_tasks = decision.get("tasks", [])

    # Topological sort by depends_on
    sorted_tasks = _topo_sort(decision_tasks)

    key_to_task_id: dict[str, str] = {}
    conn = _get_conn()
    try:
        for n, task in enumerate(sorted_tasks, 1):
            # Build binding block
            binding_lines = ["---talos---"]
            binding_lines.append(f"platform_id: {platform_id}")
            if "platform_url" in bindings:
                binding_lines.append(f"platform_url: {bindings['platform_url']}")
            if "repo" in bindings:
                binding_lines.append(f"repo: {bindings['repo']}")
            binding_lines.append(f"tenant: {bindings.get('tenant', FLOW_TEAM)}")
            # 事项类型：位置固定在 tenant 之后、结尾 --- 之前。
            if issue_type_line:
                binding_lines.append(issue_type_line)
            # proposal_of if applicable
            binding_lines.append("---")

            binding_block = "\n".join(binding_lines)
            body = f"{binding_block}\n\n{task.get('body', '')}"

            # Map depends_on keys to task IDs
            parents = [key_to_task_id[k] for k in task.get("depends_on", []) if k in key_to_task_id]

            # v1.3 R12: proposal tasks use <pid>#p<proposal_task_id>
            if proposal_task_id is not None:
                idempotency_key = f"{platform_id}#p{proposal_task_id}"
            elif round_no >= 1:
                idempotency_key = (f"{platform_id}#r{round_no}" if n == 1
                                   else f"{platform_id}#r{round_no}-{n}")
            else:
                idempotency_key = f"{platform_id}#{n}"

            task_id = create_task(
                conn,
                title=task.get("title", ""),
                body=body,
                assignee="default",
                skills=[task.get("skill", "")],
                max_retries=task.get("max_retries", 2),
                priority=task.get("priority"),
                tenant=bindings.get("tenant", FLOW_TEAM),
                parents=parents,
                idempotency_key=idempotency_key,
                created_by=SCHEDULER_AUTHOR,
            )

            key = task.get("key", f"t{n}")
            key_to_task_id[key] = task_id

            tasks_out.append({
                "task_id": task_id,
                "title": task.get("title", ""),
                "key": key,
                "assumptions": task.get("assumptions") or [],
            })
    finally:
        conn.close()

    # 每个任务恰好一条开工前假设评论；连接已关闭，读写在独立连接上。
    for item in tasks_out:
        assumptions = item.get("assumptions") or []
        if not assumptions:
            continue
        marker = "[调度器] 开工前假设（可否决）"
        if any(comment.startswith(marker)
               for comment in get_task_comments(item["task_id"])):
            continue
        lines = [marker]
        lines.extend(f"- {assumption}" for assumption in assumptions)
        lines.append("若这些假设与实际不符，请在本任务下指出「否决」及原因。")
        _comment_task(item["task_id"], "\n".join(lines))
        log_event("assumption_posted", platform_id=platform_id,
                  task_id=item["task_id"], count=len(assumptions))

    return tasks_out


def _create_placeholder(
    client: SchedulerFlowClient,
    platform_id: str,
    requirement: dict,
    category: str,
    summary: str,
    needed: str,
) -> str:
    """Create a human intervention placeholder task (§3.3). Returns task_id.

    v1.4 R17: After creating the placeholder, compute the content fingerprint
    and write it as a kanban comment: [调度器] 需求指纹 <hex>
    """
    from hermes_cli.kanban_db import create_task

    binding_block = f"""---talos---
platform_id: {platform_id}
tenant: {FLOW_TEAM}
---"""

    body = f"{binding_block}\n\n## 需人工介入\n\n**类别**: {category}\n\n**原因**: {summary}\n\n**需要**: {needed}"

    conn = _get_conn()
    try:
        task_id = create_task(
            conn,
            title=f"[需人工] {requirement.get('title', platform_id)}",
            body=body,
            assignee=None,
            skills=[],
            max_retries=0,
            idempotency_key=f"{platform_id}#0",
            initial_status="blocked",
            created_by=SCHEDULER_AUTHOR,
        )
    finally:
        conn.close()

    # v1.4 R17: write content fingerprint as a comment on the placeholder
    fp = compute_fingerprint(requirement)
    _comment_task(task_id, f"[调度器] 需求指纹 {fp}")
    log_event("fingerprint_written", platform_id=platform_id)

    return task_id


def _topo_sort(tasks: list[dict]) -> list[dict]:
    """Topological sort tasks by depends_on."""
    task_map = {t.get("key", f"t{i}"): t for i, t in enumerate(tasks)}
    visited: set[str] = set()
    result: list[dict] = []

    def visit(key: str):
        if key in visited:
            return
        visited.add(key)
        task = task_map.get(key)
        if task:
            for dep in task.get("depends_on", []):
                visit(dep)
            result.append(task)

    for i, task in enumerate(tasks):
        visit(task.get("key", f"t{i}"))

    return result


def _extract_platform_id_from_body(body: str) -> str:
    """Extract platform_id from a binding block in task body."""
    return _extract_field_from_body(body, "platform_id")


def _extract_field_from_body(body: str, field: str) -> str:
    """Extract a field from a ---talos--- binding block."""
    if "---talos---" not in body:
        return ""
    start = body.find("---talos---") + len("---talos---")
    end = body.find("---", start)
    if end < 0:
        end = len(body)
    block = body[start:end]
    for line in block.strip().split("\n"):
        line = line.strip()
        if line.startswith(f"{field}:"):
            return line[len(f"{field}:"):].strip()
    return ""


def _extract_problems_from_body(body: str) -> list[str]:
    """Extract problem descriptions from a blocked task body."""
    # Simple extraction: look for lines starting with - under problems section
    problems = []
    for line in body.split("\n"):
        line = line.strip()
        if line.startswith("- ") and not line.startswith("- -"):
            problems.append(line[2:])
    return problems


def _archive_task(task_id: str) -> None:
    """Archive a task (for proposal handling)."""
    from hermes_cli.kanban_db import archive_task
    try:
        conn = _get_conn()
        try:
            archive_task(conn, task_id)
        finally:
            conn.close()
    except Exception as e:
        log_event("error", msg=f"failed to archive task {task_id}: {e}")


def _comment_task(task_id: str, body: str) -> None:
    """Add a comment to a task."""
    from hermes_cli.kanban_db import add_comment
    try:
        conn = _get_conn()
        try:
            add_comment(conn, task_id, SCHEDULER_AUTHOR, body)
        finally:
            conn.close()
    except Exception as e:
        log_event("error", msg=f"failed to comment task {task_id}: {e}")


def _replay_writebacks(client: SchedulerFlowClient, platform_id: str) -> None:
    """Replay pending writebacks for a requirement (I19 v1.2).

    Covers four kinds: planned, needs_human, blocked, delivered.

    For each task belonging to this requirement:
    1. Skip if "已回写" marker exists (already done).
    2. Look for a "待回写 <kind> <platform_id>: <text>" pending comment.
    3. If found, replay the exact text to Flow, then write "已回写" marker.

    The pending comment stores the full Flow comment text from the first
    attempt, so replay content is always identical to the original.
    """
    from talos.scheduler.board import (
        get_placeholder_task,
        get_existing_tasks,
        has_writeback_marker,
    )
    from talos.scheduler.writeback import _get_pending_writeback, _get_all_pending_writebacks, replay_comment

    # Candidate tasks: #0 placeholder + #1+ real tasks
    candidates: list[tuple[str, str]] = []  # (task_id, kind)

    placeholder = get_placeholder_task(platform_id)
    if placeholder:
        # Placeholder (#0) needs_human uses key=platform_id (需求号)
        if not has_writeback_marker(placeholder["id"], "needs_human", platform_id):
            candidates.append((placeholder["id"], "needs_human"))

    # Real tasks can have planned, delivered, needs_human, or blocked pending
    for t in get_existing_tasks(platform_id):
        tid = t.get("task_id") or t.get("id", "")
        if not tid:
            continue
        for kind in ("planned", "delivered"):
            if not has_writeback_marker(tid, kind, platform_id):
                candidates.append((tid, kind))
        # needs_human on real tasks: key may be task_id (proposal) or platform_id
        nh_pendings = _get_all_pending_writebacks(tid, "needs_human")
        for nh_key, pending_text in nh_pendings:
            try:
                writeback_needs_human(client, platform_id, tid,
                                    summary="", needed="", raw_body=pending_text,
                                    key=nh_key)
                log_event("writeback_ok", writeback_kind="needs_human",
                         platform_id=platform_id, replay=True)
            except Exception as e:
                log_event("writeback_failed", writeback_kind="needs_human",
                         platform_id=platform_id, error=str(e), replay=True)
        # blocked uses event_id as key, scan all pending (v1.3 §3.6)
        blocked_pendings = _get_all_pending_writebacks(tid, "blocked")
        for event_key, pending_text in blocked_pendings:
            try:
                replay_comment(client, platform_id, tid, "blocked",
                               event_key, pending_text)
            except Exception as e:
                log_event("writeback_failed", writeback_kind="blocked",
                         platform_id=platform_id, event_id=event_key,
                         error=str(e), replay=True)

    for task_id, kind in candidates:
        pending = _get_pending_writeback(task_id, kind, platform_id)
        if pending is None:
            continue  # No pending comment for this kind

        # Replay: write the exact same text to Flow
        try:
            if kind == "needs_human":
                # needs_human also tries label
                writeback_needs_human(client, platform_id, task_id,
                                    summary="", needed="", raw_body=pending)
            elif kind == "planned":
                replay_comment(client, platform_id, task_id, "planned",
                               platform_id, pending)
            elif kind == "delivered":
                replay_comment(client, platform_id, task_id, "delivered",
                               platform_id, pending)
        except Exception as e:
            log_event("writeback_failed", writeback_kind=kind,
                     platform_id=platform_id, error=str(e), replay=True)


def _read_artifacts_from_summary(summary: str) -> list[dict]:
    """Parse the '已验证制品：' block from a task run summary.

    E6 (finalize.py) appends this block using format_artifacts_block():
        已验证制品：
        分支: <repo>/-/tree/<branch>
        流水线: <web_url>
        附件: <title>（<id>）

    Returns a list of artifact dicts with kind/name/title/repo/branch/web_url/id.
    Returns empty list if the block is missing or empty.
    """
    if not summary or "已验证制品" not in summary:
        return []

    artifacts = []
    parts = summary.split("已验证制品：", 1)
    if len(parts) < 2:
        return []

    block = parts[1].strip()
    for line in block.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("分支:"):
            url = line[len("分支:"):].strip()
            if "/-/tree/" in url:
                repo, branch = url.rsplit("/-/tree/", 1)
                artifacts.append({
                    "kind": "git_branch",
                    "repo": repo,
                    "branch": branch,
                })
        elif line.startswith("流水线:"):
            url = line[len("流水线:"):].strip()
            artifacts.append({
                "kind": "pipeline",
                "web_url": url,
            })
        elif line.startswith("附件:"):
            rest = line[len("附件:"):].strip()
            # Format: title（id） or just title
            title = rest
            aid = ""
            if rest.endswith("）") and "（" in rest:
                idx = rest.rfind("（")
                title = rest[:idx]
                aid = rest[idx + 1:-1]  # between （ and ）
            artifacts.append({
                "kind": "platform_attachment",
                "title": title,
                "name": title,
                "id": aid,
            })
    return artifacts


def _check_delivered(client: SchedulerFlowClient) -> None:
    """Check if any requirements are all-done and need delivered writeback.

    Reads artifacts from task_runs.summary (E6 writes '已验证制品：' block).
    Does NOT read executor archive directories.
    """
    from talos.scheduler.board import _connect
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT DISTINCT substr(idempotency_key, 1, instr(idempotency_key, '#') - 1) as pid "
            "FROM tasks WHERE idempotency_key LIKE '%#%' AND idempotency_key NOT LIKE '%#0' "
            "AND created_by = ?",
            (SCHEDULER_AUTHOR,)
        ).fetchall()
        conn.close()

        for row in rows:
            pid = row["pid"]
            if not pid or not requirements_all_done(pid):
                continue
            # 只汇总当前轮的制品；旧轮任务保留在看板上，不并入本次交付。
            tasks = get_round_tasks(pid)
            scoped = current_round_tasks(tasks, pid)
            anchor = delivery_anchor(scoped)
            if not scoped or anchor is None:
                continue

            all_artifacts = []
            missing = []
            for t in scoped:
                summary = t.get("last_summary") or ""
                if summary:
                    arts = _read_artifacts_from_summary(summary)
                    if arts:
                        all_artifacts.extend(arts)
                    else:
                        missing.append(t["id"])
                else:
                    missing.append(t["id"])

            if missing:
                # 二.1: check if alert already written for this requirement
                from talos.scheduler.board import get_task_comments as _get_comments
                _task_id_for_alert = anchor["id"]
                _existing_comments = _get_comments(_task_id_for_alert)
                _alert_marker = "[调度器] 交付回写缺制品"
                if any(_alert_marker in c for c in _existing_comments):
                    # Alert already written — skip silently
                    continue
                # Check if 300s have passed since first failure
                # First failure time = earliest task completion time
                _first_done_ts = None
                for t in scoped:
                    _tconn = _connect()
                    _r = _tconn.execute(
                        "SELECT ended_at FROM task_runs WHERE task_id=? AND ended_at IS NOT NULL "
                        "ORDER BY ended_at ASC LIMIT 1",
                        (t["id"],)
                    ).fetchone()
                    _tconn.close()
                    if _r and _r["ended_at"]:
                        if _first_done_ts is None or _r["ended_at"] < _first_done_ts:
                            _first_done_ts = _r["ended_at"]
                if _first_done_ts is not None:
                    _elapsed = time.time() - _first_done_ts
                    if _elapsed >= 300:
                        # Write alert comment and stop retrying
                        from hermes_cli.kanban_db import add_comment as _add_comment
                        _alert_body = "[调度器] 交付回写缺制品，需人工核对"
                        try:
                            _aconn = _connect()
                            _add_comment(_aconn, _task_id_for_alert,
                                         SCHEDULER_AUTHOR, _alert_body)
                            _aconn.close()
                            log_event("warn", platform_id=pid,
                                      msg=f"writeback_delivered: alert written for missing artifacts after {int(_elapsed)}s")
                        except Exception as ae:
                            log_event("error", msg=f"failed to write delivered alert: {ae}")
                        continue
                log_event(
                    "error",
                    msg=f"writeback_delivered: tasks with no artifacts in summary: {missing}, "
                        f"skipping comment (will retry next tick)",
                    platform_id=pid,
                )
                continue

            writeback_delivered(client, pid, anchor["id"], all_artifacts)
    except Exception as e:
        log_event("error", msg=f"_check_delivered failed: {e}")
