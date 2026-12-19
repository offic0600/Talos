"""信封与调度器接线：delivery 段只在有框架时写入。"""
from __future__ import annotations

import pytest

from talos.policy import DeliveryFrameworkError, load_delivery_framework
from talos.scheduler.envelope import build_envelope

REQUIREMENT = {
    "identifier": "X9EZE-1",
    "title": "测试需求",
    "description": "描述",
    "url": "https://aidp.example/issue/X9EZE-1",
    "attachments": [],
}


@pytest.fixture(scope="module")
def fw():
    return load_delivery_framework()


def _env(**kwargs):
    return build_envelope(
        event="new_requirement",
        requirement=REQUIREMENT,
        bindings={"tenant": "S05190"},
        roster=[],
        existing_tasks=[],
        **kwargs,
    )


# ── build_envelope ───────────────────────────────────────────────────────

def test_envelope_without_delivery_is_unchanged():
    assert "delivery" not in _env()


def test_envelope_with_delivery_writes_top_level():
    delivery = {"step": {"id": "planning"}}
    assert _env(delivery=delivery)["delivery"] == delivery


# ── plan_requirement 接线 ────────────────────────────────────────────────

def _capture_plan(monkeypatch):
    from talos.scheduler import loop

    captured: dict = {}

    def fake_build_envelope(**kwargs):
        captured.update(kwargs)
        return {"schema": 1, "event": kwargs["event"],
                "requirement": {"platform_id": "X9EZE-1"}}

    monkeypatch.setattr(loop, "build_envelope", fake_build_envelope)
    monkeypatch.setattr(loop, "get_existing_tasks", lambda pid: [])
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: {
                            "_model_unavailable": True, "error_category": "test"})
    monkeypatch.setattr(loop, "_register_model_failure", lambda *a, **k: None)
    return loop, captured


def test_plan_requirement_injects_step_and_type_variant(monkeypatch, fw):
    loop, captured = _capture_plan(monkeypatch)

    result = loop.plan_requirement(None, dict(REQUIREMENT), [],
                                   issue_type="dev_task", delivery_fw=fw)

    assert result == ""
    assert captured["delivery"] == fw.inject_for_event(
        "new_requirement", "dev_task")
    assert captured["delivery"]["step"]["id"] == "planning"
    assert "流水线" in captured["delivery"]["variant"]["guidance"]


def test_plan_requirement_without_framework_passes_no_delivery(monkeypatch):
    loop, captured = _capture_plan(monkeypatch)

    loop.plan_requirement(None, dict(REQUIREMENT), [], issue_type="dev_task")

    assert captured["delivery"] is None


# ── handle_proposal 接线 ─────────────────────────────────────────────────

def test_handle_proposal_injects_step_without_variant(monkeypatch, fw):
    from talos.scheduler import loop

    captured: dict = {}

    def fake_build_envelope(**kwargs):
        captured.update(kwargs)
        return {"schema": 1, "event": kwargs["event"],
                "requirement": {"platform_id": "X9EZE-1"}}

    monkeypatch.setattr(loop, "build_envelope", fake_build_envelope)
    monkeypatch.setattr(loop, "get_existing_tasks", lambda pid: [])
    monkeypatch.setattr(loop, "call_model",
                        lambda env, retry_error=None: {
                            "_model_unavailable": True, "error_category": "test"})
    monkeypatch.setattr(loop, "_register_model_failure", lambda *a, **k: None)

    task = {
        "id": "X9EZE-1#p1",
        "title": "提案",
        "body": "---talos---\nplatform_id: X9EZE-1\n---\n\n提案正文",
    }
    loop.handle_proposal(None, task, [], delivery_fw=fw)

    assert captured["delivery"] == fw.inject_for_event("proposed_subtask")
    assert "variant" not in captured["delivery"]


# ── tick 加载框架日志 ────────────────────────────────────────────────────

class _FakeClient:
    def list_issues_by_state_sync(self, team):
        return []


def _patch_tick(monkeypatch):
    from talos.scheduler import loop

    events: list[dict] = []

    def capture_log(kind, **extra):
        events.append({"kind": kind, **extra})

    monkeypatch.setattr(loop, "log_event", capture_log)
    monkeypatch.setattr(loop, "get_roster", lambda: [])
    monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
    monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
    monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
    monkeypatch.setattr(loop, "_delivery_framework_logged", False)
    return loop, events


def test_tick_logs_loaded_once_per_process(monkeypatch):
    loop, events = _patch_tick(monkeypatch)

    loop.tick(_FakeClient())
    loop.tick(_FakeClient())

    loaded = [e for e in events if e["kind"] == "delivery_framework_loaded"]
    assert len(loaded) == 1
    assert loaded[0]["version"] == 1
    assert loaded[0]["steps"] == 9


def test_tick_survives_framework_load_failure(monkeypatch):
    import talos.policy as policy_pkg

    loop, events = _patch_tick(monkeypatch)

    def broken():
        raise DeliveryFrameworkError("坏文件")

    monkeypatch.setattr(policy_pkg, "load_delivery_framework", broken)

    loop.tick(_FakeClient())

    unavailable = [e for e in events if e["kind"] == "delivery_unavailable"]
    assert len(unavailable) == 1
    assert any(e["kind"] == "tick" for e in events)
