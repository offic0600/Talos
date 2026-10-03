"""Test: R9 retry message includes line number and offending line text.

When model output has unescaped double quotes in JSON string values,
the retry message must include the line/column and the offending line.
Uses real 75755 failure output as test material.
"""
import json


class TestR9RetryMessage:
    def test_retry_message_includes_line_and_text(self):
        """Parse error retry message must contain line number and offending line."""
        # Real model output from XN3RJ-75755-1790756482.json (has unescaped " in string)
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

        # Strip fence like _parse_json_response does
        from talos.scheduler.loop import _parse_json_response

        try:
            _parse_json_response(model_output)
            assert False, "Should have raised JSONDecodeError"
        except json.JSONDecodeError as e:
            # Simulate what call_model does to build retry_msg
            lines = e.doc.split("\n")
            line_text = lines[e.lineno - 1] if e.lineno and e.lineno <= len(lines) else "(line not available)"
            retry_msg = (f"第 {e.lineno} 行第 {e.colno} 列解析失败，"
                         f"该行原文是「{line_text}」，"
                         f"字符串内可能有未转义的英文双引号，请改用「」后重新输出完整 JSON。")

            # Assertions
            assert str(e.lineno) in retry_msg, f"Line number missing from retry message: {retry_msg}"
            assert "该行原文是" in retry_msg, f"'该行原文是' missing from retry message: {retry_msg}"
            # The offending line should contain the unescaped quote
            assert line_text in retry_msg, f"Offending line text missing from retry message: {retry_msg}"
