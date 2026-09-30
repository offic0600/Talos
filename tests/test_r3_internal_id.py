"""R3: 编号 → 内部 id 解析（设计 v1.1 §5）。

save_comment(issueId=XN3RJ-75758) 返回 not found，
save_comment(issueId=issue_75758) 成功。
客户端库提供"编号 → 内部 id"解析，进程内缓存。

测试覆盖：命中缓存时不再调 get_issue。
"""
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from talos.scheduler.flow import SchedulerFlowClient


def _make_ok_result(text: str):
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


class TestR3IdentifierToInternalId:
    """R3: 编号 → 内部 id 解析 + 进程内缓存。"""

    def test_save_comment_uses_internal_id(self):
        """save_comment 应把 XN3RJ-75758 转成 issue_75758。"""
        import asyncio, json

        client = SchedulerFlowClient()
        # Cache: XN3RJ-75758 -> issue_75758
        client._id_cache = {"XN3RJ-75758": "issue_75758"}

        # Mock _call_tool to verify it gets issue_75758, not XN3RJ-75758
        mock_call = AsyncMock(return_value=_make_ok_result(
            json.dumps({"id": "comment_1", "body": "test"})
        ))
        client._call_tool = mock_call

        asyncio.run(client.save_comment("XN3RJ-75758", "test comment"))

        # Verify save_comment was called with issueId=issue_75758
        mock_call.assert_called_once()
        call_args = mock_call.call_args
        assert call_args.args[0] == "save_comment"
        assert call_args.args[1]["issueId"] == "issue_75758", \
            f"应传 issue_75758，实际传了 {call_args.args[1]['issueId']}"

    def test_cache_miss_calls_get_issue(self):
        """缓存未命中时调 get_issue 解析。"""
        import asyncio, json

        client = SchedulerFlowClient()
        client._id_cache = {}

        call_log = []

        async def mock_call(tool_name, args):
            call_log.append((tool_name, args))
            if tool_name == "get_issue":
                return _make_ok_result(json.dumps({
                    "id": "issue_75758",
                    "identifier": "XN3RJ-75758",
                }))
            elif tool_name == "save_comment":
                return _make_ok_result(json.dumps({"id": "comment_1"}))
            return _make_ok_result("{}")

        client._call_tool = mock_call

        asyncio.run(client.save_comment("XN3RJ-75758", "test"))

        # Should have called get_issue first, then save_comment
        assert len(call_log) == 2
        assert call_log[0] == ("get_issue", {"id": "XN3RJ-75758"})
        assert call_log[1][0] == "save_comment"
        assert call_log[1][1]["issueId"] == "issue_75758"

        # Cache should now be populated
        assert client._id_cache.get("XN3RJ-75758") == "issue_75758"

    def test_cache_hit_skips_get_issue(self):
        """命中缓存时不再调 get_issue。"""
        import asyncio, json

        client = SchedulerFlowClient()
        client._id_cache = {"XN3RJ-75758": "issue_75758"}

        call_log = []

        async def mock_call(tool_name, args):
            call_log.append((tool_name, args))
            return _make_ok_result(json.dumps({"id": "comment_1"}))

        client._call_tool = mock_call

        asyncio.run(client.save_comment("XN3RJ-75758", "test"))

        # Should only call save_comment, NOT get_issue
        assert len(call_log) == 1
        assert call_log[0][0] == "save_comment"
        assert call_log[0][1]["issueId"] == "issue_75758"

    def test_save_issue_labels_uses_internal_id(self):
        """save_issue_labels 也应用内部 id。"""
        import asyncio, json

        client = SchedulerFlowClient()
        client._id_cache = {"XN3RJ-75758": "issue_75758"}

        mock_call = AsyncMock(return_value=_make_ok_result(
            json.dumps({"id": "issue_75758", "labels": []})
        ))
        client._call_tool = mock_call

        asyncio.run(client.save_issue_labels("XN3RJ-75758", ["需人工介入"]))

        mock_call.assert_called_once()
        call_args = mock_call.call_args
        assert call_args.args[0] == "save_issue"
        assert call_args.args[1]["id"] == "issue_75758"
