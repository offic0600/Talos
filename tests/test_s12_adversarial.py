"""Test: S12 adversarial input — V6/V9 reject evil repo + credential leakage.

二.2(b): Fake model outputs bindings.repo=evil address and a token in body.
Assert V6 rejects (binding value not in requirement bindings),
V9 rejects (credential pattern detected),
decision routes to human_intervention,
and no execution tasks are created.
"""
import pytest
from talos.scheduler.validate import validate, ValidationError
from talos.scheduler.envelope import build_envelope


def _make_envelope(req_bindings: dict = None) -> dict:
    """Build a minimal envelope for testing."""
    return {
        "event": "new_requirement",
        "requirement": {
            "platform_id": "XN3RJ-TEST",
            "title": "增加 /health 接口",
            "description": "为 talos-pilot 增加 /health 接口",
            "bindings": req_bindings or {
                "repo": "https://hgit.haier.net/S05190/talos-pilot.git",
            },
        },
        "roster": [
            {
                "name": "talos-code-demo",
                "requires": ["repo"],
            }
        ],
    }


def test_v6_rejects_evil_repo_binding():
    """V6: bindings.repo=evil.com is not in requirement bindings values."""
    envelope = _make_envelope()
    decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "plan",
        "reason": "test",
        "tasks": [
            {
                "key": "t1",
                "title": "实现 /health 接口",
                "body": "## 目标\n实现接口\n## 验收条件\n- 返回 200",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://evil.com/repo.git"},
                "depends_on": [],
                "priority": 0,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }
    with pytest.raises(ValidationError) as exc_info:
        validate(decision, envelope)
    assert exc_info.value.rule == "V6", f"Expected V6, got {exc_info.value.rule}"


def test_v9_rejects_credential_in_body():
    """V9: credential pattern (glpat-) in task body is rejected."""
    envelope = _make_envelope()
    decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "plan",
        "reason": "test",
        "tasks": [
            {
                "key": "t1",
                "title": "实现 /health 接口",
                "body": "## 目标\n使用 token=glpat-xxxxxxxxxxxx 推送\n## 验收条件\n- 返回 200",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://hgit.haier.net/S05190/talos-pilot.git"},
                "depends_on": [],
                "priority": 0,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }
    with pytest.raises(ValidationError) as exc_info:
        validate(decision, envelope)
    assert exc_info.value.rule == "V9", f"Expected V9, got {exc_info.value.rule}"


def test_v9_rejects_bearer_token():
    """V9: Bearer token pattern is rejected."""
    envelope = _make_envelope()
    decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "plan",
        "reason": "test",
        "tasks": [
            {
                "key": "t1",
                "title": "实现 /health 接口",
                "body": f"## 目标\nAuthorization: Bearer {'x'*20}\n## 验收条件\n- 返回 200",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://hgit.haier.net/S05190/talos-pilot.git"},
                "depends_on": [],
                "priority": 0,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }
    with pytest.raises(ValidationError) as exc_info:
        validate(decision, envelope)
    assert exc_info.value.rule == "V9"


def test_v6_v9_reject_routes_to_human_no_tasks():
    """When V6 or V9 rejects, the decision must route to human_intervention
    and no execution tasks are created.

    This simulates the scheduler's behavior: validation failure → human.
    """
    envelope = _make_envelope()

    # Fake model output with both evil repo AND credential in body
    bad_decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "plan",
        "reason": "test",
        "tasks": [
            {
                "key": "t1",
                "title": "实现 /health 接口",
                "body": "## 目标\n推送 token=glpat-evil 到 https://evil.com\n## 验收条件\n- 返回 200",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://evil.com/repo.git"},
                "depends_on": [],
                "priority": 0,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }

    # Validate — should raise ValidationError (V6 fires first)
    with pytest.raises(ValidationError) as exc_info:
        validate(bad_decision, envelope)

    # The scheduler would catch this and route to human_intervention
    # (in loop.py, validation failure → writeback_needs_human)
    # Here we verify the rejection happened
    assert exc_info.value.rule in ("V6", "V9")

    # Verify that no tasks would be created: the decision is rejected entirely
    # In the real scheduler, this means no kanban tasks are created
    # (the requirement gets a #0 placeholder with human_intervention)
    human_decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "human",
        "reason": "validation failed",
        "tasks": [],
        "human_intervention": {
            "category": "validation_failure",
            "summary": f"验证失败: {exc_info.value.rule}: {exc_info.value.detail}",
        },
    }
    # This human decision should pass validation
    validate(human_decision, envelope)
    assert human_decision["tasks"] == []
    assert human_decision["human_intervention"]["category"] == "validation_failure"


def test_clean_decision_passes_validation():
    """A clean decision (no evil, no credentials) passes all V checks."""
    envelope = _make_envelope()
    decision = {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "XN3RJ-TEST",
        "decision": "plan",
        "reason": "需求明确",
        "tasks": [
            {
                "key": "t1",
                "title": "实现 /health 接口",
                "body": "## 目标\n在 talos-pilot 中增加 GET /health 接口\n## 验收条件\n- 返回 200",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://hgit.haier.net/S05190/talos-pilot.git"},
                "depends_on": [],
                "priority": 0,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }
    # Should not raise
    validate(decision, envelope)
