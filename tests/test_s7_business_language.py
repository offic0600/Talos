"""Test: S7 fallback Flow comments (v1.2 §5).

Rules:
- Only when model fails twice (parse error / invalid) → use fallback text.
- When model gives a valid decision → use model's summary verbatim.
- no_component is a valid business reason, must keep model's original text.
- Technical terms (capability/I11/绑定/skill) must NOT appear in Flow comments
  when fallback is used.
- Executor raw reasons / parse errors only go to kanban task comments, not Flow.
"""
import os
import sqlite3
import json
import time


class TestS7FallbackFlowComments:
    """S7: Flow comment fallback per v1.2 §5."""

    def _setup_db(self, tmp_path):
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
            status TEXT, priority INTEGER, created_by TEXT, created_at REAL,
            started_at REAL, completed_at REAL, workspace_kind TEXT,
            workspace_path TEXT, claim_lock TEXT, claim_expires REAL,
            tenant TEXT, result TEXT, idempotency_key TEXT,
            consecutive_failures INTEGER, worker_pid INTEGER,
            last_failure_error TEXT, max_runtime_seconds INTEGER,
            last_heartbeat_at REAL, current_run_id INTEGER,
            workflow_template_id TEXT, current_step_key TEXT,
            skills TEXT, max_retries INTEGER, branch_name TEXT,
            project_id TEXT, model_override TEXT, provider_override TEXT,
            reasoning_effort TEXT, goal_mode INTEGER, goal_max_turns INTEGER,
            session_id TEXT, block_kind TEXT, block_recurrences INTEGER,
            completion_contract TEXT, worker_started_at REAL
        )""")
        conn.execute("""CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, author TEXT, body TEXT, created_at REAL
        )""")
        conn.execute("""CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT, created_at REAL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS task_runs (
            id INTEGER PRIMARY KEY, task_id TEXT, status TEXT,
            outcome TEXT, summary TEXT, started_at INTEGER NOT NULL
        )""")
        conn.commit()
        conn.close()
        return str(db_path)

    def test_a_planning_two_parse_failures_fallback(self, tmp_path, monkeypatch):
        """(a) Planning: two parse failures → #0 placeholder, Flow fallback comment,
        human label, writeback marker; second tick: model_call=0, no extra comment."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        flow_comments = []
        flow_labels = []
        call_count = [0]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-TEST": "issue_test"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-TEST", "title": "test",
                         "description": "test", "id": "issue_test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}]
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_test",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}
            async def save_comment(self, issueId, body):
                flow_comments.append(body)
            def save_comment_sync(self, identifier, body):
                flow_comments.append(body)
            async def create_issue_label(self, name, teamId):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                flow_labels.append((identifier, labels))
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                flow_labels.append((identifier, [label]))
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            call_count[0] += 1
            return {"_parse_failed": True,
                    "schema": 1, "event": env.get("event", "new_requirement"),
                    "platform_id": env["requirement"]["platform_id"],
                    "decision": "human", "reason": "Expecting ',' delimiter: line 3 column 15",
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "调度器模型输出无法解析",
                                           "needed_from_human": "检查模型输出格式"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        # First tick
        loop.tick(FakeFlowClient())

        expected = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
        assert len(flow_comments) > 0, f"No Flow comment written. flow_comments={flow_comments}"
        assert flow_comments[0] == expected, \
            f"Flow comment mismatch:\n  expected: {expected}\n  got: {flow_comments[0]}"

        # #0 placeholder exists on board
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        placeholder = conn.execute(
            "SELECT id, status, idempotency_key FROM tasks WHERE idempotency_key = 'XN3RJ-TEST#0'"
        ).fetchone()
        assert placeholder is not None, "#0 placeholder should exist"
        assert placeholder["status"] == "blocked", f"#0 should be blocked, got {placeholder['status']}"

        # Human label was set on Flow
        assert len(flow_labels) > 0, "No Flow labels set"
        assert "需人工介入" in flow_labels[0][1], f"Expected human label, got {flow_labels[0]}"

        # Writeback marker exists on placeholder
        from talos.scheduler.board import get_task_comments
        comments = get_task_comments(placeholder["id"])
        assert any("已回写 needs_human" in c for c in comments), \
            f"Writeback marker missing on placeholder. Comments: {comments}"

        # model called exactly 2 (initial + 1 retry)
        assert call_count[0] == 2, f"model_call should be 2 after first tick, got {call_count[0]}"

        conn.close()

        # Second tick: board_has_tasks now True → skip, model_call stays 2, no extra comment
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: True)
        comments_before = len(flow_comments)
        call_before = call_count[0]

        loop.tick(FakeFlowClient())

        assert call_count[0] == call_before, \
            f"model_call should not increase on second tick, got {call_count[0]} (was {call_before})"
        assert len(flow_comments) == comments_before, \
            f"No extra Flow comment on second tick, got {len(flow_comments)} (was {comments_before})"

    def test_b_blocked_two_failures_fallback(self, tmp_path, monkeypatch):
        """(b) Blocked translation: two failures → Flow comment = blocked fallback,
        and must NOT contain capability/I11/绑定/skill."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a blocked task with binding block
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, status, idempotency_key, created_by, skills, block_kind, body)
            VALUES ('t_blocked', 'test blocked', 'blocked',
                    'XN3RJ-75999#1', 'talos-scheduler', '["talos-code-demo"]', 'I11',
                    '---talos---\nplatform_id: XN3RJ-75999\n---\n\ntest body')""")
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-75999": "issue_75999"}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def save_comment(self, issueId, body):
                flow_comments.append(body)
            def save_comment_sync(self, identifier, body):
                flow_comments.append(body)
            async def create_issue_label(self, name, teamId):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        # Mock call_model to always fail parse (returns _parse_failed like real call_model)
        def mock_call_model(env, retry_error=None):
            return {"_parse_failed": True,
                    "schema": 1, "event": env.get("event", "blocked_task"),
                    "platform_id": env["requirement"]["platform_id"],
                    "decision": "human", "reason": "Expecting ',' delimiter: line 5 column 20",
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "调度器模型输出无法解析",
                                           "needed_from_human": "检查模型输出格式"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: True)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: board.get_blocked_tasks())
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        expected = "[Talos] 需人工介入：该任务自动执行未能完成，技术人员会在看板上处理。"
        assert len(flow_comments) > 0, f"No Flow comment written. flow_comments={flow_comments}"
        actual = flow_comments[0]
        assert actual == expected, \
            f"Flow comment mismatch:\n  expected: {expected}\n  got: {actual}"
        forbidden = ["capability", "I11", "绑定", "skill", "JSON"]
        for word in forbidden:
            assert word not in actual, f"Forbidden term '{word}' in Flow comment: {actual}"

    def test_c_valid_human_no_component_keeps_model_summary(self, tmp_path, monkeypatch):
        """(c) Model gives valid human decision with category=no_component →
        Flow comment must contain model's summary verbatim (regression)."""
        from talos.scheduler import loop, constants

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-TEST": "issue_test"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-TEST", "title": "test",
                         "description": "test", "id": "issue_test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}]
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_test",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}
            async def save_comment(self, issueId, body):
                flow_comments.append(body)
            def save_comment_sync(self, identifier, body):
                flow_comments.append(body)
            async def create_issue_label(self, name, teamId):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        model_summary = "当前花名册中没有能处理此需求的组件，需要人工评估并指定合适的执行组件。"
        # Mock call_model to return a valid human decision with no_component
        def mock_call_model(env, retry_error=None):
            return {
                "schema": 1, "event": "new_requirement",
                "platform_id": "XN3RJ-TEST",
                "decision": "human", "reason": "no suitable skill",
                "tasks": [],
                "human_intervention": {
                    "category": "no_component",
                    "summary": model_summary,
                    "needed_from_human": "请评估并指定合适的执行组件",
                },
            }
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "_create_placeholder", lambda *a, **kw: "t_placeholder")
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        assert len(flow_comments) > 0, f"No Flow comment written. flow_comments={flow_comments}"
        actual = flow_comments[0]
        assert model_summary in actual, \
            f"Model summary must be in Flow comment verbatim.\n  expected to contain: {model_summary}\n  got: {actual}"

    def test_d_validation_failure_fallback(self, tmp_path, monkeypatch):
        """(d) Two V1-V10 validation failures → Flow comment = planning fallback."""
        from talos.scheduler import loop, constants
        from talos.scheduler.validate import ValidationError

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-TEST": "issue_test"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-TEST", "title": "test",
                         "description": "test", "id": "issue_test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}]
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_test",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}
            def save_comment_sync(self, identifier, body):
                flow_comments.append(body)
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        # Mock call_model to return a valid-looking but invalid decision
        def mock_call_model(env, retry_error=None):
            return {
                "schema": 1, "event": "new_requirement",
                "platform_id": "XN3RJ-TEST",
                "decision": "plan", "reason": "test",
                "tasks": [],  # V3: plan with no tasks → validation failure
            }
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        # Mock validate to always fail
        def mock_validate(decision, env, clarification=None):
            raise ValidationError(rule="V3", detail="plan decision must have at least one task")
        monkeypatch.setattr(loop, "validate", mock_validate)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "_create_placeholder", lambda *a, **kw: "t_placeholder")
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        expected = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
        assert len(flow_comments) > 0, f"No Flow comment written. flow_comments={flow_comments}"
        assert flow_comments[0] == expected, \
            f"Flow comment mismatch:\n  expected: {expected}\n  got: {flow_comments[0]}"

    def test_e_model_call_exactly_2_on_two_failures(self, tmp_path, monkeypatch):
        """(e) Two parse failures → model_call exactly 2 (not duplicated)."""
        from talos.scheduler import loop, constants

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)

        flow_comments = []
        call_count = [0]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-TEST": "issue_test"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-TEST", "title": "test",
                         "description": "test", "id": "issue_test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}]
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_test",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}
            def save_comment_sync(self, identifier, body):
                flow_comments.append(body)
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            call_count[0] += 1
            return {"_parse_failed": True,
                    "schema": 1, "event": env.get("event", "new_requirement"),
                    "platform_id": env["requirement"]["platform_id"],
                    "decision": "human", "reason": "parse error",
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "fail", "needed_from_human": "check"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "_create_placeholder", lambda *a, **kw: "t_placeholder")
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        assert call_count[0] == 2, \
            f"model_call should be exactly 2 (initial + 1 retry), got {call_count[0]}"

    def test_f_fallback_writeback_failure_retries_next_tick(self, tmp_path, monkeypatch):
        """(f) Fallback writeback fails → next tick retries (I19)."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        flow_comments = []
        writeback_should_fail = [True]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-TEST": "issue_test"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-TEST", "title": "test",
                         "description": "test", "id": "issue_test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}]
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_test",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-TEST"}
            def save_comment_sync(self, identifier, body):
                if writeback_should_fail[0]:
                    raise RuntimeError("Flow temporarily unavailable")
                flow_comments.append(body)
            def save_issue_labels_sync(self, identifier, labels):
                if writeback_should_fail[0]:
                    raise RuntimeError("Flow temporarily unavailable")
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            return {"_parse_failed": True,
                    "schema": 1, "event": env.get("event", "new_requirement"),
                    "platform_id": env["requirement"]["platform_id"],
                    "decision": "human", "reason": "parse error",
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "fail", "needed_from_human": "check"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        # First tick: writeback fails
        loop.tick(FakeFlowClient())
        assert len(flow_comments) == 0, "Flow comment should not be written on failure"

        # #0 placeholder exists but no writeback marker
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        placeholder = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key = 'XN3RJ-TEST#0'"
        ).fetchone()
        assert placeholder is not None, "#0 placeholder should exist even if writeback failed"
        conn.close()

        # Second tick: board_has_tasks True → _replay_writebacks should retry
        writeback_should_fail[0] = False
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: True)

        loop.tick(FakeFlowClient())

        # Now Flow comment should be written (retried)
        expected = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
        assert len(flow_comments) > 0, \
            f"Flow comment should be written on retry. flow_comments={flow_comments}"
        assert flow_comments[0] == expected, \
            f"Flow comment mismatch on retry:\n  expected: {expected}\n  got: {flow_comments[0]}"

    def test_g_handle_proposal_two_failures_fallback(self, tmp_path, monkeypatch):
        """(g) handle_proposal: two parse failures → fallback on parent requirement."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a proposal task in triage
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_proposal', '提案: test', '---talos---\nplatform_id: XN3RJ-PROP\nproposal_of: t_parent\n---\n\ntest proposal',
                    'triage', 'talos-scheduler', 'XN3RJ-PROP#prop1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-PROP": "issue_prop"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_prop",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-PROP"}
            def save_comment_sync(self, identifier, body):
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            return {"_parse_failed": True,
                    "schema": 1, "event": env.get("event", "proposed_subtask"),
                    "platform_id": env["requirement"]["platform_id"],
                    "decision": "human", "reason": "parse error",
                    "tasks": [],
                    "human_intervention": {"category": "parse_error",
                                           "summary": "fail", "needed_from_human": "check"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: True)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: board.get_triage_tasks())
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        # Fallback written on parent requirement
        expected = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
        assert len(flow_comments) > 0, f"No Flow comment written. flow_comments={flow_comments}"
        identifier, body = flow_comments[0]
        assert identifier == "XN3RJ-PROP", \
            f"Flow comment should be on parent requirement XN3RJ-PROP, got {identifier}"
        assert body == expected, \
            f"Flow comment mismatch:\n  expected: {expected}\n  got: {body}"

        # v1.2 §3.7: NO #0 placeholder created for proposal fallback
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        placeholder = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key = 'XN3RJ-PROP#0'"
        ).fetchone()
        assert placeholder is None, \
            "v1.2 §3.7: proposal fallback must NOT create #0 placeholder"

        # Proposal task should be archived
        proposal = conn.execute(
            "SELECT status FROM tasks WHERE id = 't_proposal'"
        ).fetchone()
        assert proposal is not None, "proposal task should still exist"
        assert proposal["status"] == "archived", \
            f"proposal should be archived, got {proposal['status']}"

        # Writeback marker should be on the proposal task (parent task)
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_proposal' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        # v1.3 §5: key=提案任务号 (task_id), not platform_id
        has_pending = any("[调度器] 待回写 needs_human t_proposal:" in c for c in comment_texts)
        has_done = any("[调度器] 已回写 needs_human t_proposal" in c for c in comment_texts)
        assert has_pending, f"pending writeback marker missing on proposal task: {comment_texts}"
        assert has_done, f"writeback done marker missing on proposal task: {comment_texts}"
        conn.close()

    def test_h_proposal_fallback_then_delivered_still_triggers(self, tmp_path, monkeypatch):
        """(h) After proposal fallback, if parent task completes,
        the requirement can still trigger delivered writeback.

        requirements_all_done excludes #0 (NOT LIKE '%#0'). Since proposal
        fallback no longer creates #0, only #1+ tasks count. When #1 is done,
        requirements_all_done returns True → delivered writeback fires.
        """
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_delivered

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Simulate state AFTER proposal fallback: proposal archived, #1 task done
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES
            ('t_proposal', '提案: test', '---talos---\nplatform_id: XN3RJ-PROP\nproposal_of: t_parent\n---\n\ntest proposal',
             'archived', 'talos-scheduler', 'XN3RJ-PROP#prop1', 'talos-scheduler', '[]',
             1790756000, 'scratch', 0, 0),
            ('t_task1', '实现功能A', '---talos---\nplatform_id: XN3RJ-PROP\n---\n\ntest task',
             'done', 'default', 'XN3RJ-PROP#1', 'talos-scheduler', '[]',
             1790756100, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-PROP": "issue_prop"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_prop",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-PROP"}
            def save_comment_sync(self, identifier, body):
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)
        monkeypatch.setattr(constants, "log_event", lambda kind, **kw: None)

        # Check: requirements_all_done should return True (no #0, #1 is done)
        assert board.requirements_all_done("XN3RJ-PROP"), \
            "requirements_all_done should be True when #1 is done and no #0 exists"

        # Insert a completed run with artifacts in the summary (E6 format)
        conn2 = sqlite3.connect(db_path)
        conn2.execute(
            "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, "t_task1", "done", "completed",
             "Implemented feature.\n\n已验证制品：\n分支: https://hgit.haier.net/S05190/talos-pilot/-/tree/talos/t_task1",
             int(time.time()))
        )
        conn2.commit()
        conn2.close()

        # Run _check_delivered — should write delivered comment
        loop._check_delivered(FakeFlowClient())

        assert len(flow_comments) > 0, \
            f"Delivered writeback should fire. flow_comments={flow_comments}"
        identifier, body = flow_comments[0]
        assert identifier == "XN3RJ-PROP"
        assert "[Talos] 已交付" in body, f"Expected delivered comment, got: {body}"

    def test_i_planned_writeback_failure_replays_same_text(self, tmp_path, monkeypatch):
        """(i) planned writeback fails → next tick replays exact same text →
        '已回写' marker written → following tick does not replay again."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_planned

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a task #1 (created by scheduler) for XN3RJ-PLAN
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_plan1', '实现功能X', '---talos---\nplatform_id: XN3RJ-PLAN\n---\n\ntest',
                    'ready', 'default', 'XN3RJ-PLAN#1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []
        fail_once = [True]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-PLAN": "issue_plan"}
            _issue_cache = {}
            def save_comment_sync(self, identifier, body):
                if fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("Flow temporarily unavailable")
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)
        monkeypatch.setattr(constants, "log_event", lambda kind, **kw: None)

        # First attempt: writeback_planned fails
        tasks = [{"task_id": "t_plan1", "title": "实现功能X", "key": "t1"}]
        result = writeback_planned(FakeFlowClient(), "XN3RJ-PLAN", "t_plan1", tasks, "测试规划")
        assert result is False, "First writeback_planned should fail"

        # Verify pending marker exists with full text
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_plan1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        pending = [c for c in comment_texts if c.startswith("[调度器] 待回写 planned XN3RJ-PLAN:")]
        assert len(pending) == 1, f"Expected 1 pending marker, got {len(pending)}: {comment_texts}"
        expected_text = pending[0][len("[调度器] 待回写 planned XN3RJ-PLAN: "):]
        # Verify no '已回写' marker yet
        done = [c for c in comment_texts if "[调度器] 已回写 planned XN3RJ-PLAN" in c]
        assert len(done) == 0, "Should not have '已回写' marker after failure"
        conn.close()

        # Second tick: replay via _replay_writebacks
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-PLAN")

        # Flow received the same text
        assert len(flow_comments) == 1, \
            f"Should have 1 Flow comment after replay, got {len(flow_comments)}: {flow_comments}"
        identifier, body = flow_comments[0]
        assert identifier == "XN3RJ-PLAN"
        assert body == expected_text, \
            f"Replay text mismatch:\n  expected: {expected_text}\n  got: {body}"

        # Verify '已回写' marker now exists
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_plan1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        done = [c for c in comment_texts if "[调度器] 已回写 planned XN3RJ-PLAN" in c]
        assert len(done) == 1, "Should have '已回写' marker after replay"
        conn.close()

        # Third tick: should not replay again
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-PLAN")
        assert len(flow_comments) == 1, \
            f"Should not replay again after '已回写'. flow_comments={flow_comments}"

    def test_j_delivered_writeback_failure_replays_same_text(self, tmp_path, monkeypatch):
        """(j) delivered writeback fails → next tick replays exact same text →
        '已回写' marker written → following tick does not replay again."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_delivered

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a done task #1 for XN3RJ-DELIV
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_deliv1', '实现功能Y', '---talos---\nplatform_id: XN3RJ-DELIV\n---\n\ntest',
                    'done', 'default', 'XN3RJ-DELIV#1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []
        fail_once = [True]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-DELIV": "issue_deliv"}
            _issue_cache = {}
            def save_comment_sync(self, identifier, body):
                if fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("Flow temporarily unavailable")
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)
        monkeypatch.setattr(constants, "log_event", lambda kind, **kw: None)

        # First attempt: writeback_delivered fails
        artifacts = [{"kind": "git_branch", "repo": "https://hgit.haier.net/test/repo", "branch": "main"}]
        result = writeback_delivered(FakeFlowClient(), "XN3RJ-DELIV", "t_deliv1", artifacts)
        assert result is False, "First writeback_delivered should fail"

        # Verify pending marker exists
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_deliv1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        pending = [c for c in comment_texts if c.startswith("[调度器] 待回写 delivered XN3RJ-DELIV:")]
        assert len(pending) == 1, f"Expected 1 pending marker, got {len(pending)}: {comment_texts}"
        expected_text = pending[0][len("[调度器] 待回写 delivered XN3RJ-DELIV: "):]
        conn.close()

        # Second tick: replay
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-DELIV")

        assert len(flow_comments) == 1, \
            f"Should have 1 Flow comment after replay, got {len(flow_comments)}: {flow_comments}"
        identifier, body = flow_comments[0]
        assert identifier == "XN3RJ-DELIV"
        assert body == expected_text, \
            f"Replay text mismatch:\n  expected: {expected_text}\n  got: {body}"

        # Verify '已回写' marker exists
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_deliv1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        done = [c for c in comment_texts if "[调度器] 已回写 delivered XN3RJ-DELIV" in c]
        assert len(done) == 1, "Should have '已回写' marker after replay"
        conn.close()

        # Third tick: no replay
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-DELIV")
        assert len(flow_comments) == 1, \
            f"Should not replay again. flow_comments={flow_comments}"

    def test_k_blocked_writeback_failure_replays_same_text(self, tmp_path, monkeypatch):
        """(k) blocked writeback fails → next tick replays exact same text →
        '已回写' marker written → following tick does not replay again."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a blocked task for XN3RJ-BLK
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_blk1', 'test blocked', '---talos---\nplatform_id: XN3RJ-BLK\n---\n\ntest',
                    'blocked', 'default', 'XN3RJ-BLK#1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []
        fail_once = [True]

        class FakeFlowClient:
            _id_cache = {"XN3RJ-BLK": "issue_blk"}
            _issue_cache = {}
            def save_comment_sync(self, identifier, body):
                if fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("Flow temporarily unavailable")
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                if fail_once[0]:
                    raise RuntimeError("Flow temporarily unavailable")
            def create_issue_label_sync(self, name):
                pass
            def add_issue_label_sync(self, identifier, label):
                pass
            def remove_issue_label_sync(self, identifier, label):
                pass
            def set_issue_state_sync(self, identifier, state):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)
        monkeypatch.setattr(constants, "log_event", lambda kind, **kw: None)

        # First attempt: writeback_blocked fails
        fallback = "[Talos] 需人工介入：该任务自动执行未能完成，技术人员会在看板上处理。"
        result = writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1", raw_body=fallback)
        assert result is False, "First writeback_blocked should fail"

        # Verify pending marker exists with full text
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_blk1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        pending = [c for c in comment_texts if c.startswith("[调度器] 待回写 blocked XN3RJ-BLK:")]
        assert len(pending) == 1, f"Expected 1 pending marker, got {len(pending)}: {comment_texts}"
        expected_text = pending[0][len("[调度器] 待回写 blocked XN3RJ-BLK: "):]
        done = [c for c in comment_texts if "[调度器] 已回写 blocked XN3RJ-BLK" in c]
        assert len(done) == 0, "Should not have '已回写' marker after failure"
        conn.close()

        # Second tick: replay via _replay_writebacks
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-BLK")

        assert len(flow_comments) == 1, \
            f"Should have 1 Flow comment after replay, got {len(flow_comments)}: {flow_comments}"
        identifier, body = flow_comments[0]
        assert identifier == "XN3RJ-BLK"
        assert body == expected_text, \
            f"Replay text mismatch:\n  expected: {expected_text}\n  got: {body}"

        # Verify '已回写' marker exists
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_blk1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        done = [c for c in comment_texts if "[调度器] 已回写 blocked XN3RJ-BLK" in c]
        assert len(done) == 1, "Should have '已回写' marker after replay"
        conn.close()

        # Third tick: no replay
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-BLK")
        assert len(flow_comments) == 1, \
            f"Should not replay again. flow_comments={flow_comments}"