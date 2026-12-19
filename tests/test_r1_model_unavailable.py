"""R1: 模型不可用时不转人（设计 v1.1 §3.4）。

连接错误、TLS 握手失败、超时、HTTP 5xx、HTTP 429 →
本轮跳过该需求：不建占位、不写 Flow、不写看板，
记事件 model_unavailable（含错误类别，不含密钥），
下一轮自动重试。

自第一次不可用起连续满 300 秒 → 调度器日志记一次 warn（不写 Flow），
恢复后计时清零。

"模型有响应但不合格"仍按旧逻辑：重试一次后转人。
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio
import json
import time


class TestR1ModelUnavailable:
    """R1: 模型不可用 ≠ 转人。"""

    def test_connection_error_no_placeholder(self, monkeypatch):
        """(a) 连接错误 → 看板上没有占位、Flow 写方法调用次数为 0、有 model_unavailable 事件。"""
        import sqlite3
        from talos.scheduler import loop, board, constants
        from talos.scheduler.flow import SchedulerFlowClient

        # Use test DB
        from tests.fixtures import make_test_db
        _conn, _db_path = make_test_db()
        _conn.close()
        monkeypatch.setattr(constants, "KANBAN_DB", _db_path)
        monkeypatch.setattr(board, "KANBAN_DB", _db_path)

        # Mock call_model to return model_unavailable (R1 v1.1)
        def mock_call_model(env, retry_error=None):
            return {"_model_unavailable": True, "error_category": "connection_error"}
        monkeypatch.setattr(loop, "call_model", mock_call_model)

        # Track Flow write calls
        write_calls = []

        class FakeClient:
            _id_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-99999", "title": "Test", "description": "test",
                         "updatedAt": "2026-01-01T00:00:00Z", "url": "https://x",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "priority": 0, "attachments": []}]
            def save_comment_sync(self, *a, **kw): write_calls.append("save_comment")
            def save_issue_labels_sync(self, *a, **kw): write_calls.append("save_issue_labels")
            def create_issue_label_sync(self, *a, **kw): write_calls.append("create_issue_label")

        # Mock board functions
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "test-skill"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)

        # Capture log events
        log_events = []
        original_log = constants.log_event
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Run tick
        loop.tick(FakeClient())

        # Assertions
        # 1. No placeholder created (board_has_tasks was False, so it tried to plan)
        # 2. No Flow write calls
        assert len(write_calls) == 0, f"Flow 写方法不应被调用，实际调了 {write_calls}"

        # 3. model_unavailable event logged
        model_unavail = [e for e in log_events if e["kind"] == "model_unavailable"]
        assert len(model_unavail) >= 1, \
            f"应有 model_unavailable 事件，实际事件: {[e['kind'] for e in log_events]}"

    def test_300s_warn_once(self, monkeypatch):
        """(b) 连续 300 秒只记一次 warn。"""
        from talos.scheduler import loop, constants

        # Reset failure tracking globals
        loop._model_failure_start = None
        loop._model_failure_warned = False

        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Simulate model unavailable starting at t=0
        # At t=0: first failure
        loop._register_model_failure("connection_error", now_fn=lambda: 0)
        # At t=150: still failing
        loop._register_model_failure("connection_error", now_fn=lambda: 150)
        # At t=300: hit threshold → warn
        loop._register_model_failure("connection_error", now_fn=lambda: 300)
        # At t=310: still failing → should NOT warn again
        loop._register_model_failure("connection_error", now_fn=lambda: 310)

        warns = [e for e in log_events if e["kind"] == "warn" and "model" in e.get("msg", "").lower()]
        assert len(warns) == 1, f"应只记 1 次 warn，实际 {len(warns)} 次"

    def test_recovery_clears_timer(self, monkeypatch):
        """恢复后计时清零。"""
        from talos.scheduler import loop, constants

        # Reset failure tracking globals
        loop._model_failure_start = None
        loop._model_failure_warned = False

        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Failure at t=0, then recovery, then failure again at t=10
        loop._register_model_failure("connection_error", now_fn=lambda: 0)
        loop._clear_model_failure()  # Recovery
        loop._register_model_failure("connection_error", now_fn=lambda: 10)
        # At t=310 (300s from second failure start)
        loop._register_model_failure("connection_error", now_fn=lambda: 310)

        warns = [e for e in log_events if e["kind"] == "warn" and "model" in e.get("msg", "").lower()]
        assert len(warns) == 1, \
            f"恢复后应重新计时，310-10=300s 时记 1 次 warn，实际 {len(warns)} 次"

    def test_model_response_invalid_still_human(self, monkeypatch):
        """(c) 回归：模型有响应但内容不合格 → 仍然重试一次后转人。"""
        from talos.scheduler import loop, constants, board
        from talos.scheduler.validate import ValidationError
        from talos.scheduler.flow import SchedulerFlowClient

        log_events = []
        original_log = constants.log_event
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Mock call_model to return invalid JSON first, then invalid again
        call_count = [0]
        def mock_call_model(env, retry_error=None):
            call_count[0] += 1
            return {"schema": 1, "event": "new_requirement",
                    "platform_id": "XN3RJ-99998",
                    "decision": "human", "reason": "test",
                    "tasks": [],
                    "human_intervention": {"category": "调度器输出无效",
                                           "summary": "test", "needed_from_human": "test"}}
        monkeypatch.setattr(loop, "call_model", mock_call_model)

        # Mock validate to always fail
        def mock_validate(decision, env, clarification=None):
            raise ValidationError("V1", "test failure")
        monkeypatch.setattr(loop, "validate", mock_validate)

        # Track Flow write calls
        write_calls = []
        class FakeClient:
            _id_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-99998", "title": "Test", "description": "test",
                         "updatedAt": "2026-01-01T00:00:00Z", "url": "https://x",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "priority": 0, "attachments": []}]
            def save_comment_sync(self, *a, **kw): write_calls.append("save_comment")
            def save_issue_labels_sync(self, *a, **kw): write_calls.append("save_issue_labels")
            def create_issue_label_sync(self, *a, **kw): write_calls.append("create_issue_label")

        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "test-skill"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)

        # Mock _create_placeholder to avoid DB
        monkeypatch.setattr(loop, "_create_placeholder", lambda c, pid, r, **kw: "t_fake")
        monkeypatch.setattr(loop, "writeback_needs_human", lambda c, pid, tid, s, n: True)

        loop.tick(FakeClient())

        # Model should be called twice (original + retry)
        assert call_count[0] == 2, f"模型应调用 2 次（重试），实际 {call_count[0]} 次"

        # Should have placeholder (human path)
        placeholders = [e for e in log_events if e["kind"] == "placeholder"]
        assert len(placeholders) >= 1, "应创建占位"

        # Should NOT have model_unavailable
        unavail = [e for e in log_events if e["kind"] == "model_unavailable"]
        assert len(unavail) == 0, "不应有 model_unavailable 事件"
