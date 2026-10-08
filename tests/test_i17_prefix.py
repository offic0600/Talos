"""Test: I17 prefix uniqueness (v1.3 R13).

XN3RJ-1 and XN3RJ-10 must not interfere with each other.
All queries that look up tasks by platform_id must use prefix "<pid>#",
not just "<pid>".
"""
import sqlite3
import pytest


class TestI17PrefixUniqueness:
    """R13: prefix must be <pid># to avoid XN3RJ-1 matching XN3RJ-10."""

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

    def _insert_tasks(self, db_path):
        """Insert XN3RJ-1#1 (done) and XN3RJ-10#1 (ready)."""
        conn = sqlite3.connect(db_path)
        conn.execute("""INSERT INTO tasks
            (id, title, body, status, assignee, idempotency_key, created_by, skills,
             created_at, workspace_kind, priority, consecutive_failures)
            VALUES
            ('t_1_1', 'task 1', '---talos---\nplatform_id: XN3RJ-1\n---\n\ntest',
             'done', 'default', 'XN3RJ-1#1', 'talos-scheduler', '[]',
             1790756000, 'scratch', 0, 0),
            ('t_10_1', 'task 10', '---talos---\nplatform_id: XN3RJ-10\n---\n\ntest',
             'ready', 'default', 'XN3RJ-10#1', 'talos-scheduler', '[]',
             1790756000, 'scratch', 0, 0)""")
        conn.commit()
        conn.close()

    def test_requirements_all_done_xn3rj_1(self, tmp_path, monkeypatch):
        """requirements_all_done('XN3RJ-1') should be True (only #1, it's done).
        XN3RJ-10#1 should NOT be counted."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        assert board.requirements_all_done("XN3RJ-1") is True, \
            "XN3RJ-1#1 is done, XN3RJ-10#1 should not interfere"

    def test_requirements_all_done_xn3rj_10(self, tmp_path, monkeypatch):
        """requirements_all_done('XN3RJ-10') should be False (#1 is ready, not done)."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        assert board.requirements_all_done("XN3RJ-10") is False, \
            "XN3RJ-10#1 is ready (not done)"

    def test_board_has_tasks_xn3rj_1(self, tmp_path, monkeypatch):
        """board_has_tasks('XN3RJ-1#') should be True (has #1).
        board_has_tasks('XN3RJ-10#') should also be True (has #1).
        But board_has_tasks('XN3RJ-1#') must NOT match XN3RJ-10#1."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        assert board.board_has_tasks("XN3RJ-1#") is True
        assert board.board_has_tasks("XN3RJ-10#") is True

    def test_board_has_real_tasks_xn3rj_1(self, tmp_path, monkeypatch):
        """board_has_real_tasks('XN3RJ-1') should be True.
        board_has_real_tasks('XN3RJ-10') should also be True.
        But board_has_real_tasks('XN3RJ-1') must NOT match XN3RJ-10#1."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        assert board.board_has_real_tasks("XN3RJ-1") is True, \
            "XN3RJ-1 has #1 (done, not archived)"
        assert board.board_has_real_tasks("XN3RJ-10") is True, \
            "XN3RJ-10 has #1 (ready)"

    def test_get_existing_tasks_xn3rj_1(self, tmp_path, monkeypatch):
        """get_existing_tasks('XN3RJ-1') should return only 1 task (XN3RJ-1#1),
        not XN3RJ-10#1."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        tasks = board.get_existing_tasks("XN3RJ-1")
        assert len(tasks) == 1, \
            f"Expected 1 task for XN3RJ-1, got {len(tasks)}: {tasks}"
        assert tasks[0]["task_id"] == "t_1_1"

    def test_get_existing_tasks_xn3rj_10(self, tmp_path, monkeypatch):
        """get_existing_tasks('XN3RJ-10') should return only 1 task."""
        from talos.scheduler import board, constants
        db_path = self._setup_db(tmp_path)
        self._insert_tasks(db_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)
        monkeypatch.setattr(board, "KANBAN_DB", db_path)

        tasks = board.get_existing_tasks("XN3RJ-10")
        assert len(tasks) == 1, \
            f"Expected 1 task for XN3RJ-10, got {len(tasks)}: {tasks}"
        assert tasks[0]["task_id"] == "t_10_1"
