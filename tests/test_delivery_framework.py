"""交付主框架资产：加载、严格校验与当前步骤注入。"""
from __future__ import annotations

import copy

import pytest
import yaml

from talos.policy import DeliveryFrameworkError, load_delivery_framework
from talos.policy.delivery_loader import DEFAULT_DELIVERY_PATH
from talos.policy.loader import load_policy

STEP_IDS = (
    "intake",
    "admission",
    "clarification",
    "planning",
    "execution",
    "typed_validation",
    "adjudication",
    "delivery_writeback",
    "human_acceptance",
)


@pytest.fixture(scope="module")
def fw():
    return load_delivery_framework()


@pytest.fixture(scope="module")
def raw():
    return yaml.safe_load(DEFAULT_DELIVERY_PATH.read_text(encoding="utf-8"))


def _write(tmp_path, data) -> str:
    path = tmp_path / "delivery.yaml"
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return str(path)


# ── 正常加载 ──────────────────────────────────────────────────────────────

def test_default_asset_loads(fw):
    assert fw.version == 1


def test_nine_steps_in_fixed_order(fw):
    assert tuple(step.id for step in fw.steps) == STEP_IDS


def test_every_step_has_five_elements(fw):
    for step in fw.steps:
        for attr in ("id", "name", "entry", "output", "exit"):
            value = getattr(step, attr)
            assert isinstance(value, str) and value.strip(), f"{step.id}.{attr} 为空"
        assert step.role in {"human", "scheduler", "planner", "worker", "executor"}
        assert step.stagnation.max_seconds > 0
        assert step.stagnation.on_timeout in {
            "remind_human", "alert", "retry_then_human", "fail_validation"}


def test_type_keys_match_routing_whitelist(fw):
    """类型键必须与 routing.yaml 白名单一致，防止两份配置漂移。"""
    assert set(fw.type_variants) == set(load_policy().issue_types)


def test_unknown_step_id_raises(fw):
    with pytest.raises(DeliveryFrameworkError):
        fw.step("nowhere")


def test_unknown_event_returns_none(fw):
    assert fw.inject_for_event("unknown_event") is None


# ── 澄清规则 ──────────────────────────────────────────────────────────────

def test_clarification_defaults(fw):
    rules = fw.clarification
    assert rules.assumption_max == 5
    assert list(rules.actions) == [
        "read", "write_repo", "write_requirement",
        "write_data", "call_external", "out_of_scope",
    ]
    assert rules.action_ids == {
        "read", "write_repo", "write_requirement",
        "write_data", "call_external", "out_of_scope",
    }
    assert rules.actions["read"].label == "只读查看"
    assert rules.actions["read"].verdict == "proceed"
    assert rules.actions["write_data"].verdict == "stop"


def test_clarification_stop_labels_config_order(fw):
    rules = fw.clarification
    assert rules.stop_labels(["read", "out_of_scope", "write_data"]) == [
        "写数据或改系统记录", "影响范围超出声明仓库"]
    assert rules.stop_labels(["read", "write_repo"]) == []


def test_clarification_unknown_actions(fw):
    assert fw.clarification.unknown(["read", "delete_all"]) == ["delete_all"]
    assert fw.clarification.unknown(["read"]) == []


# ── 注入 ──────────────────────────────────────────────────────────────────

def test_inject_returns_exactly_one_step(fw):
    payload = fw.inject("planning")
    assert set(payload) == {"step"}
    assert payload["step"]["id"] == "planning"
    assert set(payload["step"]) == {
        "id", "name", "role", "entry", "output", "exit", "stagnation"}
    assert set(payload["step"]["stagnation"]) == {"max_seconds", "on_timeout"}


def test_dev_task_variant_mentions_pipeline(fw):
    payload = fw.inject("planning", "dev_task")
    assert payload["step"]["id"] == "planning"
    assert "流水线" in payload["variant"]["guidance"]


def test_inject_without_issue_type_has_no_variant(fw):
    assert "variant" not in fw.inject("planning")


def test_inject_has_no_other_steps_or_machine_rules(fw):
    payload = fw.inject("typed_validation", "test_task")
    assert "machine_rules" not in payload
    assert "steps" not in payload
    assert "type_variants" not in payload
    assert "event_steps" not in payload
    assert "variant" in payload
    assert payload["variant"]["guidance"]


def test_inject_for_event_new_requirement(fw):
    payload = fw.inject_for_event("new_requirement", "it_requirement")
    assert payload["step"]["id"] == fw.event_steps["new_requirement"]
    assert "variant" in payload


def test_inject_for_event_proposed_subtask_without_type(fw):
    payload = fw.inject_for_event("proposed_subtask")
    assert payload["step"]["id"] == "planning"
    assert "variant" not in payload


# ── 严格校验：坏文件逐条拒绝 ──────────────────────────────────────────────

def test_rejects_unknown_top_level_key(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["extra"] = 1
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_missing_top_level_key(tmp_path, raw):
    data = copy.deepcopy(raw)
    del data["steps"]
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_wrong_version(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["version"] = 2
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_missing_step(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"].pop()
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_duplicate_step_id(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][1]["id"] = "intake"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_wrong_step_order(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][0]["id"], data["steps"][1]["id"] = "admission", "intake"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_empty_step_field(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][2]["name"] = ""
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_bad_role(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][0]["role"] = "robot"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_missing_stagnation(tmp_path, raw):
    data = copy.deepcopy(raw)
    del data["steps"][3]["stagnation"]
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_non_positive_max_seconds(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][3]["stagnation"]["max_seconds"] = 0
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_bad_timeout_action(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["steps"][3]["stagnation"]["on_timeout"] = "page"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_bad_event_mapping(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["event_steps"]["new_requirement"] = "nowhere"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_variant_on_wrong_step(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["type_variants"]["dev_task"]["execution"] = {"guidance": "x"}
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_unknown_issue_type(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["type_variants"]["ops_task"] = {
        "planning": {"guidance": "x"}}
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_variant_without_guidance(tmp_path, raw):
    data = copy.deepcopy(raw)
    del data["type_variants"]["dev_task"]["planning"]["guidance"]
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_unknown_machine_rule(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["machine_rules"]["extra_rule"] = 1
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_negative_retry_max(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["machine_rules"]["retry_max"] = -1
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_non_positive_check_interval(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["machine_rules"]["stagnation_check_seconds"] = 0
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_missing_file(tmp_path):
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(tmp_path / "nope.yaml")


# ── 澄清规则：坏文件逐条拒绝 ──────────────────────────────────────────────

def test_rejects_missing_clarification(tmp_path, raw):
    data = copy.deepcopy(raw)
    del data["clarification"]
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_unknown_clarification_key(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["clarification"]["extra"] = 1
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_unknown_action_class(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["clarification"]["action_classes"]["delete_all"] = {
        "label": "删除一切", "verdict": "stop"}
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_missing_action_class(tmp_path, raw):
    data = copy.deepcopy(raw)
    del data["clarification"]["action_classes"]["read"]
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_unknown_action_class_key(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["clarification"]["action_classes"]["read"]["extra"] = "x"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_bad_action_verdict(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["clarification"]["action_classes"]["read"]["verdict"] = "maybe"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_empty_action_label(tmp_path, raw):
    data = copy.deepcopy(raw)
    data["clarification"]["action_classes"]["read"]["label"] = "  "
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_non_positive_assumption_max(tmp_path, raw):
    for value in (0, -1):
        data = copy.deepcopy(raw)
        data["clarification"]["assumption_max"] = value
        with pytest.raises(DeliveryFrameworkError):
            load_delivery_framework(_write(tmp_path, data))


def test_rejects_only_proceed_verdict(tmp_path, raw):
    data = copy.deepcopy(raw)
    for spec in data["clarification"]["action_classes"].values():
        spec["verdict"] = "proceed"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))


def test_rejects_only_stop_verdict(tmp_path, raw):
    data = copy.deepcopy(raw)
    for spec in data["clarification"]["action_classes"].values():
        spec["verdict"] = "stop"
    with pytest.raises(DeliveryFrameworkError):
        load_delivery_framework(_write(tmp_path, data))
