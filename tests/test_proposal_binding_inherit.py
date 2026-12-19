"""提案事项合并需求绑定（实测 X9EZE-32054）。

执行器建的提案事项只带 proposal_of。调度器原先只读提案正文，
读不到 platform_id → 每半分钟警告一次，提案永不处理。

行为契约：
  1. 父任务有 platform_id/repo，提案正文只有 proposal_of →
     handle_proposal 正常调模型并建正式任务；正式任务正文含需求编号
     和仓库，幂等键仍是 <需求号>#p<提案任务号>。
  2. 父任务也取不到需求编号 → 只警告，不调模型，不建任务。
"""
from __future__ import annotations

import pytest

from tests.fixtures import make_test_db


@pytest.fixture
def flow_db(monkeypatch):
    conn, db_path = make_test_db()
    from talos.scheduler import board, constants

    monkeypatch.setattr(board, "KANBAN_DB", str(db_path))
    monkeypatch.setattr(constants, "KANBAN_DB", db_path)
    try:
        yield conn, str(db_path)
    finally:
        conn.close()


def _insert(conn, *, task_id, body, status="triage", key=None):
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, created_at, "
        "created_by, skills, idempotency_key) "
        "VALUES (?, ?, ?, ?, 'talos-scheduler', 0, 'talos-scheduler', '[]', ?)",
        (task_id, f"任务 {task_id}", body, status, key),
    )
    conn.commit()


def _decision():
    return {
        "schema": 1,
        "event": "proposed_subtask",
        "platform_id": "X9EZE-32054",
        "decision": "plan",
        "reason": "test",
        "tasks": [
            {
                "title": "实现后续步骤",
                "body": "实现后续步骤\n\n## 验收条件\n- 功能实现",
                "assumptions": ["需求信息完整，无需额外假设"],
                "actions": ["write_repo"],
                "skill": "talos-code-demo",
                "key": "t1",
            }
        ],
    }


BASE_PATCHES = {
    "get_roster": lambda: [{"name": "talos-code-demo"}],
}


def _patch_loop(monkeypatch, events, model_calls):
    from talos.scheduler import loop

    def fake_log(kind, **kw):
        events.append({"kind": kind, **kw})

    def fake_model(env, retry_error=None):
        model_calls.append(env)
        return _decision()

    monkeypatch.setattr(loop, "log_event", fake_log)
    monkeypatch.setattr(loop, "call_model", fake_model)
    monkeypatch.setattr(loop, "get_roster", BASE_PATCHES["get_roster"])
    monkeypatch.setattr(loop, "_archive_task", lambda task_id: None)
    return loop


class TestProposalInheritsBindings:
    def test_proposal_uses_parent_bindings_for_formal_task(self, flow_db, monkeypatch):
        conn, _ = flow_db
        _insert(
            conn,
            task_id="t_parent",
            body=(
                "---talos---\n"
                "platform_id: X9EZE-32054\n"
                "platform_url: https://aidp.example/haier/issue/X9EZE-32054\n"
                "repo: https://hgit.haier.net/S05190/talos-pilot.git\n"
                "tenant: S05190\n"
                "---\n\n父任务正文"
            ),
            status="running",
            key="X9EZE-32054#1",
        )
        _insert(
            conn,
            task_id="t_prop",
            body="---talos---\nproposal_of: t_parent\n---\n\n提案正文",
            status="triage",
            key="X9EZE-32054#prop1",
        )

        events: list[dict] = []
        model_calls: list[dict] = []
        loop = _patch_loop(monkeypatch, events, model_calls)

        from talos.scheduler import board
        from talos.policy import load_delivery_framework

        task = board.get_task("t_prop")
        loop.handle_proposal(client=None, task=task,
                             roster=[{"name": "talos-code-demo"}],
                             delivery_fw=load_delivery_framework())

        assert len(model_calls) == 1, "父任务有需求编号时应调模型"
        env_bindings = model_calls[0]["requirement"]["bindings"]
        assert env_bindings["platform_id"] == "X9EZE-32054"
        assert env_bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot.git"

        rows = conn.execute(
            "SELECT id, body, idempotency_key FROM tasks WHERE status != 'archived'"
        ).fetchall()
        formal = [r for r in rows if r["id"] not in ("t_parent", "t_prop")]
        assert len(formal) == 1, f"应创建 1 个正式任务，实际: {rows}"
        assert formal[0]["idempotency_key"] == "X9EZE-32054#pt_prop"
        assert "platform_id: X9EZE-32054" in formal[0]["body"]
        assert "repo: https://hgit.haier.net/S05190/talos-pilot.git" in formal[0]["body"]

    def test_no_platform_id_anywhere_warns_without_model_or_task(self, flow_db, monkeypatch):
        conn, _ = flow_db
        _insert(
            conn,
            task_id="t_parent2",
            body="父任务没有绑定块",
            status="running",
        )
        _insert(
            conn,
            task_id="t_prop2",
            body="---talos---\nproposal_of: t_parent2\n---\n\n提案正文",
            status="triage",
            key="X9EZE-32054#prop2",
        )

        events: list[dict] = []
        model_calls: list[dict] = []
        loop = _patch_loop(monkeypatch, events, model_calls)

        from talos.scheduler import board

        task = board.get_task("t_prop2")
        loop.handle_proposal(client=None, task=task, roster=[])

        assert model_calls == [], "取不到需求编号时不得调模型"
        warns = [e for e in events if e["kind"] == "warn" and "no platform_id" in e.get("msg", "")]
        assert len(warns) == 1, events

        rows = conn.execute(
            "SELECT id FROM tasks WHERE id NOT IN ('t_parent2', 't_prop2')"
        ).fetchall()
        assert rows == [], f"不得创建任务，实际: {rows}"
