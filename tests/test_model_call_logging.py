"""二-1: 每次调模型都记一条 model_call，不管结果如何。

字段加 retry（是否为重试）和 outcome（ok / parse_error / invalid / unavailable）。
测试：一次解析失败加一次重试成功，应记下 2 条 model_call，第 2 条 retry=true（旧代码红）。
"""
import pytest
from unittest.mock import patch, MagicMock
import json
import os


class TestModelCallLogging:
    """每次调模型都记 model_call。"""

    def test_parse_error_then_retry_success(self, monkeypatch):
        """一次解析失败 + 一次重试成功 → 2 条 model_call，第 2 条 retry=true。"""
        from talos.scheduler import loop, constants

        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        # Mock urllib.request.urlopen to return a valid HTTP response
        # First call: returns markdown-fenced JSON (parse error)
        # Second call: returns valid JSON
        call_count = [0]

        class FakeResp:
            def __init__(self, content_text):
                self._content = content_text.encode()
            def read(self):
                return self._content
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        def fake_urlopen(req, timeout=None):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call: markdown-fenced JSON → parse error
                return FakeResp(json.dumps({
                    "choices": [{"message": {"content": "```json\n{\"schema\": 1}\n```"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50}
                }))
            else:
                # Second call: valid JSON
                return FakeResp(json.dumps({
                    "choices": [{"message": {"content": json.dumps({
                        "schema": 1, "event": "new_requirement",
                        "platform_id": "XN3RJ-TEST",
                        "decision": "planned", "reason": "test",
                        "tasks": [{"title": "test", "skill": "talos-code-demo",
                                   "deliverables": ["git_branch"],
                                   "verification_source": "none",
                                   "credentials": []}],
                        "human_intervention": {}
                    })}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 80}
                }))

        import urllib.request
        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        # Set model config env vars (call_model reads these)
        monkeypatch.setattr(loop, "MODEL", "test-model")
        monkeypatch.setattr(loop, "MODEL_BASE_URL", "https://test.example.com")
        monkeypatch.setattr(loop, "MODEL_KEY_ENV", "TEST_KEY")
        monkeypatch.setattr(loop, "MODEL_TIMEOUT", 30)
        os.environ["TEST_KEY"] = "test-key"

        # Mock _save_decision and _parse_json_response
        # First call: _parse_json_response returns a dict but validate fails
        # Second call: _parse_json_response returns valid dict, validate passes
        parse_call_count = [0]
        def fake_parse(content):
            parse_call_count[0] += 1
            if parse_call_count[0] == 1:
                # Simulate parse error
                raise json.JSONDecodeError("Expecting ',' delimiter", "doc", 0)
            return {
                "schema": 1, "event": "new_requirement",
                "platform_id": "XN3RJ-TEST",
                "decision": "planned", "reason": "test",
                "tasks": [{"title": "test", "skill": "talos-code-demo",
                           "deliverables": ["git_branch"],
                           "verification_source": "none",
                           "credentials": []}],
                "human_intervention": {}
            }

        monkeypatch.setattr(loop, "_parse_json_response", fake_parse)
        monkeypatch.setattr(loop, "_save_decision", lambda pid, content: None)

        # Mock validate to fail on first, pass on second
        from talos.scheduler.validate import ValidationError
        validate_count = [0]
        def fake_validate(decision, env, clarification=None):
            validate_count[0] += 1
            if validate_count[0] == 1:
                raise ValidationError("V1", "test failure")
        monkeypatch.setattr(loop, "validate", fake_validate)

        # Mock plan_requirement's caller — we just want to test call_model directly
        # Actually, let's test call_model + the retry logic in plan_requirement

        # Mock environment
        envelope = {
            "event": "new_requirement",
            "requirement": {
                "platform_id": "XN3RJ-TEST",
                "title": "Test",
                "description": "test",
                "updated_at": "2026-01-01T00:00:00Z",
                "url": "https://x",
                "priority": 0,
                "attachments": [],
            },
            "roster": [{"name": "talos-code-demo"}],
        }

        # Call call_model first time (will parse error)
        result1 = loop.call_model(envelope, retry_error=None)
        # Old code: returns human decision, no model_call event
        # New code: should return human decision AND have model_call event with outcome=parse_error

        model_calls = [e for e in log_events if e["kind"] == "model_call"]
        assert len(model_calls) == 1, \
            f"第一次调用应记 1 条 model_call，实际 {len(model_calls)} 条。事件: {[e['kind'] for e in log_events]}"
        assert model_calls[0].get("outcome") == "parse_error", \
            f"outcome 应为 parse_error，实际 {model_calls[0].get('outcome')}"

        # Clear for second call
        log_events.clear()

        # Call with retry_error (simulating retry)
        result2 = loop.call_model(envelope, retry_error="V1: test failure")
        model_calls2 = [e for e in log_events if e["kind"] == "model_call"]
        assert len(model_calls2) == 1, \
            f"第二次调用应记 1 条 model_call，实际 {len(model_calls2)} 条"
        assert model_calls2[0].get("retry") is True, \
            f"retry 应为 True，实际 {model_calls2[0].get('retry')}"
        assert model_calls2[0].get("outcome") == "ok", \
            f"outcome 应为 ok，实际 {model_calls2[0].get('outcome')}"
