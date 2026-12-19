"""Test: R12 proposal task key = <pid>#p<proposal_task_id> (v1.3).

(a) Proposal → plan → formal task has key <pid>#p<proposal_task_id>,
    not done yet → requirements_all_done returns False.
(b) Same proposal processed twice → only 1 task created (idempotency).
"""
import sqlite3


class TestR12ProposalKey:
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

    def test_a_proposal_task_key_and_not_delivered(self, tmp_path, monkeypatch):
        """(a) Proposal → plan → formal task has key <pid>#p<proposal_task_id>;
        task not done → requirements_all_done returns False."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a proposal task in triage
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_prop', '提案: test', '---talos---\nplatform_id: XN3RJ-P12\nproposal_of: t_parent\n---\n\ntest proposal',
                    'triage', 'talos-scheduler', 'XN3RJ-P12#prop1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        created_tasks = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-P12": "issue_p12"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_p12",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-P12"}
            def save_comment_sync(self, identifier, body):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            return {
                "schema": 1, "event": "proposed_subtask",
                "platform_id": "XN3RJ-P12",
                "decision": "plan", "reason": "test",
                "tasks": [{"title": "实现子任务",
                           "body": "test subtask\n\n## 验收条件\n- 功能实现",
                           "assumptions": ["需求信息完整，无需额外假设"],
                           "actions": ["write_repo"],
                           "skill": "talos-code-demo", "key": "t1"}],
            }

        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: board.get_triage_tasks())
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: board.requirements_all_done(pid))
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        loop.tick(FakeFlowClient())

        # Verify: formal task has key XN3RJ-P12#pt_prop
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        formal = conn.execute(
            "SELECT id, status, idempotency_key FROM tasks "
            "WHERE idempotency_key LIKE 'XN3RJ-P12#%' AND status != 'archived'"
        ).fetchall()
        # Should have the formal task (not the archived proposal)
        formal_keys = [r["idempotency_key"] for r in formal]
        assert "XN3RJ-P12#pt_prop" in formal_keys, \
            f"Expected key 'XN3RJ-P12#pt_prop', got: {formal_keys}"

        # Task not done → requirements_all_done should be False
        assert not board.requirements_all_done("XN3RJ-P12"), \
            "Formal task is ready (not done), should not be all-done"
        conn.close()

    def test_b_same_proposal_twice_only_one_task(self, tmp_path, monkeypatch):
        """(b) Same proposal processed twice → only 1 formal task created."""
        from talos.scheduler import loop, constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_prop', '提案: test', '---talos---\nplatform_id: XN3RJ-P12B\nproposal_of: t_parent\n---\n\ntest proposal',
                    'triage', 'talos-scheduler', 'XN3RJ-P12B#prop1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        class FakeFlowClient:
            _id_cache = {"XN3RJ-P12B": "issue_p12b"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_p12b",
                        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-P12B"}
            def save_comment_sync(self, identifier, body):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            async def close(self):
                pass

        call_count = [0]

        def mock_call_model(env, retry_error=None):
            call_count[0] += 1
            return {
                "schema": 1, "event": "proposed_subtask",
                "platform_id": "XN3RJ-P12B",
                "decision": "plan", "reason": "test",
                "tasks": [{"title": "实现子任务",
                           "body": "test subtask\n\n## 验收条件\n- 功能实现",
                           "assumptions": ["需求信息完整，无需额外假设"],
                           "actions": ["write_repo"],
                           "skill": "talos-code-demo", "key": "t1"}],
            }

        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: board.get_triage_tasks())
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        # First tick: creates formal task, archives proposal
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        loop.tick(FakeFlowClient())

        # Count formal tasks with key XN3RJ-P12B#pt_prop
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT COUNT(*) as cnt FROM tasks WHERE idempotency_key = 'XN3RJ-P12B#pt_prop'"
        ).fetchone()
        assert rows["cnt"] == 1, f"After first tick, expected 1 formal task, got {rows['cnt']}"
        conn.close()

        # Second tick: proposal is archived, should not create another task
        # board_has_tasks now True (formal task exists), but proposal is archived
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: True)
        loop.tick(FakeFlowClient())

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT COUNT(*) as cnt FROM tasks WHERE idempotency_key = 'XN3RJ-P12B#pt_prop'"
        ).fetchone()
        assert rows["cnt"] == 1, \
            f"After second tick, still expected 1 formal task, got {rows['cnt']}"
        conn.close()
