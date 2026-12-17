"""调度器扫描状态过滤测试（2026-12-17 用户决策）。

用户决策：调度器每轮扫描 Flow 团队事项时，只排除「已完成」状态的事项，
其余状态（待规划、待开始、进行中、待验收）都保留并走原有策略路径。

行为契约：
  1. 待规划/待开始/待验收 → 照常进入规划流程
  2. 已完成（state.type=completed）→ 不进入规划、不建看板任务
  3. state 缺失或不是 dict → 视为未完成，照常处理
  4. 被剔除的事项不逐条刷日志，每轮最多一条汇总
"""

import sqlite3
from unittest.mock import patch

from tests.fixtures import SCHEMA_SQL

DEFECT_LABEL = {"id": "label_1791618251929638791", "name": "缺陷"}


def _setup_test_db(tmp_path):
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()
    return db_path


def _make_requirement(identifier, title, state):
    return {
        "identifier": identifier,
        "title": title,
        "description": f"实现 {title}",
        "state": state,
        "url": f"https://aidp.haier.net/issue/{identifier}",
        "labels": [DEFECT_LABEL],
        "attachments": [],
        "createdAt": "2026-12-17T08:00:00Z",
        "updatedAt": "2026-12-17T08:00:00Z",
    }


class FakeFlowClient:
    def __init__(self, issues):
        self.issues = issues
        self.comments = {}

    def list_issues_by_state_sync(self, team):
        return self.issues

    def save_comment_sync(self, identifier, body):
        self.comments.setdefault(identifier, []).append(body)

    def save_issue_labels_sync(self, identifier, labels):
        pass

    def create_issue_label_sync(self, name):
        pass

    def _call_tool_sync(self, tool_name, arguments):
        pass


def _human_decision(identifier):
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": identifier,
        "decision": "human",
        "reason": "无法自动处理",
        "tasks": [],
        "human_intervention": {
            "category": "no_component",
            "summary": "需要人工",
            "needed_from_human": "检查",
        },
    }


def _run_tick(fake_client, db_path, captured_events, model_calls):
    roster = [{"name": "talos-code-demo", "description": "code", "requires": ["repo"],
               "deliverables": ["git_branch"], "verification_source": "none", "credentials": []}]

    def fake_call_model(env, retry_error=None):
        pid = env["requirement"]["platform_id"]
        model_calls.append(pid)
        return _human_decision(pid)

    patches = [
        patch("talos.scheduler.constants.KANBAN_DB", db_path),
        patch("talos.scheduler.board.KANBAN_DB", db_path),
        patch("talos.scheduler.loop.call_model", fake_call_model),
        patch("talos.scheduler.loop.get_roster", lambda: roster),
        patch("talos.scheduler.loop.log_event",
              lambda kind, **kw: captured_events.append((kind, kw))),
    ]
    for p in patches:
        p.start()
    try:
        from talos.scheduler.loop import tick
        tick(fake_client)
    finally:
        for p in patches:
            p.stop()


def _board_task_count(db_path, identifier):
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE idempotency_key LIKE ? || '#%'",
        (identifier,)).fetchone()
    conn.close()
    return rows[0]


def test_only_completed_issues_are_excluded(tmp_path):
    """四条事项：待开始/待规划/待验收照常规划，已完成被剔除。"""
    db_path = _setup_test_db(tmp_path)
    client = FakeFlowClient([
        _make_requirement("X9EZE-1", "待开始事项",
                          {"name": "待开始", "type": "unstarted"}),
        _make_requirement("X9EZE-2", "待规划事项",
                          {"name": "待规划", "type": "backlog"}),
        _make_requirement("X9EZE-3", "待验收事项",
                          {"name": "待验收", "type": "started"}),
        _make_requirement("X9EZE-4", "已完成事项",
                          {"name": "已完成", "type": "completed"}),
    ])
    events = []
    model_calls = []
    _run_tick(client, db_path, events, model_calls)

    assert model_calls == ["X9EZE-1", "X9EZE-2", "X9EZE-3"], (
        f"仅未完成事项应进入规划，实际调用：{model_calls}")
    for pid in ("X9EZE-1", "X9EZE-2", "X9EZE-3"):
        assert _board_task_count(db_path, pid) == 1, f"{pid} 应照常建占位任务"
    assert _board_task_count(db_path, "X9EZE-4") == 0, "已完成事项不应建看板任务"
    assert "X9EZE-4" not in client.comments, "已完成事项不应写回 Flow"

    # 被剔除的事项不逐条刷日志，每轮最多一条汇总
    summaries = [kw for kind, kw in events if kind == "state_filter"]
    assert len(summaries) == 1, f"状态过滤每轮最多一条汇总，实际：{summaries}"
    assert summaries[0] == {"skipped": 1, "kept": 3}


def test_missing_state_is_kept_and_canceled_is_excluded(tmp_path):
    """state 缺失视为未完成；已取消（type/name 两种形态）都被剔除。"""
    db_path = _setup_test_db(tmp_path)
    no_state = _make_requirement("X9EZE-5", "无状态事项", None)
    no_state.pop("state")
    client = FakeFlowClient([
        no_state,
        _make_requirement("X9EZE-6", "已取消事项",
                          {"name": "已取消", "type": "canceled"}),
        _make_requirement("X9EZE-7", "重复事项",
                          {"name": "Duplicate"}),
    ])
    events = []
    model_calls = []
    _run_tick(client, db_path, events, model_calls)

    assert model_calls == ["X9EZE-5"], f"仅 state 缺失的事项应继续处理，实际：{model_calls}"
    assert _board_task_count(db_path, "X9EZE-5") == 1
    assert _board_task_count(db_path, "X9EZE-6") == 0
    assert _board_task_count(db_path, "X9EZE-7") == 0
    summaries = [kw for kind, kw in events if kind == "state_filter"]
    assert summaries == [{"skipped": 2, "kept": 1}]
