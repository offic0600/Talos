"""二-3(b): 第一步第 7 项 — 两个需求里第一个回写抛错，第二个照样被规划。

R7: 单个需求出错不影响整轮。
旧代码 tick() 不对每个需求单独 try/except → 第一个出错会中断 → 红。
新代码 tick() 包裹 try/except → 第二个仍被处理 → 绿。
"""
import pytest
import json
from unittest.mock import MagicMock


class TestSingleReqErrorIsolation:
    """第一个需求回写抛错，第二个需求照样被规划。"""

    def test_first_writeback_error_second_still_planned(self, monkeypatch):
        from talos.scheduler import loop, constants

        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Two requirements: first one's writeback throws, second one succeeds
        req1 = {"identifier": "XN3RJ-AAA", "title": "Req A", "description": "test",
                "updatedAt": "2026-01-01T00:00:00Z", "url": "https://x",
                "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                "priority": 0, "attachments": []}
        req2 = {"identifier": "XN3RJ-BBB", "title": "Req B", "description": "test",
                "updatedAt": "2026-01-01T00:00:00Z", "url": "https://x",
                "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                "priority": 0, "attachments": []}

        # Track which requirements were planned
        planned_ids = []

        def make_mock_call_model(req_id):
            def mock_call_model(env, retry_error=None):
                return {
                    "schema": 1, "event": "new_requirement",
                    "platform_id": req_id,
                    "decision": "planned", "reason": "test",
                    "tasks": [{"title": f"task for {req_id}",
                               "skill": "talos-code-demo",
                               "deliverables": ["git_branch"],
                               "verification_source": "none",
                               "credentials": []}],
                    "human_intervention": {}
                }
            return mock_call_model

        call_count = [0]
        def mock_call_model(env, retry_error=None):
            req_id = env["requirement"]["platform_id"]
            call_count[0] += 1
            return {
                "schema": 1, "event": "new_requirement",
                "platform_id": req_id,
                "decision": "planned", "reason": "test",
                "tasks": [{"title": f"task for {req_id}",
                           "skill": "talos-code-demo",
                           "deliverables": ["git_branch"],
                           "verification_source": "none",
                           "credentials": []}],
                "human_intervention": {}
            }

        # Don't mock call_model — instead mock plan_requirement to throw for first req
        # This tests that the tick loop catches the exception and continues
        plan_count = [0]
        original_plan = loop.plan_requirement
        def mock_plan_requirement(client, req, roster, **_kwargs):
            plan_count[0] += 1
            identifier = req.get("identifier", "")
            if plan_count[0] == 1:
                raise RuntimeError("writeback crashed for first req")
            # Second call succeeds
            log_events.append({"kind": "model_call", "outcome": "ok", "retry": False})
            return "plan"

        monkeypatch.setattr(loop, "plan_requirement", mock_plan_requirement)

        # Mock board functions
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "board_has_real_tasks", lambda pid: False)
        monkeypatch.setattr(loop, "get_placeholder_task", lambda pid: None)
        monkeypatch.setattr(loop, "_replay_writebacks", lambda c, pid: None)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)

        # Mock Flow client
        class FakeClient:
            _id_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [req1, req2]

        loop.tick(FakeClient())

        # plan_requirement should be called for BOTH requirements
        # (first one throws but tick catches it and continues to second)
        assert plan_count[0] == 2, \
            f"两个需求都应调 plan_requirement，实际 {plan_count[0]} 次"

        # Check that an error event was logged for the first req
        error_events = [e for e in log_events if e["kind"] == "error"]
        assert len(error_events) == 1, \
            f"第一个需求应记 1 条 error，实际 {len(error_events)} 条"
