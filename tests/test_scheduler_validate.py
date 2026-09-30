"""Tests for V1–V10 validation rules (提示词 v1 §4, 设计 §4).

Each rule gets one rejection test. All tests use fake decision dicts
and fake envelopes — no real model calls.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from talos.scheduler.validate import ValidationError, validate


def _base_envelope() -> dict:
    """A valid envelope for testing."""
    return {
        "schema": 1,
        "event": "new_requirement",
        "requirement": {
            "platform_id": "REQ-1234",
            "title": "Test requirement",
            "description": "A test requirement",
            "bindings": {
                "repo": "https://gitlab.example.com/team/project.git",
                "tenant": "XN3RJ",
                "platform_id": "REQ-1234",
                "platform_url": "https://aidp-test.haier.net/issue/REQ-1234",
            },
        },
        "roster": [
            {
                "name": "talos-code-demo",
                "description": "Writes code, pushes to GitLab branch, passes CI",
                "requires": ["repo"],
                "deliverables": ["git_branch"],
                "verification_source": "ci",
                "credentials": ["gitlab"],
            },
            {
                "name": "talos-doc-demo",
                "description": "Writes documentation, uploads as platform attachment",
                "requires": ["platform_id"],
                "deliverables": ["platform_attachment"],
                "verification_source": "none",
                "credentials": ["platform"],
            },
        ],
        "existing_tasks": [],
    }


def _valid_plan_decision() -> dict:
    """A valid plan decision."""
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": "REQ-1234",
        "decision": "plan",
        "reason": "需求需要写代码",
        "tasks": [
            {
                "key": "t1",
                "title": "实现功能",
                "body": "## 目标\n实现功能\n\n## 验收条件\n- 接口返回 200\n\n## 上下文\n无\n\n## 来源\n平台需求 REQ-1234",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://gitlab.example.com/team/project.git"},
                "depends_on": [],
                "priority": None,
                "max_retries": 2,
            }
        ],
        "human_intervention": None,
    }


class TestV1:
    """V1: is valid JSON; schema=1; event/platform_id match input."""

    def test_v1_rejects_wrong_schema(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["schema"] = 2
        with pytest.raises(ValidationError, match="V1"):
            validate(d, env)

    def test_v1_rejects_event_mismatch(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["event"] = "blocked_task"
        with pytest.raises(ValidationError, match="V1"):
            validate(d, env)

    def test_v1_rejects_platform_id_mismatch(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["platform_id"] = "REQ-9999"
        with pytest.raises(ValidationError, match="V1"):
            validate(d, env)


class TestV2:
    """V2: decision ∈ {plan, human, discard}; blocked→human; discard→proposed_subtask."""

    def test_v2_rejects_invalid_decision(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["decision"] = "execute"
        with pytest.raises(ValidationError, match="V2"):
            validate(d, env)

    def test_v2_blocked_must_be_human(self):
        env = _base_envelope()
        env["event"] = "blocked_task"
        env["blocked"] = {"task_id": "t1", "reason_kind": "contract_unmet", "problems": []}
        d = _valid_plan_decision()
        d["event"] = "blocked_task"
        with pytest.raises(ValidationError, match="V2"):
            validate(d, env)

    def test_v2_discard_only_in_proposed_subtask(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["decision"] = "discard"
        d["tasks"] = []
        with pytest.raises(ValidationError, match="V2"):
            validate(d, env)


class TestV3:
    """V3: plan→tasks non-empty; human→tasks empty + hi complete; discard→tasks empty."""

    def test_v3_rejects_plan_with_empty_tasks(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"] = []
        with pytest.raises(ValidationError, match="V3"):
            validate(d, env)

    def test_v3_rejects_human_with_tasks(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["decision"] = "human"
        d["tasks"] = _valid_plan_decision()["tasks"]
        d["human_intervention"] = {"category": "no_component", "summary": "x", "needed_from_human": "y"}
        with pytest.raises(ValidationError, match="V3"):
            validate(d, env)

    def test_v3_rejects_human_without_intervention(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["decision"] = "human"
        d["tasks"] = []
        d["human_intervention"] = None
        with pytest.raises(ValidationError, match="V3"):
            validate(d, env)


class TestV4:
    """V4: each task has exactly one skill ∈ roster."""

    def test_v4_rejects_skill_not_in_roster(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["skill"] = "nonexistent-skill"
        with pytest.raises(ValidationError, match="V4"):
            validate(d, env)


class TestV5:
    """V5: requires − {branch,workdir,upstream,platform_id,platform_url,tenant} ⊆ bindings."""

    def test_v5_rejects_missing_binding(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        # talos-code-demo requires repo, but we don't provide it
        d["tasks"][0]["bindings"] = {}
        with pytest.raises(ValidationError, match="V5"):
            validate(d, env)


class TestV6:
    """V6: bindings values match requirement.bindings values."""

    def test_v6_rejects_binding_value_not_in_requirement(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["bindings"] = {"repo": "https://evil.com/repo.git"}
        with pytest.raises(ValidationError, match="V6"):
            validate(d, env)


class TestV7:
    """V7: key unique; depends_on exists; no cycles."""

    def test_v7_rejects_duplicate_keys(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"].append(dict(d["tasks"][0]))
        with pytest.raises(ValidationError, match="V7"):
            validate(d, env)

    def test_v7_rejects_nonexistent_dependency(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["depends_on"] = ["t99"]
        with pytest.raises(ValidationError, match="V7"):
            validate(d, env)

    def test_v7_rejects_cycle(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"].append({
            "key": "t2",
            "title": "第二个任务",
            "body": "## 目标\nx\n\n## 验收条件\n- y\n",
            "skill": "talos-code-demo",
            "bindings": {"repo": "https://gitlab.example.com/team/project.git"},
            "depends_on": ["t1"],
            "priority": None,
            "max_retries": 2,
        })
        d["tasks"][0]["depends_on"] = ["t2"]  # cycle: t1→t2→t1
        with pytest.raises(ValidationError, match="V7"):
            validate(d, env)


class TestV8:
    """V8: body has「## 验收条件」with at least one「- 」line; title ≤ 60 chars."""

    def test_v8_rejects_missing_acceptance_section(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["body"] = "## 目标\n做点什么"
        with pytest.raises(ValidationError, match="V8"):
            validate(d, env)

    def test_v8_rejects_acceptance_without_items(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["body"] = "## 目标\n做点什么\n\n## 验收条件\n\n## 上下文\n无"
        with pytest.raises(ValidationError, match="V8"):
            validate(d, env)

    def test_v8_rejects_title_too_long(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["title"] = "x" * 61
        with pytest.raises(ValidationError, match="V8"):
            validate(d, env)


class TestV9:
    """V9: no credential patterns."""

    def test_v9_rejects_glpat_token(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["body"] = "## 目标\n使用 token glpat-xxxxxxxxxxxx\n\n## 验收条件\n- x\n"
        with pytest.raises(ValidationError, match="V9"):
            validate(d, env)

    def test_v9_rejects_oauth2_in_url(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["tasks"][0]["body"] = "## 目标\nhttps://oauth2:secret@gitlab.com\n\n## 验收条件\n- x\n"
        with pytest.raises(ValidationError, match="V9"):
            validate(d, env)

    def test_v9_rejects_bearer_token(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        d["reason"] = "Bearer abc123"
        with pytest.raises(ValidationError, match="V9"):
            validate(d, env)


class TestV10:
    """V10: task count ≤ limit."""

    def test_v10_rejects_too_many_tasks(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        # Add many tasks
        for i in range(2, 12):  # total 11 (limit default 8)
            d["tasks"].append({
                "key": f"t{i}",
                "title": f"任务 {i}",
                "body": f"## 目标\nx{i}\n\n## 验收条件\n- y{i}\n",
                "skill": "talos-code-demo",
                "bindings": {"repo": "https://gitlab.example.com/team/project.git"},
                "depends_on": [],
                "priority": None,
                "max_retries": 2,
            })
        with pytest.raises(ValidationError, match="V10"):
            validate(d, env)


class TestValidDecisionPasses:
    """A fully valid decision should pass all checks."""

    def test_valid_plan_passes(self):
        env = _base_envelope()
        d = _valid_plan_decision()
        validate(d, env)  # should not raise

    def test_valid_human_passes(self):
        env = _base_envelope()
        d = {
            "schema": 1,
            "event": "new_requirement",
            "platform_id": "REQ-1234",
            "decision": "human",
            "reason": "无法确定验收条件",
            "tasks": [],
            "human_intervention": {
                "category": "no_definition_of_done",
                "summary": "需求描述太模糊",
                "needed_from_human": "补充验收条件",
            },
        }
        validate(d, env)

    def test_valid_discard_passes(self):
        env = _base_envelope()
        env["event"] = "proposed_subtask"
        env["proposal"] = {"from_task_id": "t1", "title": "x", "body": "y", "suggested_skills": []}
        d = {
            "schema": 1,
            "event": "proposed_subtask",
            "platform_id": "REQ-1234",
            "decision": "discard",
            "reason": "提案已被现有任务覆盖",
            "tasks": [],
            "human_intervention": None,
        }
        validate(d, env)
