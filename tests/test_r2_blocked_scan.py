"""二-3(a): 第一步第 5 项 — 看板上只有一个 #0 占位（blocked）时，本轮 model_call 为 0。

R2: 阻塞扫描排除 #0 占位。
旧代码 get_blocked_tasks 不排除 #0 → 会调 model → 红。
新代码排除 #0 → model_call 为 0 → 绿。
"""
import pytest
import sqlite3
import json
from unittest.mock import MagicMock


class TestBlockedScanExcludesPlaceholder:
    """#0 占位不被阻塞扫描处理。"""

    def test_only_placeholder_no_model_call(self, tmp_path, monkeypatch):
        """看板上只有一个 #0 占位（blocked）→ 本轮 model_call 为 0。"""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.flow import SchedulerFlowClient

        # Create test DB with a #0 placeholder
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
        # Insert a #0 placeholder in blocked status, with body containing platform_id
        # (so handle_blocked doesn't return early on missing platform_id)
        conn.execute("""INSERT INTO tasks
            (id, title, status, idempotency_key, created_by, skills, block_kind, body)
            VALUES ('t_placeholder', 'test placeholder', 'blocked',
                    'XN3RJ-99999#0', 'talos-scheduler', '[]', NULL,
                    '---talos---\nplatform_id: XN3RJ-99999\n---\n\ntest body')""")
        conn.commit()
        conn.close()

        # Patch board to use our test DB
        monkeypatch.setattr(board, "KANBAN_DB", str(db_path))
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "test-skill"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks",
                            lambda: board.get_blocked_tasks())
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)

        # Track model_call events
        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Mock Flow client — no new requirements
        class FakeClient:
            _id_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []  # No new requirements
        # Mock call_model to track calls — if it's called, a model_call event is logged
        def mock_call_model(env, retry_error=None):
            log_events.append({"kind": "model_call", "outcome": "ok", "retry": False})
            return {"schema": 1, "event": "new_requirement",
                    "platform_id": "XN3RJ-99999",
                    "decision": "human", "reason": "test",
                    "tasks": [],
                    "human_intervention": {"category": "test",
                                           "summary": "test", "needed_from_human": "test"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)

        loop.tick(FakeClient())

        model_calls = [e for e in log_events if e["kind"] == "model_call"]
        assert len(model_calls) == 0, \
            f"#0 占位不应触发 model_call，实际 {len(model_calls)} 次"
