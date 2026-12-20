"""第 5 阶段：类型化验证落地。

覆盖三块：
  1. 测试技能资产 skills/talos-test-demo/SKILL.md 的声明能被正确加载；
  2. 调度器把事项类型写进任务的绑定块（首次规划、重做、提案继承、非法值）；
  3. 执行器只对 test_task 做类型化验证硬校验，失败直接转人工、不重试。

全部使用临时看板库、假模型、临时 HOME；不访问生产库与真实凭据。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from talos.executor import declarations
from talos.executor.adjudicate import Verdict, adjudicate, check_typed_validation
from talos.executor.collect import CollectedBundle
from talos.executor.declarations import (
    ArtifactSpec,
    Declaration,
    GitSpec,
    ResourceSpec,
    VerificationSpec,
    load_declarations,
)
from talos.executor.finalize import finalize
from talos.scheduler import loop
from tests.fixtures import make_test_db

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_SKILL_MD = REPO_ROOT / "skills" / "talos-test-demo" / "SKILL.md"


# ═══════════════════════════════════════════════════════════════════════
# 1. 测试技能资产
# ═══════════════════════════════════════════════════════════════════════

@pytest.fixture
def temp_skill_home(tmp_path, monkeypatch):
    """把仓库技能复制进临时 HOME，替换 declarations.constants.HOME。

    这样加载走的是临时目录，绝不读真实 ~/.hermes/skills/。
    """
    home = tmp_path / "hermes-home"
    dest = home / "skills" / "talos-test-demo"
    dest.mkdir(parents=True)
    shutil.copy(REPO_SKILL_MD, dest / "SKILL.md")
    monkeypatch.setattr(declarations.constants, "HOME", home)
    return home


def _skill_task() -> SimpleNamespace:
    return SimpleNamespace(id="t_typed01", body="", branch_name=None,
                           workspace_path=None)


class TestTestDemoSkillAsset:
    def test_frontmatter_parses_and_verification_is_evidence(self, temp_skill_home):
        fm = declarations._load_skill_frontmatter("talos-test-demo")
        assert fm.get("name") == "talos-test-demo"

        decl = load_declarations(["talos-test-demo"], _skill_task())
        assert decl.verification.required is True
        assert decl.verification.source == "evidence"
        assert decl.verification.timeout_s == 600

    def test_declares_required_bindings_and_attachment(self, temp_skill_home):
        decl = load_declarations(["talos-test-demo"], _skill_task())
        assert set(decl.requires) == {"repo", "platform_id"}
        assert any(dl.kind == "platform_attachment" for dl in decl.deliverables)

        assert len(decl.artifacts) == 1
        art = decl.artifacts[0]
        assert art.path == "/work/out/test-report.md"
        assert art.min_bytes > 0


# ═══════════════════════════════════════════════════════════════════════
# 2. 调度器写入事项类型
# ═══════════════════════════════════════════════════════════════════════

def _capture_create_task(monkeypatch) -> list[dict]:
    from hermes_cli import kanban_db

    captured: list[dict] = []

    def fake_create_task(conn, **kwargs):
        captured.append(kwargs)
        return f"task-{len(captured)}"

    monkeypatch.setattr(kanban_db, "create_task", fake_create_task)
    return captured


def _decision_tasks() -> dict:
    return {
        "tasks": [
            {"key": "t1", "title": "运行测试", "body": "## 目标\n运行测试\n",
             "skill": "talos-test-demo", "depends_on": []},
            {"key": "t2", "title": "汇总报告", "body": "## 目标\n汇总报告\n",
             "skill": "talos-test-demo", "depends_on": ["t1"]},
        ]
    }


class TestCreateTasksWritesIssueType:
    def test_each_task_body_contains_issue_type(self, monkeypatch):
        captured = _capture_create_task(monkeypatch)

        loop._create_tasks(MagicMock(), "P-1", {"identifier": "P-1"},
                           _decision_tasks(), {"tenant": "T1"},
                           issue_type="test_task")

        assert len(captured) == 2
        for kw in captured:
            body = kw["body"]
            assert "issue_type: test_task" in body
            # 位置固定在 tenant 之后、结尾 --- 之前
            assert body.index("tenant: T1") < body.index("issue_type: test_task")
            assert body.index("issue_type: test_task") < body.index("\n---")

    def test_plan_first_round_carries_issue_type(self, monkeypatch):
        captured = _capture_create_task(monkeypatch)
        _patch_plan(monkeypatch)

        result = loop.plan_requirement(
            None, _requirement(), [{"name": "talos-test-demo"}],
            issue_type="test_task", delivery_fw=_delivery_fw())

        assert result == "plan"
        assert captured, "应创建任务"
        for kw in captured:
            assert "issue_type: test_task" in kw["body"]

    def test_plan_rework_round_carries_issue_type(self, monkeypatch):
        captured = _capture_create_task(monkeypatch)
        _patch_plan(monkeypatch)

        result = loop.plan_requirement(
            None, _requirement(), [{"name": "talos-test-demo"}],
            issue_type="test_task", delivery_fw=_delivery_fw(),
            rejection={"comment": "退回重做"}, round_no=1)

        assert result == "plan"
        assert captured, "重做应创建任务"
        for kw in captured:
            assert "issue_type: test_task" in kw["body"]
        assert captured[0]["idempotency_key"] == "REQ-TYPED-1#r1"

    def test_proposal_inherits_parent_issue_type(self, monkeypatch, tmp_path):
        conn, db_path = make_test_db()
        from talos.scheduler import board, constants
        monkeypatch.setattr(board, "KANBAN_DB", str(db_path))
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        try:
            _insert(conn, task_id="t_parent",
                    body=("---talos---\n"
                          "platform_id: REQ-TYPED-1\n"
                          "tenant: T1\n"
                          "issue_type: test_task\n"
                          "---\n\n父任务"),
                    status="running", key="REQ-TYPED-1#1")
            _insert(conn, task_id="t_prop",
                    body="---talos---\nproposal_of: t_parent\n---\n\n提案",
                    status="triage", key="REQ-TYPED-1#prop1")

            _patch_model(monkeypatch, _proposal_decision())
            # _archive_task 归档提案，防止重复处理
            monkeypatch.setattr(loop, "_archive_task", lambda task_id: None)

            task = board.get_task("t_prop")
            loop.handle_proposal(client=None, task=task,
                                 roster=[{"name": "talos-code-demo"}],
                                 delivery_fw=_delivery_fw())

            rows = conn.execute(
                "SELECT body FROM tasks WHERE id NOT IN ('t_parent', 't_prop')"
            ).fetchall()
            assert len(rows) == 1, "应创建 1 个正式任务"
            assert "issue_type: test_task" in rows[0]["body"]
        finally:
            conn.close()

    def test_empty_issue_type_writes_no_line(self, monkeypatch):
        captured = _capture_create_task(monkeypatch)

        loop._create_tasks(MagicMock(), "P-1", {"identifier": "P-1"},
                           _decision_tasks(), {"tenant": "T1"})

        for kw in captured:
            assert "issue_type" not in kw["body"]

    @pytest.mark.parametrize("bad", ["TEST_TASK", "test task", "test_task\nx",
                                     "test-task", "1task", ""])
    def test_illegal_issue_type_omitted_with_warn(self, monkeypatch, bad):
        captured = _capture_create_task(monkeypatch)
        events: list[dict] = []
        monkeypatch.setattr(loop, "log_event",
                            lambda kind, **kw: events.append({"kind": kind, **kw}))

        loop._create_tasks(MagicMock(), "P-1", {"identifier": "P-1"},
                           _decision_tasks(), {"tenant": "T1"},
                           issue_type=bad)

        for kw in captured:
            assert "issue_type" not in kw["body"]
        if bad:
            warns = [e for e in events if e["kind"] == "warn"]
            assert len(warns) == 1, events


def _requirement() -> dict:
    return {
        "identifier": "REQ-TYPED-1",
        "title": "测试需求",
        "description": "运行测试",
        "url": "https://aidp.example/issue/REQ-TYPED-1",
        "attachments": [],
        "priority": 0,
    }


_DELIVERY_FW = None


def _delivery_fw():
    global _DELIVERY_FW
    if _DELIVERY_FW is None:
        from talos.policy import load_delivery_framework
        _DELIVERY_FW = load_delivery_framework()
    return _DELIVERY_FW


def _plan_decision() -> dict:
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "REQ-TYPED-1",
        "decision": "plan",
        "reason": "测试",
        "tasks": [
            {"key": "t1", "title": "运行测试", "body": "## 目标\n运行测试\n",
             "skill": "talos-test-demo", "actions": ["read"], "depends_on": []},
        ],
        "human_intervention": None,
    }


def _patch_plan(monkeypatch) -> None:
    monkeypatch.setattr(loop, "get_existing_tasks", lambda pid: [])
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: _plan_decision())
    monkeypatch.setattr(loop, "validate", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "writeback_planned", lambda *a, **kw: True)
    monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)


def _proposal_decision() -> dict:
    return {
        "schema": 1,
        "event": "proposed_subtask",
        "platform_id": "REQ-TYPED-1",
        "decision": "plan",
        "reason": "测试",
        "tasks": [
            {"key": "t1", "title": "实现后续步骤",
             "body": "## 目标\n实现后续步骤\n", "skill": "talos-code-demo",
             "actions": ["read"], "assumptions": []},
        ],
        "human_intervention": None,
    }


def _patch_model(monkeypatch, decision: dict) -> None:
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: decision)
    monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
    monkeypatch.setattr(loop, "validate", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)


def _insert(conn, *, task_id, body, status="triage", key=None):
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, created_at, "
        "created_by, skills, idempotency_key) "
        "VALUES (?, ?, ?, ?, 'talos-scheduler', 0, 'talos-scheduler', '[]', ?)",
        (task_id, f"任务 {task_id}", body, status, key),
    )
    conn.commit()


# ═══════════════════════════════════════════════════════════════════════
# 3. 执行器类型化验证硬校验
# ═══════════════════════════════════════════════════════════════════════

def _verification(required: bool, source: str) -> VerificationSpec:
    return VerificationSpec(required=required, source=source, timeout_s=600)


def _decl(verification: VerificationSpec, *, with_artifact: bool = True) -> Declaration:
    return Declaration(
        skills=["talos-test-demo"],
        resources=ResourceSpec(),
        artifacts=([ArtifactSpec(path="/work/out/test-report.md", min_bytes=100)]
                   if with_artifact else []),
        git=GitSpec(require_push=False),
        verification=verification,
        deliverables=[],
        credentials=[],
        requires=[],
        requires_model_call=True,
    )


def _make_bundle(tmp_path: Path) -> CollectedBundle:
    """结果文件、制品、助手消息都正常的执行现场。"""
    tdir = tmp_path / "tdir"
    tdir.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    (work / "out").mkdir(parents=True, exist_ok=True)
    (work / "out" / "test-report.md").write_text("x" * 200, encoding="utf-8")

    state_db = tdir / "state.db"
    conn = sqlite3.connect(str(state_db))
    conn.execute("CREATE TABLE messages (role TEXT, content TEXT)")
    conn.execute("INSERT INTO messages VALUES ('assistant', 'ran tests')")
    conn.commit()
    conn.close()

    result = {"status": "done", "summary": "tests ran", "artifacts": []}
    return CollectedBundle(
        task_id="t_typed01",
        run_id=1,
        tdir=tdir,
        result_json=result,
        result_raw=json.dumps(result),
        result_path=tdir / "out" / "result.json",
        workspace_path=work,
        exit_code=0,
    )


class TestCheckTypedValidation:
    def test_test_task_with_evidence_passes(self):
        assert check_typed_validation(
            "test_task", _decl(_verification(True, "evidence"))) == ""

    def test_test_task_not_required_fails(self):
        msg = check_typed_validation("test_task", _decl(_verification(False, "evidence")))
        assert msg
        assert "required=False" in msg

    def test_test_task_source_none_fails(self):
        msg = check_typed_validation("test_task", _decl(_verification(True, "none")))
        assert msg
        assert "source=none" in msg

    def test_test_task_source_ci_fails(self):
        msg = check_typed_validation("test_task", _decl(_verification(True, "ci")))
        assert msg
        assert "source=ci" in msg

    def test_other_issue_type_ignored(self):
        assert check_typed_validation("dev_task", _decl(_verification(False, "none"))) == ""


class TestAdjudicateTypedValidation:
    def test_bad_decl_for_test_task_force_blocks(self, tmp_path):
        bundle = _make_bundle(tmp_path)
        decl = _decl(_verification(False, "none"))

        verdict = adjudicate("t_typed01", 1, bundle, decl,
                             issue_type="test_task")

        assert verdict.status == "unmet"
        assert verdict.force_block is True
        assert any("类型化验证未落实" in p for p in verdict.problems)
        assert verdict.metadata["checks_run"] == ["typed_validation"]
        assert verdict.as_dict()["force_block"] is True

    def test_good_decl_for_test_task_runs_normal_checks(self, tmp_path, monkeypatch):
        import talos.executor.adjudicate as adj
        monkeypatch.setattr(adj, "check_verification", lambda decl, bundle: ([], [], []))

        bundle = _make_bundle(tmp_path)
        decl = _decl(_verification(True, "evidence"))

        verdict = adjudicate("t_typed01", 1, bundle, decl,
                             issue_type="test_task")

        assert verdict.force_block is False
        assert verdict.status == "pass"
        checks = verdict.metadata["checks_run"]
        assert "typed_validation" not in checks
        assert "result_file" in checks and "verification" in checks

    def test_bad_decl_for_dev_task_not_intercepted(self, tmp_path):
        bundle = _make_bundle(tmp_path)
        decl = _decl(_verification(False, "none"))

        verdict = adjudicate("t_typed01", 1, bundle, decl,
                             issue_type="dev_task")

        assert verdict.force_block is False
        assert verdict.status == "pass"
        assert "typed_validation" not in verdict.metadata["checks_run"]


class TestFinalizeForceBlock:
    def test_force_block_calls_block_task_without_retry(
            self, conn, make_task, make_run):
        task_id = make_task(id="t_fb01", status="running", current_run_id=1)
        make_run(id=1, task_id=task_id, status="running")

        verdict = Verdict(
            status="unmet",
            problems=["类型化验证未落实：测试任务必须声明验证必需且以证据账本为准"
                       "（当前 required=False，source=none）"],
            force_block=True,
        )

        from unittest.mock import patch
        with patch("hermes_cli.kanban_db.block_task") as mock_block, \
             patch("hermes_cli.kanban_db.add_comment"), \
             patch("hermes_cli.kanban_db_dispatch._record_task_failure") as mock_failure:
            result = finalize(conn, task_id, 1, verdict)

        assert result == "blocked"
        mock_block.assert_called_once()
        kwargs = mock_block.call_args.kwargs
        assert kwargs["kind"] == "capability"
        assert "类型化验证未落实" in kwargs["reason"]
        mock_failure.assert_not_called()

    def test_normal_unmet_still_uses_record_task_failure(
            self, conn, make_task, make_run):
        task_id = make_task(id="t_fb02", status="running", current_run_id=1)
        make_run(id=1, task_id=task_id, status="running")

        verdict = Verdict(status="unmet", problems=["产物缺失: /work/out/x.md"])

        from unittest.mock import patch
        with patch("hermes_cli.kanban_db.block_task") as mock_block, \
             patch("hermes_cli.kanban_db.add_comment"), \
             patch("hermes_cli.kanban_db_dispatch._record_task_failure",
                   return_value=False) as mock_failure:
            result = finalize(conn, task_id, 1, verdict)

        assert result == "ready"
        mock_failure.assert_called_once()
        mock_block.assert_not_called()
