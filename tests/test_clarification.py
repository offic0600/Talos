"""澄清阶段：预答—否决。

覆盖 V11/V12、动作分级、plan_requirement / handle_proposal 两条集成路径，
以及提示词与配置的动作类闭集一致性。
"""
from __future__ import annotations

import copy
import sqlite3

import pytest
import yaml

from hermes_cli.kanban_db import create_task
from talos.policy import load_delivery_framework
from talos.policy.delivery_loader import DEFAULT_DELIVERY_PATH
from talos.scheduler import loop
from talos.scheduler.constants import PROMPT_PATH
from talos.scheduler.validate import ValidationError, validate
from tests.fixtures import make_test_db

FW = load_delivery_framework()
CLARIFICATION = FW.clarification
ACTION_IDS = [
    "read", "write_repo", "write_requirement",
    "write_data", "call_external", "out_of_scope",
]

REQUIREMENT = {
    "identifier": "REQ-CLAR-1",
    "title": "澄清测试需求",
    "description": "测试澄清分级",
    "url": "https://aidp.example/issue/REQ-CLAR-1",
    "attachments": [],
    "priority": 0,
}

ROSTER = [{"name": "talos-code-demo", "requires": []}]


# ── 构造 ──────────────────────────────────────────────────────────────────

def _envelope(platform_id: str = "REQ-CLAR-1") -> dict:
    return {
        "schema": 1,
        "event": "new_requirement",
        "requirement": {
            "platform_id": platform_id,
            "bindings": {"tenant": "S05190", "platform_id": platform_id},
        },
        "roster": [
            {"name": "talos-code-demo", "requires": []},
        ],
        "existing_tasks": [],
    }


def _task(**overrides) -> dict:
    task = {
        "key": "t1",
        "title": "实现功能",
        "body": "## 目标\n实现功能\n\n## 验收条件\n- 可以检查\n",
        "assumptions": ["需求信息完整，无需额外假设"],
        "actions": ["read"],
        "skill": "talos-code-demo",
        "bindings": {},
        "depends_on": [],
        "priority": None,
        "max_retries": 2,
    }
    task.update(overrides)
    return task


def _decision(tasks=None, *, platform_id="REQ-CLAR-1",
              event="new_requirement") -> dict:
    return {
        "schema": 1,
        "event": event,
        "platform_id": platform_id,
        "decision": "plan",
        "reason": "测试",
        "tasks": copy.deepcopy(tasks) if tasks is not None else [_task()],
        "human_intervention": None,
    }


@pytest.fixture
def test_db(monkeypatch):
    """临时看板库；常量与 board 指向同一个临时文件。"""
    conn, db_path = make_test_db()
    from talos.scheduler import board, constants

    monkeypatch.setattr(board, "KANBAN_DB", str(db_path))
    monkeypatch.setattr(constants, "KANBAN_DB", db_path)
    try:
        yield conn, str(db_path)
    finally:
        conn.close()


# ── V11：假设清单 ─────────────────────────────────────────────────────────

class TestV11Assumptions:
    def test_rejects_missing_assumptions(self):
        decision = _decision([_task(assumptions=[])])
        with pytest.raises(ValidationError, match="V11"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_non_list_assumptions(self):
        decision = _decision()
        del decision["tasks"][0]["assumptions"]
        with pytest.raises(ValidationError, match="V11"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_too_many_assumptions(self):
        decision = _decision([_task(
            assumptions=[f"假设 {i}" for i in range(CLARIFICATION.assumption_max + 1)])])
        with pytest.raises(ValidationError, match="V11"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_blank_assumption(self):
        decision = _decision([_task(assumptions=["  "])])
        with pytest.raises(ValidationError, match="V11"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_non_string_assumption(self):
        decision = _decision([_task(assumptions=[1])])
        with pytest.raises(ValidationError, match="V11"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_accepts_max_assumptions(self):
        decision = _decision([_task(
            assumptions=[f"假设 {i}" for i in range(CLARIFICATION.assumption_max)])])
        validate(decision, _envelope(), CLARIFICATION)


# ── V12：动作类别 ─────────────────────────────────────────────────────────

class TestV12Actions:
    def test_rejects_missing_actions(self):
        decision = _decision([_task(actions=[])])
        with pytest.raises(ValidationError, match="V12"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_non_list_actions(self):
        decision = _decision()
        del decision["tasks"][0]["actions"]
        with pytest.raises(ValidationError, match="V12"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_unknown_action(self):
        decision = _decision([_task(actions=["delete_all"])])
        with pytest.raises(ValidationError, match="V12"):
            validate(decision, _envelope(), CLARIFICATION)

    def test_rejects_duplicate_action(self):
        decision = _decision([_task(actions=["read", "read"])])
        with pytest.raises(ValidationError, match="V12"):
            validate(decision, _envelope(), CLARIFICATION)

    @pytest.mark.parametrize("action", ACTION_IDS)
    def test_accepts_every_closed_set_action(self, action):
        validate(_decision([_task(actions=[action])]), _envelope(), CLARIFICATION)

    def test_accepts_multiple_actions(self):
        validate(_decision([_task(actions=["read", "write_repo"])]),
                 _envelope(), CLARIFICATION)


def test_clarification_none_skips_v11_v12():
    decision = _decision([_task(assumptions=[], actions=[])])
    validate(decision, _envelope())  # V1–V10 通过，V11/V12 跳过


def test_human_decision_needs_no_assumptions_or_actions():
    decision = {
        "schema": 1, "event": "new_requirement",
        "platform_id": "REQ-CLAR-1", "decision": "human", "reason": "测试",
        "tasks": [],
        "human_intervention": {"category": "no_component",
                               "summary": "x", "needed_from_human": "y"},
    }
    validate(decision, _envelope(), CLARIFICATION)


# ── 动作分级 ──────────────────────────────────────────────────────────────

class TestActionGrading:
    @pytest.mark.parametrize("actions", [
        ["read"], ["write_repo"], ["write_requirement"],
        ["read", "write_repo", "write_requirement"],
    ])
    def test_proceed_actions_do_not_stop(self, actions):
        assert loop._stop_action_ids(
            {"tasks": [{"actions": actions}]}, CLARIFICATION) == []

    @pytest.mark.parametrize("action", ["write_data", "call_external", "out_of_scope"])
    def test_stop_actions_stop(self, action):
        assert loop._stop_action_ids(
            {"tasks": [{"actions": [action]}]}, CLARIFICATION) == [action]

    def test_mixed_tasks_report_all_stop_labels(self):
        decision = {"tasks": [
            {"actions": ["read", "write_data"]},
            {"actions": ["call_external", "out_of_scope"]},
        ]}
        stop_ids = loop._stop_action_ids(decision, CLARIFICATION)
        assert stop_ids == ["write_data", "call_external", "out_of_scope"]
        summary, needed = loop._clarification_stop_text(CLARIFICATION, stop_ids)
        assert summary == (
            "该需求会写数据或改系统记录、调外部系统且有副作用、"
            "影响范围超出声明仓库，系统没有直接开工")
        assert "请确认是否允许这些动作" in needed

    def test_stop_action_without_rules_is_empty(self):
        assert loop._stop_action_ids(
            {"tasks": [{"actions": ["write_data"]}]}, None) == []


# ── plan_requirement 集成 ─────────────────────────────────────────────────

def _patch_plan(monkeypatch, decision, events):
    monkeypatch.setattr(loop, "get_existing_tasks", lambda pid: [])
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: copy.deepcopy(decision))
    monkeypatch.setattr(loop, "log_event",
                        lambda kind, **kw: events.append({"kind": kind, **kw}))
    monkeypatch.setattr(loop, "writeback_planned", lambda *a, **kw: True)


class TestPlanRequirementClarification:
    def test_stop_creates_no_tasks_and_turns_human(self, test_db, monkeypatch):
        events: list[dict] = []
        _patch_plan(monkeypatch, _decision([
            _task(key="t1", actions=["write_data"]),
            _task(key="t2", title="第二个任务", actions=["read"], depends_on=["t1"]),
        ]), events)

        create_calls: list[tuple] = []
        monkeypatch.setattr(loop, "_create_tasks",
                            lambda *a, **kw: create_calls.append((a, kw)) or [])
        placeholders: list[dict] = []
        monkeypatch.setattr(
            loop, "_create_placeholder",
            lambda client, pid, req, **kw: placeholders.append(kw) or "t_ph")
        writebacks: list[tuple] = []
        monkeypatch.setattr(
            loop, "writeback_needs_human",
            lambda client, pid, tid, summary, needed, key=None, **kw:
                writebacks.append((pid, tid, summary, needed, key)) or True)

        result = loop.plan_requirement(
            None, dict(REQUIREMENT), ROSTER, issue_type="dev_task", delivery_fw=FW)

        assert result == "human"
        assert create_calls == [], "硬停时不得创建任何任务"
        assert len(placeholders) == 1
        assert placeholders[0]["category"] == "clarification_stop"
        assert "写数据或改系统记录" in placeholders[0]["summary"]
        assert "请确认是否允许这些动作" in placeholders[0]["needed"]
        assert len(writebacks) == 1
        assert writebacks[0][0] == "REQ-CLAR-1"
        assert writebacks[0][1] == "t_ph"

        stops = [e for e in events if e["kind"] == "clarification_stop"]
        assert len(stops) == 1
        assert stops[0]["platform_id"] == "REQ-CLAR-1"
        assert stops[0]["actions"] == ["write_data"]

        conn, _ = test_db
        rows = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key LIKE 'REQ-CLAR-1#%'"
        ).fetchall()
        assert rows == []

    def test_proceed_creates_tasks_and_one_assumption_comment_each(
            self, test_db, monkeypatch):
        events: list[dict] = []
        _patch_plan(monkeypatch, _decision([
            _task(key="t1", assumptions=["接口路径沿用 /health", "不新增依赖"],
                  actions=["read", "write_repo"]),
            _task(key="t2", title="第二个任务", assumptions=["文档作为平台附件提交"],
                  actions=["write_requirement"], depends_on=["t1"]),
        ]), events)

        result = loop.plan_requirement(
            None, dict(REQUIREMENT), ROSTER, issue_type="dev_task", delivery_fw=FW)

        assert result == "plan"

        from talos.scheduler import board

        conn, _ = test_db
        rows = conn.execute(
            "SELECT id, idempotency_key FROM tasks "
            "WHERE idempotency_key LIKE 'REQ-CLAR-1#%' AND status != 'archived' "
            "ORDER BY idempotency_key"
        ).fetchall()
        assert len(rows) == 2

        expected = {
            "REQ-CLAR-1#1": ["接口路径沿用 /health", "不新增依赖"],
            "REQ-CLAR-1#2": ["文档作为平台附件提交"],
        }
        for row in rows:
            comments = board.get_task_comments(row["id"])
            assumption_comments = [
                c for c in comments if c.startswith("[调度器] 开工前假设（可否决）")]
            assert len(assumption_comments) == 1, assumptions_comments
            for assumption in expected[row["idempotency_key"]]:
                assert assumption in assumption_comments[0]
            assert "若这些假设与实际不符" in assumption_comments[0]

        posted = [e for e in events if e["kind"] == "assumption_posted"]
        assert len(posted) == 2
        assert sorted(e["count"] for e in posted) == [1, 2]

    def test_missing_rules_turns_human_without_tasks(self, test_db, monkeypatch):
        events: list[dict] = []
        _patch_plan(monkeypatch, _decision(), events)

        create_calls: list[tuple] = []
        monkeypatch.setattr(loop, "_create_tasks",
                            lambda *a, **kw: create_calls.append((a, kw)) or [])
        monkeypatch.setattr(loop, "_create_placeholder",
                            lambda client, pid, req, **kw: "t_ph")
        writebacks: list[tuple] = []
        monkeypatch.setattr(
            loop, "writeback_needs_human",
            lambda client, pid, tid, summary, needed, key=None, **kw:
                writebacks.append((pid, tid, summary, needed, key)) or True)

        result = loop.plan_requirement(
            None, dict(REQUIREMENT), ROSTER, issue_type="dev_task", delivery_fw=None)

        assert result == "human"
        assert create_calls == []
        assert [e for e in events if e["kind"] == "clarification_rules_missing"]
        assert len(writebacks) == 1


# ── handle_proposal 集成 ─────────────────────────────────────────────────

def _insert_proposal(db_path: str, platform_id: str,
                     proposal_of: str = "t_parent") -> str:
    body = (
        "---talos---\n"
        f"platform_id: {platform_id}\n"
        f"proposal_of: {proposal_of}\n"
        "---\n\n提案正文"
    )
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return create_task(
            conn,
            title="提案：实现后续步骤",
            body=body,
            triage=True,
            idempotency_key=f"{platform_id}#prop1",
            created_by="talos-scheduler",
        )
    finally:
        conn.close()


def _patch_proposal(monkeypatch, decision, events):
    monkeypatch.setattr(loop, "get_existing_tasks", lambda pid: [])
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: copy.deepcopy(decision))
    monkeypatch.setattr(loop, "log_event",
                        lambda kind, **kw: events.append({"kind": kind, **kw}))


class TestHandleProposalClarification:
    def test_stop_archives_proposal_and_writes_back(self, test_db, monkeypatch):
        _, db_path = test_db
        proposal_id = _insert_proposal(db_path, "REQ-CLAR-2")
        from talos.scheduler import board

        task = board.get_task(proposal_id)

        events: list[dict] = []
        decision = _decision([_task(actions=["call_external"])],
                             platform_id="REQ-CLAR-2", event="proposed_subtask")
        _patch_proposal(monkeypatch, decision, events)

        create_calls: list[tuple] = []
        monkeypatch.setattr(loop, "_create_tasks",
                            lambda *a, **kw: create_calls.append((a, kw)) or [])
        writebacks: list[tuple] = []
        monkeypatch.setattr(
            loop, "writeback_needs_human",
            lambda client, pid, tid, summary, needed, key=None, **kw:
                writebacks.append((pid, tid, summary, needed, key)) or True)

        loop.handle_proposal(None, task, [{"name": "talos-code-demo", "requires": []}],
                             delivery_fw=FW)

        assert create_calls == []
        assert board.get_task(proposal_id)["status"] == "archived"
        assert len(writebacks) == 1
        assert writebacks[0][0] == "REQ-CLAR-2"
        assert writebacks[0][1] == proposal_id
        assert writebacks[0][4] == proposal_id, "回写 key 必须是提案任务号"
        assert "调外部系统且有副作用" in writebacks[0][2]

        stops = [e for e in events if e["kind"] == "clarification_stop"]
        assert len(stops) == 1
        assert stops[0]["actions"] == ["call_external"]

        formal = test_db[0].execute(
            "SELECT id FROM tasks WHERE idempotency_key = ?",
            (f"REQ-CLAR-2#p{proposal_id}",)
        ).fetchall()
        assert formal == []

    def test_proceed_creates_formal_task_with_assumption(self, test_db, monkeypatch):
        _, db_path = test_db
        proposal_id = _insert_proposal(db_path, "REQ-CLAR-3")
        from talos.scheduler import board

        task = board.get_task(proposal_id)

        events: list[dict] = []
        decision = _decision(
            [_task(actions=["write_repo"],
                   assumptions=["沿用父任务的实现方式"])],
            platform_id="REQ-CLAR-3", event="proposed_subtask")
        _patch_proposal(monkeypatch, decision, events)

        loop.handle_proposal(None, task, [{"name": "talos-code-demo", "requires": []}],
                             delivery_fw=FW)

        assert board.get_task(proposal_id)["status"] == "archived"
        rows = test_db[0].execute(
            "SELECT id, idempotency_key FROM tasks "
            "WHERE idempotency_key = ?",
            (f"REQ-CLAR-3#p{proposal_id}",),
        ).fetchall()
        assert len(rows) == 1

        comments = board.get_task_comments(rows[0]["id"])
        assumption_comments = [
            c for c in comments if c.startswith("[调度器] 开工前假设（可否决）")]
        assert len(assumption_comments) == 1
        assert "沿用父任务的实现方式" in assumption_comments[0]

        posted = [e for e in events if e["kind"] == "assumption_posted"]
        assert len(posted) == 1
        assert posted[0]["task_id"] == rows[0]["id"]


# ── 提示词与配置一致 ──────────────────────────────────────────────────────

def test_prompt_contains_all_action_ids_and_matches_config():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    raw = yaml.safe_load(DEFAULT_DELIVERY_PATH.read_text(encoding="utf-8"))
    configured = list(raw["clarification"]["action_classes"])

    assert configured == ACTION_IDS
    assert set(configured) == CLARIFICATION.action_ids
    for action_id in configured:
        assert f"`{action_id}`" in text, f"提示词缺少动作类 {action_id}"


def test_prompt_documents_assumptions_and_actions():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert "假设清单" in text
    assert "动作类别" in text
    assert '"assumptions"' in text
    assert '"actions"' in text
