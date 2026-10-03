"""Test: S7 fallback Flow comments (v1.2 §5).

Rules:
- Only when model fails twice (parse error / invalid) → use fallback text.
- When model gives a valid decision → use model's summary verbatim.
- no_component is a valid business reason, must keep model's original text.
- Technical terms (capability/I11/绑定/skill) must NOT appear in Flow comments
  when fallback is used.
- Executor raw reasons / parse errors only go to kanban task comments, not Flow.
"""
import sqlite3
import json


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
        conn.commit()
        conn.close()
        return str(db_path)

    def test_a_planning_two_parse_failures_fallback(self, tmp_path, monkeypatch):
        """(a) Planning: two parse failures → Flow comment = planning fallback."""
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
            async def close(self):
                pass

        # Mock call_model to always fail parse (returns _parse_failed like real call_model)
        def mock_call_model(env, retry_error=None):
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
        def mock_validate(decision, env):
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