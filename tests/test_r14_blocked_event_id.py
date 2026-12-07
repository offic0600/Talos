"""Test: R14 blocked writeback uses event_id as key (v1.3 §3.6, §5).

Rules:
- kind=blocked, key=阻塞事件的 event_id (not platform_id)
- 回写记录写在被阻塞的任务上
- 同一个阻塞事件跑两轮 tick，只回写 1 次
- unblock → 再次阻塞 → 新事件 → 第二次回写（共 2 条 Flow 评论）
- 不得并入 needs_human
"""
import sqlite3
import time


class TestR14BlockedEventId:
    """R14: blocked writeback keyed by event_id."""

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

    def _insert_blocked_task(self, db_path, task_id="t_blk1", platform_id="XN3RJ-BLK"):
        """Insert a blocked task with a 'blocked' event in task_events."""
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES (?, 'test blocked', ?, 'blocked', 'default', ?, 'talos-scheduler', '[]',
                    ?, 'scratch', 0, 0)""",
            (task_id, f"---talos---\nplatform_id: {platform_id}\n---\n\ntest",
             f"{platform_id}#1", time.time()))
        # Insert a 'blocked' event
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES (?, NULL, 'blocked', '{}', ?)""",
            (task_id, time.time()))
        conn.commit()
        conn.close()

    def _get_latest_block_event_id(self, db_path, task_id):
        """Get the latest blocked event id from task_events."""
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id FROM task_events WHERE task_id = ? AND kind = 'blocked' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,)
        ).fetchone()
        conn.close()
        return row["id"] if row else None

    def _add_block_event(self, db_path, task_id):
        """Add a new 'blocked' event and return its id."""
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES (?, NULL, 'blocked', '{}', ?)""",
            (task_id, time.time()))
        conn.commit()
        conn.close()
        return self._get_latest_block_event_id(db_path, task_id)

    def test_a_blocked_writeback_uses_event_id_as_key(self, tmp_path, monkeypatch):
        """(a) blocked writeback marker uses event_id, not platform_id."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        self._insert_blocked_task(db_path)
        event_id = self._get_latest_block_event_id(db_path, "t_blk1")
        assert event_id is not None, "Should have a blocked event"

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-BLK": "issue_blk"}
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

        # Call writeback_blocked with event_id as key
        body = "[Talos] 需人工介入：测试阻塞原因"
        result = writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                                    event_id=str(event_id), raw_body=body)
        assert result is True, "writeback_blocked should succeed"

        # Verify marker uses event_id, NOT platform_id
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_blk1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]

        # Should have: 待回写 blocked <event_id> and 已回写 blocked <event_id>
        pending = [c for c in comment_texts if f"[调度器] 待回写 blocked {event_id}:" in c]
        assert len(pending) == 1, \
            f"Pending marker should use event_id={event_id}, got: {comment_texts}"

        done = [c for c in comment_texts if f"[调度器] 已回写 blocked {event_id}" in c]
        assert len(done) == 1, \
            f"Done marker should use event_id={event_id}, got: {comment_texts}"

        # Should NOT have markers with platform_id as key
        bad_pending = [c for c in comment_texts if "[调度器] 待回写 blocked XN3RJ-BLK:" in c]
        assert len(bad_pending) == 0, \
            f"Should NOT use platform_id as key, got: {comment_texts}"
        bad_done = [c for c in comment_texts if "[调度器] 已回写 blocked XN3RJ-BLK" in c]
        assert len(bad_done) == 0, \
            f"Should NOT use platform_id as key, got: {comment_texts}"

        conn.close()

    def test_b_same_event_two_ticks_only_one_writeback(self, tmp_path, monkeypatch):
        """(b) Same blocked event, two ticks → only 1 Flow comment."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        self._insert_blocked_task(db_path)
        event_id = self._get_latest_block_event_id(db_path, "t_blk1")

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-BLK": "issue_blk"}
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

        body = "[Talos] 需人工介入：测试阻塞原因"

        # First tick: writeback
        writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                          event_id=str(event_id), raw_body=body)
        assert len(flow_comments) == 1

        # Second tick: should skip (marker exists)
        writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                          event_id=str(event_id), raw_body=body)
        assert len(flow_comments) == 1, \
            f"Same event_id should not writeback twice. flow_comments={flow_comments}"

    def test_c_unblock_reblock_new_event_writes_again(self, tmp_path, monkeypatch):
        """(c) Task blocked → writeback → unblock → re-block → new event →
        second writeback (2 Flow comments total)."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        self._insert_blocked_task(db_path)
        event1 = self._get_latest_block_event_id(db_path, "t_blk1")

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-BLK": "issue_blk"}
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

        body = "[Talos] 需人工介入：测试阻塞原因"

        # First block event → writeback
        writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                          event_id=str(event1), raw_body=body)
        assert len(flow_comments) == 1

        # Unblock (no new event), then re-block → new event
        event2 = self._add_block_event(db_path, "t_blk1")
        assert event2 != event1, "New block event should have different id"

        # Second block event → writeback again
        writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                          event_id=str(event2), raw_body=body)
        assert len(flow_comments) == 2, \
            f"New event_id should writeback again. flow_comments={flow_comments}"

    def test_d_replay_blocked_uses_event_id(self, tmp_path, monkeypatch):
        """(d) _replay_writebacks for blocked kind uses event_id as key,
        not platform_id. Pending comment with event_id key is replayed."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        self._insert_blocked_task(db_path)
        event_id = self._get_latest_block_event_id(db_path, "t_blk1")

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

        body = "[Talos] 需人工介入：测试阻塞原因"

        # First attempt: fails
        result = writeback_blocked(FakeFlowClient(), "XN3RJ-BLK", "t_blk1",
                                    event_id=str(event_id), raw_body=body)
        assert result is False

        # Verify pending marker uses event_id
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_blk1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        pending = [c for c in comment_texts if f"[调度器] 待回写 blocked {event_id}:" in c]
        assert len(pending) == 1, \
            f"Pending should use event_id={event_id}, got: {comment_texts}"
        expected_text = pending[0][len(f"[调度器] 待回写 blocked {event_id}: "):]
        conn.close()

        # Replay via _replay_writebacks
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-BLK")

        assert len(flow_comments) == 1, \
            f"Should have 1 Flow comment after replay, got: {flow_comments}"
        identifier, written_body = flow_comments[0]
        assert identifier == "XN3RJ-BLK"
        assert written_body == expected_text, \
            f"Replay text mismatch:\n  expected: {expected_text}\n  got: {written_body}"

        # Verify '已回写' marker uses event_id
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = 't_blk1' ORDER BY created_at"
        ).fetchall()
        comment_texts = [c["body"] for c in comments]
        done = [c for c in comment_texts if f"[调度器] 已回写 blocked {event_id}" in c]
        assert len(done) == 1, \
            f"Done marker should use event_id={event_id}, got: {comment_texts}"
        conn.close()

        # Third tick: no replay
        loop._replay_writebacks(FakeFlowClient(), "XN3RJ-BLK")
        assert len(flow_comments) == 1, \
            f"Should not replay again. flow_comments={flow_comments}"
