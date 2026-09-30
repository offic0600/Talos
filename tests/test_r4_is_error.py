"""R4: MCP is_error=True 应抛出带原文的明确错误，不做 JSON 解析。

设计 v1.1 §5: 平台报错统一处理 — MCP 返回 is_error=True 时，
客户端库抛带原文的明确错误（不做 JSON 解析）。

先红后绿：旧代码对 is_error=True 的返回走 _parse_result，
JSON 解析 "not found" 失败 → 抛 "unparseable"（红）。
新代码应抛含 "not found" 的错误（绿）。
"""
import pytest
from unittest.mock import MagicMock, patch
from talos.flow.client import FlowClient


def _make_error_result(text: str = "not found"):
    """Build a fake MCP CallToolResult with is_error=True."""
    # Use a simple object instead of MagicMock to avoid auto-attribute issues
    class FakeBlock:
        def __init__(self, text):
            self.text = text
            self.type = "text"
            self.annotations = None
            self.meta = None

    class FakeResult:
        def __init__(self, text):
            self.content = [FakeBlock(text)]
            self.is_error = True
            self.structuredContent = None
            self.meta = None
            self.result_type = "complete"

    return FakeResult(text)


class TestR4IsError:
    """R4: is_error=True 时抛带原文的明确错误。"""

    def test_is_error_raises_with_text(self):
        """is_error=True、text='not found' → 错误信息含 'not found'，不含 'unparseable'。"""
        client = FlowClient()
        fake_result = _make_error_result("not found")

        with patch.object(client, "_call_tool", return_value=fake_result):
            # _parse_issues_result is the read path
            with pytest.raises(RuntimeError) as exc_info:
                client._parse_issues_result(fake_result)

            err = str(exc_info.value)
            assert "not found" in err, f"错误信息应含 'not found'，实际: {err}"
            assert "unparseable" not in err.lower(), f"不应报 'unparseable'，实际: {err}"

    def test_is_error_in_scheduler_parse_result(self):
        """调度器 flow.py 的 _parse_result 也应处理 is_error。"""
        from talos.scheduler.flow import SchedulerFlowClient

        fake_result = _make_error_result("label \"需人工介入\" not found")
        with pytest.raises(RuntimeError) as exc_info:
            SchedulerFlowClient._parse_result(fake_result)

        err = str(exc_info.value)
        assert "not found" in err, f"错误信息应含 'not found'，实际: {err}"
        assert "unparseable" not in err.lower(), f"不应报 'unparseable'，实际: {err}"

    def test_normal_result_still_parses(self):
        """正常返回（is_error=False）仍应正常解析。"""
        import json

        class FakeBlock:
            def __init__(self, text):
                self.text = text
                self.type = "text"
                self.annotations = None
                self.meta = None

        class FakeResult:
            def __init__(self, text):
                self.content = [FakeBlock(text)]
                self.is_error = False
                self.structuredContent = None
                self.meta = None

        result = FakeResult(json.dumps({"items": [{"id": "issue_1"}], "nextCursor": ""}))

        client = FlowClient()
        issues = client._parse_issues_result(result)
        assert len(issues) == 1
        assert issues[0]["id"] == "issue_1"
