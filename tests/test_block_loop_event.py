"""Test: block_loop_detected event as key for blocked writeback (v1.3 §3.6).

When a task is blocked twice for the same reason, the kernel moves it to
triage and records a 'block_loop_detected' event (not 'blocked').

get_latest_block_event_id must find both 'blocked' and 'block_loop_detected'
events, so the writeback key is the block_loop_detected event's id.
"""
import sqlite3
import time


class TestBlockLoopEventId:
    """Block loop: key = block_loop_detected event id."""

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

    def test_a_block_loop_detected_found_by_get_latest_block_event_id(self, tmp_path, monkeypatch):
        """(a) get_latest_block_event_id finds block_loop_detected events,
        not just 'blocked' events."""
        from talos.scheduler import constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        conn = sqlite3.connect(db_path)
        # First block event (kind='blocked')
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES ('t_blk1', 1, 'blocked', '{}', ?)""", (time.time(),))
        # Second block: block_loop_detected (kind='block_loop_detected')
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES ('t_blk1', 2, 'block_loop_detected', '{}', ?)""", (time.time(),))
        conn.commit()
        conn.close()

        # Should find the latest event, which is block_loop_detected
        event_id = board.get_latest_block_event_id("t_blk1")
        assert event_id is not None, "Should find block_loop_detected event"

        # Verify it's the second event (block_loop_detected), not the first (blocked)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT kind FROM task_events WHERE id = ?", (event_id,)
        ).fetchone()
        assert row["kind"] == "block_loop_detected", \
            f"Should find block_loop_detected event, got kind={row['kind']}"
        conn.close()

    def test_b_first_block_found_when_no_loop(self, tmp_path, monkeypatch):
        """(b) When only a 'blocked' event exists (first block, no loop),
        get_latest_block_event_id finds it."""
        from talos.scheduler import constants, board

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES ('t_blk1', 1, 'blocked', '{}', ?)""", (time.time(),))
        conn.commit()
        conn.close()

        event_id = board.get_latest_block_event_id("t_blk1")
        assert event_id is not None, "Should find 'blocked' event"

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT kind FROM task_events WHERE id = ?", (event_id,)
        ).fetchone()
        assert row["kind"] == "blocked", \
            f"Should find 'blocked' event, got kind={row['kind']}"
        conn.close()

    def test_c_block_loop_writeback_uses_loop_event_id(self, tmp_path, monkeypatch):
        """(c) Full flow: first block → writeback → unblock → same reason
        re-block → triage (block_loop_detected) → second writeback.
        Flow should have 2 comments total."""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.writeback import writeback_blocked

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        # Insert a blocked task
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES ('t_blk1', 'test', '---talos---\nplatform_id: XN3RJ-BL\n---\n\ntest',
                    'blocked', 'default', 'XN3RJ-BL#1', 'talos-scheduler', '[]',
                    1790756000, 'scratch', 0, 0)""")
        # First block event
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES ('t_blk1', 1, 'blocked', '{}', ?)""", (time.time(),))
        conn.commit()
        conn.close()

        flow_comments = []

        class FakeFlowClient:
            _id_cache = {"XN3RJ-BL": "issue_bl"}
            _issue_cache = {}
            def save_comment_sync(self, identifier, body):
                flow_comments.append((identifier, body))
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)
        monkeypatch.setattr(constants, "log_event", lambda kind, **kw: None)

        body = "[Talos] 需人工介入：测试"

        # First block → writeback
        event1 = board.get_latest_block_event_id("t_blk1")
        writeback_blocked(FakeFlowClient(), "XN3RJ-BL", "t_blk1",
                          event_id=str(event1), raw_body=body)
        assert len(flow_comments) == 1, f"First writeback failed: {flow_comments}"

        # Unblock → re-block → triage (block_loop_detected)
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO task_events (task_id, run_id, kind, payload, created_at)
            VALUES ('t_blk1', 2, 'block_loop_detected', '{}', ?)""", (time.time(),))
        # Update task status to triage
        conn.execute("UPDATE tasks SET status = 'triage' WHERE id = 't_blk1'")
        conn.commit()
        conn.close()

        # Second block → writeback (new event_id from block_loop_detected)
        event2 = board.get_latest_block_event_id("t_blk1")
        assert event2 != event1, \
            f"block_loop_detected should have different id: event1={event1}, event2={event2}"
        writeback_blocked(FakeFlowClient(), "XN3RJ-BL", "t_blk1",
                          event_id=str(event2), raw_body=body)
        assert len(flow_comments) == 2, \
            f"Second writeback should produce 2nd Flow comment: {flow_comments}"
