"""Tests for I17 idempotency (设计 §1 I17, 替代 V11).

I17: 一个需求的任务唯一。建任务一律带 idempotency_key = <需求号>#<序号>；
某需求在看板上已有任务（或"需人工"占位 #0）时，不再对它调模型。

The idempotency check is in board.board_has_tasks(prefix).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from talos.scheduler.board import board_has_tasks


class TestI17Idempotency:
    """I17: same requirement doesn't trigger model call twice."""

    def test_board_has_tasks_returns_true_when_tasks_exist(self, tmp_path):
        """When tasks exist for a requirement prefix, board_has_tasks returns True."""
        db = tmp_path / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT,
                body TEXT,
                status TEXT,
                idempotency_key TEXT,
                created_by TEXT,
                assignee TEXT,
                skills TEXT,
                parents TEXT,
                priority TEXT,
                tenant TEXT
            )
        """)
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, idempotency_key, created_by, assignee, skills, parents, priority, tenant) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t1", "Task 1", "body", "ready", "XN3RJ-75756#1", "talos-scheduler", "default", "talos-code-demo", "", "", "XN3RJ")
        )
        conn.commit()
        conn.close()

        with patch("talos.scheduler.board.KANBAN_DB", db):
            assert board_has_tasks("XN3RJ-75756#") is True

    def test_board_has_tasks_returns_false_when_no_tasks(self, tmp_path):
        """When no tasks exist for a requirement, board_has_tasks returns False."""
        db = tmp_path / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT,
                body TEXT,
                status TEXT,
                idempotency_key TEXT,
                created_by TEXT,
                assignee TEXT,
                skills TEXT,
                parents TEXT,
                priority TEXT,
                tenant TEXT
            )
        """)
        conn.commit()
        conn.close()

        with patch("talos.scheduler.board.KANBAN_DB", db):
            assert board_has_tasks("XN3RJ-99999#") is False

    def test_board_has_tasks_detects_placeholder(self, tmp_path):
        """I17: placeholder task (#0) also counts as 'already processed'."""
        db = tmp_path / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT,
                body TEXT,
                status TEXT,
                idempotency_key TEXT,
                created_by TEXT,
                assignee TEXT,
                skills TEXT,
                parents TEXT,
                priority TEXT,
                tenant TEXT
            )
        """)
        conn.execute(
            "INSERT INTO tasks (id, title, body, status, idempotency_key, created_by, assignee, skills, parents, priority, tenant) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t0", "[需人工] x", "body", "blocked", "XN3RJ-75756#0", "talos-scheduler", "", "", "", "", "XN3RJ")
        )
        conn.commit()
        conn.close()

        with patch("talos.scheduler.board.KANBAN_DB", db):
            assert board_has_tasks("XN3RJ-75756#") is True

    def test_idempotency_key_format(self, tmp_path):
        """I17: idempotency_key follows <platform_id>#<sequence> format."""
        from talos.scheduler.loop import _create_tasks
        # Mock create_task to capture the idempotency_key
        captured_keys = []

        def mock_create_task(conn, **kwargs):
            captured_keys.append(kwargs.get("idempotency_key", ""))
            return f"task-{len(captured_keys)}"

        # Create a temporary DB for _get_conn
        db = tmp_path / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.close()

        with patch("hermes_cli.kanban_db.create_task", side_effect=mock_create_task), \
             patch("talos.scheduler.constants.KANBAN_DB", db):
            decision = {
                "tasks": [
                    {"key": "t1", "title": "T1", "body": "## 目标\nx\n\n## 验收条件\n- y\n",
                     "skill": "talos-code-demo",
                     "bindings": {"repo": "https://x.git"},
                     "depends_on": [], "priority": None, "max_retries": 2},
                    {"key": "t2", "title": "T2", "body": "## 目标\nx\n\n## 验收条件\n- y\n",
                     "skill": "talos-code-demo",
                     "bindings": {"repo": "https://x.git"},
                     "depends_on": ["t1"], "priority": None, "max_retries": 2},
                ]
            }
            bindings = {"repo": "https://x.git", "tenant": "XN3RJ", "platform_id": "XN3RJ-75756"}
            _create_tasks(MagicMock(), "XN3RJ-75756", {"identifier": "XN3RJ-75756"}, decision, bindings)

        assert captured_keys == ["XN3RJ-75756#1", "XN3RJ-75756#2"]
