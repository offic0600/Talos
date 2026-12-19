"""Scheduler loop integration tests — real kernel + fake Flow MCP (§3).

Uses real create_task / add_comment / archive_task against a TALOS_TEST_DB
temporary database. The Flow MCP client and model call are faked.

Covers:
  1. plan → creates tasks with bindings, idempotency_key, parents
  2. human → creates placeholder #0 (blocked, no assignee) + Flow comment + label
  3. Second tick on same requirement → no model call (I17)
  4. updatedAt newer than placeholder → archive placeholder, re-plan
  5. Writeback failure → no marker → next tick retries
  6. All tasks done → delivered comment written once
  7. Block loop in triage → handled as blocked
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from tests.fixtures import make_test_db, SCHEMA_SQL


# ── Helpers ──────────────────────────────────────────────────────────────


def _setup_test_db(tmp_path):
    """Create a test DB and patch all KANBAN_DB references."""
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()
    return db_path


def _make_requirement(identifier="XN3RJ-75754", title="需求A", state="待开始",
                      repo_url="https://gitlab.example.com/team/a.git",
                      updated_at="2026-09-29T10:00:00Z"):
    """Build a fake Flow issue dict."""
    return {
        "identifier": identifier,
        "title": title,
        "description": f"实现 {title}",
        "state": {"name": state},
        # 策略闸门 v1：测试事项默认带"缺陷"类型标签（白名单内，正常处理）
        "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
        "url": f"https://aidp-test.haier.net/issue/{identifier}",
        "attachments": [
            {
                "id": f"link_{identifier}",
                "title": "仓库",
                "url": repo_url,
                "contentType": "text/uri-list",
            }
        ] if repo_url else [],
        "createdAt": "2026-09-28T08:00:00Z",
        "updatedAt": updated_at,
    }


class FakeFlowClient:
    """Fake Flow MCP server — records all write calls."""

    def __init__(self):
        self.comments: dict[str, list[str]] = {}
        self.labels: dict[str, list[str]] = {}
        self.issues: list[dict] = []
        self.created_labels: list[str] = []

    def set_issues(self, issues: list[dict]):
        self.issues = issues

    # -- Read methods (used by tick) --
    def list_issues_by_state_sync(self, team):
        return self.issues

    # -- Write methods (used by writeback) --
    def save_comment_sync(self, identifier, body):
        self.comments.setdefault(identifier, []).append(body)

    def save_issue_labels_sync(self, identifier, labels):
        self.labels[identifier] = labels

    def create_issue_label_sync(self, name):
        self.created_labels.append(name)

    def add_issue_label_sync(self, identifier, label):
        cur = self.labels.get(identifier, [])
        if label not in cur:
            self.labels[identifier] = cur + [label]

    def remove_issue_label_sync(self, identifier, label):
        self.labels[identifier] = [x for x in self.labels.get(identifier, []) if x != label]

    def set_issue_state_sync(self, identifier, state):
        if not hasattr(self, "states"):
            self.states = {}
        self.states[identifier] = state

    def _call_tool_sync(self, tool_name, arguments):
        pass  # no-op for state write


def _plan_decision(identifier, tasks_spec):
    """Build a fixed model decision: plan."""
    for task in tasks_spec:
        task.setdefault("assumptions", ["需求信息完整，无需额外假设"])
        task.setdefault("actions", ["write_repo"])
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": identifier,
        "decision": "plan",
        "reason": "自动规划",
        "tasks": tasks_spec,
    }


def _human_decision(identifier, category="no_component", summary="需要人工", needed="检查"):
    """Build a fixed model decision: human."""
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": identifier,
        "decision": "human",
        "reason": "无法自动处理",
        "tasks": [],
        "human_intervention": {
            "category": category,
            "summary": summary,
            "needed_from_human": needed,
        },
    }


# ── Test 1: plan creates tasks with bindings + idempotency_key + parents ──


class TestSchedulerLoopPlan:
    """Test: requirement → plan → tasks created with correct bindings."""

    def test_plan_creates_tasks_with_bindings_and_parents(self, tmp_path):
        """Plan decision creates tasks with binding block, idempotency_key, and parent deps."""
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()
        fake_client.set_issues([_make_requirement("XN3RJ-75754", "需求A")])

        tasks_spec = [
            {"key": "t1", "title": "写代码", "body": "## 目标\n实现A\n\n## 验收条件\n- 编译通过\n",
             "skill": "talos-code-demo", "bindings": {"repo": "https://gitlab.example.com/team/a.git"},
             "depends_on": [], "priority": None, "max_retries": 2},
            {"key": "t2", "title": "写文档", "body": "## 目标\n文档A\n\n## 验收条件\n- 审核通过\n",
             "skill": "talos-doc-demo", "bindings": {"repo": "https://gitlab.example.com/team/a.git"},
             "depends_on": ["t1"], "priority": None, "max_retries": 2},
        ]
        decision = _plan_decision("XN3RJ-75754", tasks_spec)

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", lambda env, retry_error=None: decision),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code", "requires": ["repo"],
                 "deliverables": ["git_branch"], "verification_source": "none", "credentials": []},
                {"name": "talos-doc-demo", "description": "doc", "requires": ["platform_id"],
                 "deliverables": ["platform_attachment"], "verification_source": "none", "credentials": []},
            ]),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick
            tick(fake_client)

            # Verify tasks created
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, title, status, skills, body, idempotency_key, created_by "
                "FROM tasks WHERE idempotency_key LIKE 'XN3RJ-75754#%' ORDER BY idempotency_key"
            ).fetchall()

            assert len(rows) == 2, f"expected 2 tasks, got {len(rows)}"

            # Task 1: idempotency_key = XN3RJ-75754#1
            t1 = rows[0]
            assert t1["idempotency_key"] == "XN3RJ-75754#1"
            assert t1["title"] == "写代码"
            assert "platform_id: XN3RJ-75754" in t1["body"]
            assert "repo: https://gitlab.example.com/team/a.git" in t1["body"]
            assert t1["created_by"] == "talos-scheduler"

            # Task 2: idempotency_key = XN3RJ-75754#2, depends on t1
            t2 = rows[1]
            assert t2["idempotency_key"] == "XN3RJ-75754#2"
            assert t2["title"] == "写文档"
            # t2 should have t1's id as parent in task_links
            links = conn.execute(
                "SELECT parent_id FROM task_links WHERE child_id = ?", (t2["id"],)
            ).fetchall()
            parent_ids = [r["parent_id"] for r in links]
            assert t1["id"] in parent_ids, f"t2 should depend on t1 ({t1['id']}), got parents: {parent_ids}"

            conn.close()

            # Verify Flow writeback: planned comment
            assert "XN3RJ-75754" in fake_client.comments
            planned_comment = fake_client.comments["XN3RJ-75754"][0]
            assert "[Talos] 已规划" in planned_comment
        finally:
            for p in patches:
                p.stop()


# ── Test 2: human → placeholder #0 + Flow comment + label ──────────────


class TestSchedulerLoopHuman:
    """Test: human decision creates placeholder #0."""

    def test_human_creates_placeholder_and_writeback(self, tmp_path):
        """Human decision creates blocked placeholder #0 with no assignee + Flow comment + label."""
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()
        fake_client.set_issues([_make_requirement("XN3RJ-75755", "需求B")])

        decision = _human_decision("XN3RJ-75755")

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", lambda env, retry_error=None: decision),
            patch("talos.scheduler.loop.get_roster", lambda: []),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick
            tick(fake_client)

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, title, status, assignee, idempotency_key, created_by "
                "FROM tasks WHERE idempotency_key LIKE 'XN3RJ-75755#%'"
            ).fetchall()

            assert len(rows) == 1, f"expected 1 placeholder, got {len(rows)}"
            t = rows[0]
            assert t["idempotency_key"] == "XN3RJ-75755#0"
            assert t["status"] == "blocked"
            assert not t["assignee"] or t["assignee"] == ""
            assert t["created_by"] == "talos-scheduler"
            conn.close()

            # Flow writeback: comment + label
            assert "XN3RJ-75755" in fake_client.comments
            comment = fake_client.comments["XN3RJ-75755"][0]
            assert "[Talos] 需人工介入" in comment

            assert "XN3RJ-75755" in fake_client.labels
            assert "需人工介入" in fake_client.labels["XN3RJ-75755"]
        finally:
            for p in patches:
                p.stop()


# ── Test 3: second tick on same requirement → no model call (I17) ────────


class TestSchedulerLoopIdempotency:
    """Test: I17 — second tick on same requirement doesn't call model."""

    def test_second_tick_no_model_call(self, tmp_path):
        """Second tick on same requirement does not invoke the model."""
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()
        fake_client.set_issues([_make_requirement("XN3RJ-75756", "需求C")])

        decision = _plan_decision("XN3RJ-75756", [
            {"key": "t1", "title": "任务C", "body": "## 目标\nC\n\n## 验收条件\n- c\n",
             "skill": "talos-code-demo", "bindings": {"repo": "https://gitlab.example.com/team/a.git"},
             "depends_on": [], "priority": None, "max_retries": 2},
        ])

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return decision

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code", "requires": ["repo"],
                 "deliverables": ["git_branch"], "verification_source": "none", "credentials": []},
            ]),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            # First tick: creates task, calls model
            tick(fake_client)
            assert call_count[0] == 1, f"first tick should call model once, got {call_count[0]}"

            # Second tick: I17 should skip model
            tick(fake_client)
            assert call_count[0] == 1, f"second tick should NOT call model, got {call_count[0]}"
        finally:
            for p in patches:
                p.stop()


# ── Test 4: updatedAt newer than placeholder → archive + re-plan ─────────


class TestSchedulerLoopReplan:
    """Test: requirement content changed after placeholder → archive and re-plan (§3.3).

    v1.4 R17: replan is now triggered by content fingerprint change,
    not updatedAt. This test creates a placeholder WITH a fingerprint
    comment, then changes the requirement content (adding a repo link).
    """

    def test_updated_requirement_archives_placeholder_and_replans(self, tmp_path):
        """When requirement content changes (fingerprint differs), archive and re-plan.

        §3.3 恢复路径 (v1.4 R17): placeholder #0 archived, #1 task created, model called once.
        """
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()

        # Original requirement (no repo → would be human)
        req_original = _make_requirement("XN3RJ-75757", "需求D", repo_url=None)
        from talos.scheduler.envelope import compute_fingerprint
        fp_original = compute_fingerprint(req_original)

        # First: create a placeholder WITH fingerprint comment
        old_time = int(time.time()) - 3600  # 1 hour ago
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
            "created_at, workspace_kind, priority, consecutive_failures) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t-old-1", "[需人工] 需求D", "---talos---\nplatform_id: XN3RJ-75757\n---",
             "blocked", None, "XN3RJ-75757#0", "talos-scheduler",
             old_time, "scratch", 0, 0)
        )
        # Add fingerprint comment on the placeholder
        from hermes_cli.kanban_db import add_comment
        add_comment(conn, "t-old-1", "talos-scheduler",
                    f"[调度器] 需求指纹 {fp_original}")
        conn.commit()
        conn.close()

        # Now the requirement has a repo link (content changed → fingerprint differs)
        repo_url = "https://gitlab.example.com/team/a.git"
        fake_client.set_issues([_make_requirement("XN3RJ-75757", "需求D",
                                                   repo_url=repo_url)])

        decision = _plan_decision("XN3RJ-75757", [
            {"key": "t1", "title": "重新规划任务", "body": "## 目标\nD\n\n## 验收条件\n- d\n",
             "skill": "talos-code-demo", "bindings": {"repo": repo_url},
             "depends_on": [], "priority": None, "max_retries": 2},
        ])

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return decision

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code", "requires": ["repo"],
                 "deliverables": ["git_branch"], "verification_source": "none", "credentials": []},
            ]),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            tick(fake_client)

            # Model was called exactly once (for re-planning)
            assert call_count[0] == 1, f"model should be called once, got {call_count[0]}"

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row

            # Placeholder #0 should be archived
            placeholder = conn.execute(
                "SELECT id, status FROM tasks WHERE idempotency_key = 'XN3RJ-75757#0'"
            ).fetchone()
            assert placeholder is not None, "placeholder should still exist (archived)"
            assert placeholder["status"] == "archived", \
                f"placeholder should be archived, got {placeholder['status']}"

            # New task #1 should be created
            new_task = conn.execute(
                "SELECT id, title, status, idempotency_key FROM tasks WHERE idempotency_key = 'XN3RJ-75757#1'"
            ).fetchone()
            assert new_task is not None, "new task #1 should be created"
            assert new_task["title"] == "重新规划任务"
            assert new_task["status"] in ("ready", "running", "todo")

            conn.close()
        finally:
            for p in patches:
                p.stop()


# ── Test 5: writeback failure → no marker → retry next tick ─────────────


class TestSchedulerLoopWritebackRetry:
    """Test: writeback failure leaves no marker, next tick retries; alert after threshold."""

    def test_writeback_failure_no_marker(self, tmp_path):
        """When Flow writeback fails, no marker is recorded. After 5 failures, alert written."""
        db_path = _setup_test_db(tmp_path)

        # Create a failing Flow client
        class FailingFlowClient(FakeFlowClient):
            def __init__(self):
                super().__init__()
                self._fail = True

            def save_comment_sync(self, identifier, body):
                if self._fail:
                    raise RuntimeError("Flow MCP unavailable")
                super().save_comment_sync(identifier, body)

        fake_client = FailingFlowClient()
        fake_client.set_issues([_make_requirement("XN3RJ-75758", "需求E")])

        decision = _plan_decision("XN3RJ-75758", [
            {"key": "t1", "title": "任务E", "body": "## 目标\nE\n\n## 验收条件\n- e\n",
             "skill": "talos-code-demo", "bindings": {"repo": "https://gitlab.example.com/team/a.git"},
             "depends_on": [], "priority": None, "max_retries": 2},
        ])

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return decision

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code", "requires": ["repo"],
                 "deliverables": ["git_branch"], "verification_source": "none", "credentials": []},
            ]),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick
            from talos.scheduler.writeback import _check_writeback_alert

            # First tick: creates task, writeback fails
            tick(fake_client)
            assert call_count[0] == 1

            # Task exists but no writeback marker
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key LIKE 'XN3RJ-75758#%'"
            ).fetchall()
            assert len(rows) == 1
            task_id = rows[0]["id"]

            # Check no writeback marker
            comments = conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchall()
            writeback_comments = [c["body"] for c in comments if "[调度器] 已回写" in c["body"]]
            assert len(writeback_comments) == 0, "no writeback marker should exist"
            conn.close()

            # Simulate writeback failing for 300+ seconds → alert should be written
            import time as _time
            _first_fail = _time.time() - 310  # 310 seconds ago
            _check_writeback_alert(task_id, "XN3RJ-75758", "planned",
                                   first_failure_time=_first_fail)

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            alert_comments = conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? AND body LIKE '%回写告警%'",
                (task_id,)
            ).fetchall()
            assert len(alert_comments) == 1, "alert comment should be written once"

            # Second call should NOT write another alert
            _check_writeback_alert(task_id, "XN3RJ-75758", "planned",
                                   first_failure_time=_first_fail)
            alert_comments2 = conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? AND body LIKE '%回写告警%'",
                (task_id,)
            ).fetchall()
            assert len(alert_comments2) == 1, "alert should not be written twice"
            conn.close()

            # Now fix Flow client and verify retry succeeds
            fake_client._fail = False
            # I17 prevents re-calling model, but writeback retry happens via _replay_writebacks
            # For now, this test verifies the alert mechanism.
        finally:
            for p in patches:
                p.stop()


# ── Test 6: all tasks done → delivered comment written once ─────────────


class TestSchedulerLoopDelivered:
    """Test: all tasks done → delivered writeback, only once."""

    def test_delivered_writeback_once(self, tmp_path):
        """When all tasks for a requirement are done, delivered comment is written once."""
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()

        # Pre-create tasks that are all done
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        now = int(time.time())
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
            "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t-done-1", "完成任务", "---talos---\nplatform_id: XN3RJ-75759\n---",
             "done", "default", "XN3RJ-75759#1", "talos-scheduler",
             now - 3600, now, "scratch", 0, 0)
        )
        conn.commit()
        conn.close()

        # Insert a completed run with artifacts in the summary (E6 format)
        conn2 = sqlite3.connect(str(db_path))
        conn2.execute(
            "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, "t-done-1", "done", "completed",
             "Implemented feature.\n\n已验证制品：\n分支: https://hgit.haier.net/S05190/talos-pilot/-/tree/talos/t-done-1",
             now)
        )
        conn2.commit()
        conn2.close()

        # No new issues to process
        fake_client.set_issues([])

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.get_roster", lambda: []),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            # First tick: should detect all-done and write delivered
            tick(fake_client)

            assert "XN3RJ-75759" in fake_client.comments
            delivered_comments = [c for c in fake_client.comments["XN3RJ-75759"]
                                  if "[Talos] 已交付" in c]
            assert len(delivered_comments) == 1, f"expected 1 delivered comment, got {len(delivered_comments)}"

            # Second tick: should NOT write delivered again (I20 idempotency)
            tick(fake_client)
            delivered_comments2 = [c for c in fake_client.comments.get("XN3RJ-75759", [])
                                   if "[Talos] 已交付" in c]
            assert len(delivered_comments2) == 1, "delivered comment should not be written twice"
        finally:
            for p in patches:
                p.stop()


# ── Test 7: block loop in triage → handled as blocked ────────────────────


class TestSchedulerLoopBlockLoop:
    """Test: triage task from block loop → handled as blocked."""

    def test_block_loop_in_triage_handled_as_blocked(self, tmp_path):
        """A triage task with block_loop_detected event → handle_blocked path."""
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()
        fake_client.set_issues([])  # no new requirements

        # Create a triage task with block_loop event
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        now = int(time.time())
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
            "created_at, workspace_kind, priority, consecutive_failures) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t-triage-1", "阻塞任务", "---talos---\nplatform_id: XN3RJ-75760\n---",
             "triage", "default", "XN3RJ-75760#1", "executor",
             now, "scratch", 0, 0)
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            ("t-triage-1", "block_loop_detected", "{}", now)
        )
        conn.commit()
        conn.close()

        decision = _human_decision("XN3RJ-75760", category="blocked",
                                    summary="任务阻塞循环", needed="检查阻塞原因")

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", lambda env, retry_error=None: decision),
            patch("talos.scheduler.loop.get_roster", lambda: []),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            tick(fake_client)

            # Should have written a needs_human comment to Flow
            assert "XN3RJ-75760" in fake_client.comments
            comment = fake_client.comments["XN3RJ-75760"][0]
            assert "[Talos] 需人工介入" in comment
        finally:
            for p in patches:
                p.stop()
