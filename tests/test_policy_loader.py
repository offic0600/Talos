"""Policy v1：事项类型路由策略（routing.yaml + PolicyLoader）。

背景（2026-12-07 查证）：Flow 的 issue 没有 type 字段，类型由标签表达；
"事项类型"是 workspace 标签里的一个组（groupId=label_group_1791618042413721813），
含 5 个标签：IT需求 / 开发任务 / 测试任务 / 缺陷 / Feature request。

v1 策略：只处理四类（白名单），Feature request 显式排除，
其余一律 no_route（deny-by-default）。策略外置为声明式 YAML，
由代码严格解释（确定性路由），不依赖 LLM 解读。
"""

from pathlib import Path

import pytest

from talos.policy import Policy, PolicyError, load_policy

POLICY_DIR = Path(__file__).resolve().parent.parent / "talos" / "policy"

# ── 真实 Flow 数据快照（2026-12-07 从生产 workspace 抓取）─────────────────
# 类型组全量 5 标签 + 若干非类型组标签（噪声）
REAL_TYPE_GROUP = "label_group_1791618042413721813"
REAL_FLOW_LABELS = [
    {"id": "label_1791618236863941655", "name": "IT需求", "groupId": REAL_TYPE_GROUP},
    {"id": "label_1791618241886262784", "name": "开发任务", "groupId": REAL_TYPE_GROUP},
    {"id": "label_1791618246907113273", "name": "测试任务", "groupId": REAL_TYPE_GROUP},
    {"id": "label_1791618251929638791", "name": "缺陷", "groupId": REAL_TYPE_GROUP},
    {"id": "label_1792734581248685686", "name": "Feature request", "groupId": REAL_TYPE_GROUP},
    # 非类型组噪声：系统组 / 委员会组 / 无组
    {"id": "label_1791856482054453283", "name": "S05190", "groupId": "label_group_1791856440766229609"},
    {"id": "label_1791856370444884813", "name": "IT委员会", "groupId": "label_group_1791856358919240943"},
    {"id": "label_1796367418006532058_7qrdw79ya6", "name": "需人工介入", "groupId": None},
]


# ── 策略文件本体 ──────────────────────────────────────────────────────────

def test_policy_file_loads_from_default_path():
    policy = load_policy()
    assert policy.version == 1


def test_whitelist_is_exactly_the_four_types():
    policy = load_policy()
    names = {spec["label_name"] for spec in policy.issue_types.values()}
    assert names == {"IT需求", "开发任务", "测试任务", "缺陷"}


def test_default_route_is_no_route():
    """v1 硬性要求：deny-by-default，未命中白名单一律 no_route。"""
    policy = load_policy()
    assert policy.default_route == "no_route"


def test_feature_request_is_explicitly_excluded():
    """同组第 5 个标签必须显式排除（有 reason），不允许静默漏掉。"""
    policy = load_policy()
    excluded_ids = {e["label_id"] for e in policy.explicit_exclusions}
    assert "label_1792734581248685686" in excluded_ids
    for e in policy.explicit_exclusions:
        assert e.get("reason"), "排除项必须写明 reason"


# ── classify：issue 标签 → 路由决策 ────────────────────────────────────────

def test_classify_defect_issue():
    policy = load_policy()
    d = policy.classify([{"id": "label_1791618251929638791", "name": "缺陷"},
                         {"id": "label_1791856482054453283", "name": "S05190"}])
    assert d.route == "defect"
    assert d.matched_label_id == "label_1791618251929638791"
    assert "缺陷" in d.reason


def test_classify_no_labels_is_no_route():
    policy = load_policy()
    d = policy.classify([])
    assert d.route == "no_route"
    assert d.matched_label_id is None


def test_classify_non_type_labels_only_is_no_route():
    """只有系统/委员会/需人工介入等非类型标签 → no_route，且不算 excluded。"""
    policy = load_policy()
    d = policy.classify([{"id": "label_1791856482054453283", "name": "S05190"},
                         {"id": "label_1796367418006532058_7qrdw79ya6", "name": "需人工介入"}])
    assert d.route == "no_route"
    assert d.reason == "no_type_label"


def test_classify_excluded_label_is_no_route_with_reason():
    policy = load_policy()
    d = policy.classify([{"id": "label_1792734581248685686", "name": "Feature request"}])
    assert d.route == "no_route"
    assert d.reason.startswith("excluded:")
    assert "Feature request" in d.reason


def test_classify_two_whitelisted_types_is_ambiguous():
    """一张 issue 带两个类型标签（如 缺陷+开发任务）→ 类型矛盾 → no_route。"""
    policy = load_policy()
    d = policy.classify([{"id": "label_1791618251929638791", "name": "缺陷"},
                         {"id": "label_1791618241886262784", "name": "开发任务"}])
    assert d.route == "no_route"
    assert d.reason.startswith("ambiguous:")


def test_classify_whitelisted_plus_excluded_is_ambiguous():
    """缺陷 + Feature request 同挂 → 同为类型标签、互相矛盾 → no_route。"""
    policy = load_policy()
    d = policy.classify([{"id": "label_1791618251929638791", "name": "缺陷"},
                         {"id": "label_1792734581248685686", "name": "Feature request"}])
    assert d.route == "no_route"
    assert d.reason.startswith("ambiguous:")


def test_classify_matches_by_label_id_not_name():
    """路由按 label id 匹配（id 稳定），标签改名不影响命中。"""
    policy = load_policy()
    d = policy.classify([{"id": "label_1791618241886262784", "name": "名字已被改掉"}])
    assert d.route == "dev_task"


# ── 与 Flow 元数据对齐 ────────────────────────────────────────────────────

def test_validate_against_real_flow_snapshot():
    policy = load_policy()
    assert policy.validate_against_flow(REAL_FLOW_LABELS) == []


def test_validate_catches_label_deleted_from_flow():
    policy = load_policy()
    flow = [l for l in REAL_FLOW_LABELS if l["id"] != "label_1791618251929638791"]
    errors = policy.validate_against_flow(flow)
    assert any("缺陷" in e for e in errors)


def test_validate_catches_label_rename():
    policy = load_policy()
    flow = [dict(l) for l in REAL_FLOW_LABELS]
    for l in flow:
        if l["id"] == "label_1791618236863941655":
            l["name"] = "IT需求V2"
    errors = policy.validate_against_flow(flow)
    assert any("不一致" in e for e in errors)


def test_audit_flags_new_uncovered_type_label():
    """Flow 类型组将来新增标签而策略未覆盖 → 审计告警（而非静默 no_route）。"""
    policy = load_policy()
    flow = REAL_FLOW_LABELS + [
        {"id": "label_9999999999999999999", "name": "运维任务", "groupId": REAL_TYPE_GROUP},
    ]
    warnings = policy.audit_flow_labels(flow)
    assert any("运维任务" in w for w in warnings)


def test_audit_quiet_on_covered_labels():
    policy = load_policy()
    assert policy.audit_flow_labels(REAL_FLOW_LABELS) == []


# ── Loader 校验：坏策略必须拒载 ───────────────────────────────────────────

def _load_yaml(tmp_path, content):
    p = tmp_path / "routing.yaml"
    p.write_text(content, encoding="utf-8")
    return load_policy(p)


def test_rejects_unknown_version(tmp_path):
    with pytest.raises(PolicyError, match="版本"):
        _load_yaml(tmp_path, """
version: 2
type_group_id: label_group_1791618042413721813
issue_types:
  a: {label_id: label_1, label_name: 甲}
explicit_exclusions: []
default_route: no_route
routes:
  a: {pipeline: default}
  no_route: {action: skip_and_log}
""")


def test_rejects_duplicate_label_ids(tmp_path):
    with pytest.raises(PolicyError, match="重复"):
        _load_yaml(tmp_path, """
version: 1
type_group_id: label_group_1791618042413721813
issue_types:
  a: {label_id: label_1, label_name: 甲}
  b: {label_id: label_1, label_name: 乙}
explicit_exclusions: []
default_route: no_route
routes:
  a: {pipeline: default}
  b: {pipeline: default}
  no_route: {action: skip_and_log}
""")


def test_rejects_default_route_other_than_no_route(tmp_path):
    with pytest.raises(PolicyError, match="default_route"):
        _load_yaml(tmp_path, """
version: 1
type_group_id: label_group_1791618042413721813
issue_types:
  a: {label_id: label_1, label_name: 甲}
explicit_exclusions: []
default_route: a
routes:
  a: {pipeline: default}
  no_route: {action: skip_and_log}
""")


def test_rejects_routes_not_covering_all_types(tmp_path):
    with pytest.raises(PolicyError, match="routes"):
        _load_yaml(tmp_path, """
version: 1
type_group_id: label_group_1791618042413721813
issue_types:
  a: {label_id: label_1, label_name: 甲}
  b: {label_id: label_2, label_name: 乙}
explicit_exclusions: []
default_route: no_route
routes:
  a: {pipeline: default}
  no_route: {action: skip_and_log}
""")


def test_rejects_exclusion_overlapping_whitelist(tmp_path):
    with pytest.raises(PolicyError, match="排除"):
        _load_yaml(tmp_path, """
version: 1
type_group_id: label_group_1791618042413721813
issue_types:
  a: {label_id: label_1, label_name: 甲}
explicit_exclusions:
  - {label_id: label_1, label_name: 甲, reason: 冲突}
default_route: no_route
routes:
  a: {pipeline: default}
  no_route: {action: skip_and_log}
""")


def test_rejects_missing_file(tmp_path):
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "nope.yaml")
