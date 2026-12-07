"""调度器策略闸门测试（routing.yaml v1 接入 tick）。

用户决策（2026-12-07）：调度器只处理事项类型标签为
IT需求/开发任务/测试任务/缺陷 的事项，其余一律跳过并记录原因。

行为契约：
  1. 无类型标签的 issue → 不规划、不建占位、不写回，记 policy_skip
  2. 排除标签（Feature request）→ 跳过，原因 excluded
  3. 四类白名单（如 缺陷）→ 正常进入规划流程（行为不变）
  4. 策略文件损坏 → 本轮全部跳过（deny-by-default），不崩溃
"""

import sqlite3
from pathlib import Path
from unittest.mock import patch

from tests.fixtures import SCHEMA_SQL

DEFECT_LABEL = {"id": "label_1791618251929638791", "name": "缺陷"}
FEATURE_REQUEST_LABEL = {"id": "label_1792734581248685686", "name": "Feature request"}


def _setup_test_db(tmp_path):
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()
    return db_path


def _make_requirement(identifier="XN3RJ-100", title="策略闸门测试", labels=None):
    return {
        "identifier": identifier,
        "title": title,
        "description": f"实现 {title}",
        "state": {"name": "待开始"},
        "url": f"https://aidp.haier.net/issue/{identifier}",
        "labels": labels if labels is not None else [],
        "attachments": [
            {"id": f"link_{identifier}", "title": "仓库",
             "url": "https://gitlab.example.com/team/a.git",
             "contentType": "text/uri-list"}
        ],
        "createdAt": "2026-12-07T08:00:00Z",
        "updatedAt": "2026-12-07T08:00:00Z",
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


def _run_tick(fake_client, decision, db_path, captured_events):
    roster = [{"name": "talos-code-demo", "description": "code", "requires": ["repo"],
               "deliverables": ["git_branch"], "verification_source": "none", "credentials": []}]
    patches = [
        patch("talos.scheduler.constants.KANBAN_DB", db_path),
        patch("talos.scheduler.board.KANBAN_DB", db_path),
        patch("talos.scheduler.loop.call_model", lambda env, retry_error=None: decision),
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


def test_issue_without_type_label_is_skipped(tmp_path):
    """无类型标签 → 不建任何看板任务、不写评论，记 policy_skip。"""
    db_path = _setup_test_db(tmp_path)
    client = FakeFlowClient([_make_requirement("X9EZE-1", labels=[])])
    events = []
    _run_tick(client, _human_decision("X9EZE-1"), db_path, events)

    assert _board_task_count(db_path, "X9EZE-1") == 0, "无类型标签不应建任务"
    assert "X9EZE-1" not in client.comments, "无类型标签不应写 Flow 评论"
    skips = [kw for kind, kw in events if kind == "policy_skip"]
    assert skips and skips[0].get("platform_id") == "X9EZE-1"
    assert skips[0].get("reason") == "no_type_label"


def test_feature_request_is_skipped_as_excluded(tmp_path):
    """Feature request（显式排除）→ 跳过，原因带 excluded。"""
    db_path = _setup_test_db(tmp_path)
    client = FakeFlowClient([_make_requirement("X9EZE-2", labels=[FEATURE_REQUEST_LABEL])])
    events = []
    _run_tick(client, _human_decision("X9EZE-2"), db_path, events)

    assert _board_task_count(db_path, "X9EZE-2") == 0
    skips = [kw for kind, kw in events if kind == "policy_skip"]
    assert skips and skips[0].get("reason", "").startswith("excluded:")


def test_defect_issue_still_processed(tmp_path):
    """缺陷标签 → 正常进入规划流程（人工决策 → 建占位 #0），行为不变。"""
    db_path = _setup_test_db(tmp_path)
    client = FakeFlowClient([_make_requirement("AIDP-77", labels=[DEFECT_LABEL])])
    events = []
    _run_tick(client, _human_decision("AIDP-77"), db_path, events)

    assert _board_task_count(db_path, "AIDP-77") == 1, "缺陷事项应建占位任务"
    assert "AIDP-77" in client.comments, "缺陷事项应写回 Flow"
    assert not [kw for kind, kw in events if kind == "policy_skip"]


def test_broken_policy_skips_all_safely(tmp_path):
    """策略文件损坏 → 本轮全部事项跳过（deny-by-default），不崩溃。"""
    db_path = _setup_test_db(tmp_path)
    client = FakeFlowClient([_make_requirement("AIDP-78", labels=[DEFECT_LABEL])])
    events = []
    bad = tmp_path / "broken.yaml"
    bad.write_text("version: 99\n", encoding="utf-8")

    roster = [{"name": "talos-code-demo", "description": "code", "requires": ["repo"],
               "deliverables": ["git_branch"], "verification_source": "none", "credentials": []}]
    patches = [
        patch("talos.scheduler.constants.KANBAN_DB", db_path),
        patch("talos.scheduler.board.KANBAN_DB", db_path),
        patch("talos.scheduler.loop.call_model",
              lambda env, retry_error=None: _human_decision("AIDP-78")),
        patch("talos.scheduler.loop.get_roster", lambda: roster),
        patch("talos.scheduler.loop.log_event",
              lambda kind, **kw: events.append((kind, kw))),
        patch("talos.policy.loader.DEFAULT_POLICY_PATH", bad),
    ]
    for p in patches:
        p.start()
    try:
        from talos.scheduler.loop import tick
        tick(client)  # 不应抛异常
    finally:
        for p in patches:
            p.stop()

    assert _board_task_count(db_path, "AIDP-78") == 0, "策略不可用时不处理任何事项"
    kinds = [kind for kind, _ in events]
    assert "policy_unavailable" in kinds
