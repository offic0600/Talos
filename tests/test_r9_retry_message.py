"""Test: R9 retry message includes line number and offending line text.

When model output has unescaped double quotes in JSON string values,
call_model's parse error return must include a detailed retry message
with line/column and the offending line.

Uses real 75755 failure output as test material.
"""
import json
import os
from unittest.mock import patch, MagicMock


class TestR9RetryMessage:
    def test_retry_message_includes_line_and_text(self):
        """call_model parse error return must contain line number and offending line
        in the 'reason' field (used as retry_error for the next call)."""
        # Real model output from XN3RJ-75755 (has unescaped " in string value)
        model_output = '''```json
{
  "schema": 1,
  "event": "new_requirement",
  "platform_id": "XN3RJ-75755",
  "decision": "human",
  "reason": "需求已标注作废，描述明确说明不需要处理，无法得出可检查的验收条件。",
  "tasks": [],
  "human_intervention": {
    "category": "no_definition_of_done",
    "summary": "该需求标题为"[作废] 测试3"，描述说明是测试残留、已作废、不需要处理。需求没有验收条件，也没有需要交付的内容。",
    "needed_from_human": "确认该需求是否需要关闭或删除；如确需处理，请补充具体的验收条件。"
  }
}
```'''

        # Build a fake HTTP response that returns the malformed JSON
        fake_response = MagicMock()
        fake_response.status = 200
        fake_response.read.return_value = json.dumps({
            "choices": [{"message": {"content": model_output}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }).encode()
        fake_response.__enter__ = MagicMock(return_value=fake_response)
        fake_response.__exit__ = MagicMock(return_value=False)

        env = {
            "event": "new_requirement",
            "requirement": {"platform_id": "XN3RJ-75755", "identifier": "XN3RJ-75755"},
        }

        # MODEL_KEY_ENV defaults to "API_SERVER_KEY" (constants.py L47).
        # Set a fake key in os.environ so call_model doesn't short-circuit.
        # Also patch SCHEDULER_MODEL and MODEL_BASE_URL to fake values.
        old_key = os.environ.get("API_SERVER_KEY")
        os.environ["API_SERVER_KEY"] = "fake-key-for-testing"
        try:
            with patch("talos.scheduler.loop.SCHEDULER_MODEL", "test-model"), \
                 patch("talos.scheduler.loop.MODEL_BASE_URL", "https://example.com/v1"), \
                 patch("urllib.request.urlopen", return_value=fake_response):
                from talos.scheduler.loop import call_model
                result = call_model(env)
        finally:
            if old_key is None:
                os.environ.pop("API_SERVER_KEY", None)
            else:
                os.environ["API_SERVER_KEY"] = old_key

        # Must be a parse failure
        assert result.get("_parse_failed"), f"Expected _parse_failed, got: {result}"

        # The reason field must contain line number and offending line info
        reason = result.get("reason", "")
        assert "行" in reason, f"Line number missing from reason: {reason}"
        assert "列" in reason, f"Column number missing from reason: {reason}"
        assert "该行原文" in reason or "原文是" in reason, \
            f"Offending line reference missing from reason: {reason}"
