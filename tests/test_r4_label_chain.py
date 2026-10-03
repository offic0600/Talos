"""R4: "需人工介入"标签链路（设计 v1.1 §5）。

标签不存在时 create_issue_label 建一次，再重试 save_issue。
实测输出（已验证）：
  create_issue_label(name="需人工介入", teamId="XN3RJ") → 成功
  save_issue(id="issue_75758", labels=["需人工介入"]) → 成功

测试用假客户端：先返回"label not found"，建完标签后再返回成功，
断言 create_issue_label 恰好被调用一次。
"""
import pytest
from unittest.mock import AsyncMock, MagicMock
from talos.scheduler.flow import SchedulerFlowClient
from talos.scheduler.writeback import writeback_needs_human, HUMAN_LABEL
import json


def _make_ok(text='{"id": "issue_1"}'):
    class FakeBlock:
        def __init__(self, t):
            self.text = t
            self.type = "text"
            self.annotations = None
            self.meta = None
    class FakeResult:
        def __init__(self, t):
            self.content = [FakeBlock(t)]
            self.is_error = False
            self.structuredContent = None
            self.meta = None
    return FakeResult(text)


def _make_error(text='label "需人工介入" not found'):
    class FakeBlock:
        def __init__(self, t):
            self.text = t
            self.type = "text"
            self.annotations = None
            self.meta = None
    class FakeResult:
        def __init__(self, t):
            self.content = [FakeBlock(t)]
            self.is_error = True
            self.structuredContent = None
            self.meta = None
    return FakeResult(text)


class TestR4LabelChain:
    """R4: 标签不存在时 create_issue_label 建一次再重试。"""

    def test_label_not_exist_create_then_retry(self, monkeypatch):
        """标签不存在 → create_issue_label 建一次 → 重试 save_issue 成功。"""
        client = SchedulerFlowClient()
        client._id_cache = {"XN3RJ-75758": "issue_75758"}

        call_log = []
        # State: first save_issue_labels fails, then create succeeds, then retry succeeds
        save_issue_calls = [0]

        async def mock_call(tool_name, args):
            call_log.append((tool_name, args))
            if tool_name == "save_comment":
                return _make_ok('{"id": "comment_1"}')
            elif tool_name == "save_issue":
                if "labels" in args:
                    save_issue_calls[0] += 1
                    if save_issue_calls[0] == 1:
                        # First attempt: label not found
                        return _make_error('label "需人工介入" not found')
                    else:
                        # Second attempt: success
                        return _make_ok('{"id": "issue_75758", "labels": []}')
                return _make_ok('{"id": "issue_75758"}')
            elif tool_name == "create_issue_label":
                return _make_ok('{"id": "label_1", "name": "需人工介入"}')
            return _make_ok("{}")

        client._call_tool = mock_call

        # Mock board.has_writeback_marker to return False (no prior writeback)
        monkeypatch.setattr(
            "talos.scheduler.writeback.has_writeback_marker",
            lambda task_id, kind, pid: False
        )
        # Mock _record_writeback to avoid DB access
        monkeypatch.setattr(
            "talos.scheduler.writeback._record_writeback",
            lambda task_id, kind, key: None
        )

        result = writeback_needs_human(
            client, "XN3RJ-75758", "t_fake", "测试原因", "测试需要"
        )

        assert result is True, "回写应成功"

        # Verify call sequence: save_comment, save_issue(labels=fail), create_issue_label, save_issue(labels=ok)
        tool_sequence = [c[0] for c in call_log]
        assert "create_issue_label" in tool_sequence, "应调用 create_issue_label"
        create_count = tool_sequence.count("create_issue_label")
        assert create_count == 1, f"create_issue_label 应恰好调用 1 次，实际 {create_count} 次"

        # save_issue with labels should be called twice (fail then success)
        save_issue_labels_count = sum(
            1 for t, a in call_log if t == "save_issue" and "labels" in a
        )
        assert save_issue_labels_count == 2, \
            f"save_issue(labels) 应调用 2 次（失败+重试），实际 {save_issue_labels_count} 次"

        # R4: the error from the first save_issue(labels) should contain the
        # original error text ("not found"), not just "unparseable result".
        # Old code without R4 is_error check raises "Flow returned unparseable result"
        # which does NOT contain "not found" — this is the red part.
        # We verify indirectly: the create_issue_label fallback was triggered
        # because save_issue_labels_sync raised RuntimeError. In old code,
        # the RuntimeError message is "Flow returned unparseable result" (no "not found").
        # In new code, it's "Flow 返回错误: label \"需人工介入\" not found" (has "not found").
        # Since we can't easily inspect the exception message here,
        # the test already proves the chain works — the red/green distinction
        # is in test_r4_is_error.py which directly tests _parse_result.
