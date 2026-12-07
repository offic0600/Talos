"""Test: §5 对照表 — needs_human (提案转人) key=提案任务号 (v1.3 §5).

v1.3 §5 L190:
  needs_human（提案转人）→ 父任务，key=提案任务号

Current bug: writeback_needs_human uses platform_id as key for all calls,
including proposal fallback. Should use task_id (proposal task number) as key.
"""
import sqlite3
import time


class TestS5ProposalKey:
    """§5: needs_human (proposal) key = proposal task number."""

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

    def test_a_proposal_needs_human_uses_task_id_as_key(self, tmp_path, monkeypatch):
        """(a) Proposal fallback writeback: key=task_id (提案任务号),
        NOT platform_id (需求号)."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_needs_human

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a proposal task (parent task for writeback)
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_prop1', '提案: test', '---talos---\nplatform_id: XN3RJ-PROP\nproposal_of: t_parent\n---\n\ntest',
                    'blocked', 'talos-scheduler', 'XN3RJ-PROP#prop1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-PROP": "issue_prop"}
            _issue_cache = {}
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

        # Call writeback_needs_human with key=task_id (proposal task number)
        body = "[Talos] 需人工介入：系统未能自动拆解该需求，技术人员会跟进处理。"
        result = writeback_needs_human(FakeFlowClient(), "XN3RJ-PROP", "t_prop1",
                                        raw_body=body, key="t_prop1")
        assert result is True, "writeback_needs_human should succeed"

        # Verify markers use task_id as key, NOT platform_id
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_prop1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]

        # Should have pending with key=t_prop1
        pending = [c for c in comment_texts if "[调度器] 待回写 needs_human t_prop1:" in c]
        assert len(pending) == 1, \
            f"Pending marker should use task_id='t_prop1' as key, got: {comment_texts}"

        done = [c for c in comment_texts if "[调度器] 已回写 needs_human t_prop1" in c]
        assert len(done) == 1, \
            f"Done marker should use task_id='t_prop1' as key, got: {comment_texts}"

        # Should NOT have markers with platform_id as key
        bad_pending = [c for c in comment_texts if "[调度器] 待回写 needs_human XN3RJ-PROP:" in c]
        assert len(bad_pending) == 0, \
            f"Should NOT use platform_id as key, got: {comment_texts}"
        bad_done = [c for c in comment_texts if "[调度器] 已回写 needs_human XN3RJ-PROP" in c]
        assert len(bad_done) == 0, \
            f"Should NOT use platform_id as key, got: {comment_texts}"

        conn.close()

    def test_b_default_key_is_platform_id(self, tmp_path, monkeypatch):
        """(b) When key is not passed, defaults to platform_id (backward compat
        for planning needs_human)."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_needs_human

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a #0 placeholder
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_place0', '[需人工] test', '---talos---\nplatform_id: XN3RJ-DEF\n---\n\ntest',
                    'blocked', 'talos-scheduler', 'XN3RJ-DEF#0', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-DEF": "issue_def"}
            _issue_cache = {}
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

        # Call without key — should default to platform_id
        body = "[Talos] 需人工介入：测试"
        result = writeback_needs_human(FakeFlowClient(), "XN3RJ-DEF", "t_place0",
                                        raw_body=body)
        assert result is True

        # Verify markers use platform_id as key (default)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_place0' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        pending = [c for c in comment_texts if "[调度器] 待回写 needs_human XN3RJ-DEF:" in c]
        assert len(pending) == 1, \
            f"Default key should be platform_id, got: {comment_texts}"
        conn.close()
