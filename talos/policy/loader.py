"""routing.yaml 的加载、校验与解释。

Policy 对象三个职责：
  1. classify(labels) —— issue 标签 → RouteDecision（确定性，按 label id）
  2. validate_against_flow(flow_labels) —— 引用完整性：策略里的 label id
     必须存在于 Flow，且 name 一致（Flow 侧改名立刻暴露）
  3. audit_flow_labels(flow_labels) —— 覆盖完整性：类型组里出现策略
     未覆盖的新标签时告警（防止将来新增类型被静默 no_route）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

LABEL_ID_RE = re.compile(r"^label_\d+(_[a-z0-9]+)?$")
GROUP_ID_RE = re.compile(r"^label_group_\d+$")

DEFAULT_POLICY_PATH = Path(__file__).resolve().parent / "routing.yaml"

REQUIRED_KEYS = ("version", "type_group_id", "issue_types",
                 "explicit_exclusions", "default_route", "routes")


class PolicyError(Exception):
    """策略文件不合法或无法加载。"""


@dataclass(frozen=True)
class RouteDecision:
    """一次路由判定的结果。

    route: 命中的 issue_type key（如 "defect"），未命中为 "no_route"
    matched_label_id: 命中的白名单标签 id，未命中为 None
    reason: 机器可读的原因（matched:<名> / no_type_label /
            excluded:<名> / ambiguous:<名|名>）
    """

    route: str
    matched_label_id: Optional[str]
    reason: str


@dataclass
class Policy:
    version: int
    type_group_id: str
    issue_types: dict[str, dict[str, str]] = field(default_factory=dict)
    explicit_exclusions: list[dict[str, str]] = field(default_factory=list)
    default_route: str = "no_route"
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)

    # ── classify ───────────────────────────────────────────────────────────

    def classify(self, labels: Optional[list[dict]]) -> RouteDecision:
        """按 label id 判定 issue 的路由。

        规则（确定性，无 LLM 参与）：
          - 白名单命中且唯一        → 该类型
          - 白名单命中 ≥2，或白名单+排除同时出现 → 类型矛盾 → no_route/ambiguous
          - 仅命中排除清单          → no_route/excluded
          - 都没命中                → no_route/no_type_label
        """
        if not labels:
            return RouteDecision("no_route", None, "no_type_label")

        by_id = {lb.get("id"): lb for lb in labels if lb.get("id")}
        whitelist_hits = [
            (route, spec)
            for route, spec in self.issue_types.items()
            if spec["label_id"] in by_id
        ]
        exclusion_hits = [
            e for e in self.explicit_exclusions if e["label_id"] in by_id
        ]

        # 类型标签总数 = 白名单命中 + 排除命中（两者都是类型组标签）
        type_hits = len(whitelist_hits) + len(exclusion_hits)
        if type_hits >= 2:
            names = sorted(
                [spec["label_name"] for _, spec in whitelist_hits]
                + [e["label_name"] for e in exclusion_hits]
            )
            return RouteDecision("no_route", None, "ambiguous:" + "|".join(names))

        if whitelist_hits:
            route, spec = whitelist_hits[0]
            return RouteDecision(route, spec["label_id"], f"matched:{spec['label_name']}")

        if exclusion_hits:
            return RouteDecision(
                "no_route", None, f"excluded:{exclusion_hits[0]['label_name']}")

        return RouteDecision("no_route", None, "no_type_label")

    # ── Flow 元数据对齐 ────────────────────────────────────────────────────

    def validate_against_flow(self, flow_labels: list[dict]) -> list[str]:
        """引用完整性检查。返回错误列表，空列表 = 通过。

        flow_labels: Flow list_issue_labels 的全量结果
        （每项含 id / name / groupId）。
        """
        by_id = {lb.get("id"): lb for lb in flow_labels if lb.get("id")}
        errors: list[str] = []

        for route, spec in self.issue_types.items():
            live = by_id.get(spec["label_id"])
            if live is None:
                errors.append(
                    f"策略引用的标签在 Flow 不存在: {route} "
                    f"({spec['label_name']}, {spec['label_id']}) — 可能已被删除")
            elif live.get("name") != spec["label_name"]:
                errors.append(
                    f"标签名不一致: {route} 策略={spec['label_name']} "
                    f"Flow={live.get('name')} — Flow 侧已改名，请同步策略")

        for e in self.explicit_exclusions:
            live = by_id.get(e["label_id"])
            if live is None:
                errors.append(
                    f"排除项引用的标签在 Flow 不存在: "
                    f"{e['label_name']} ({e['label_id']})")
            elif live.get("name") != e["label_name"]:
                errors.append(
                    f"排除项标签名不一致: {e['label_name']} → {live.get('name')}")

        return errors

    def audit_flow_labels(self, flow_labels: list[dict]) -> list[str]:
        """覆盖完整性检查。返回告警列表，空列表 = 无未覆盖标签。

        类型组里出现策略既未白名单也未排除的标签时告警
        （防止 Flow 将来新增类型被静默 no_route）。
        """
        covered = {spec["label_id"] for spec in self.issue_types.values()}
        covered |= {e["label_id"] for e in self.explicit_exclusions}
        warnings: list[str] = []
        for lb in flow_labels:
            if lb.get("groupId") != self.type_group_id:
                continue
            if lb.get("id") not in covered:
                warnings.append(
                    f"类型组存在未覆盖标签: {lb.get('name')} "
                    f"({lb.get('id')}) — 请加入白名单或排除清单")
        return warnings


# ── 加载与校验 ────────────────────────────────────────────────────────────

def load_policy(path: Optional[Path] = None) -> Policy:
    """加载并校验策略文件。任何不合法之处抛 PolicyError，拒绝降级加载。"""
    p = Path(path) if path is not None else DEFAULT_POLICY_PATH
    if not p.is_file():
        raise PolicyError(f"策略文件不存在: {p}")

    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise PolicyError(f"策略文件 YAML 解析失败: {e}") from e

    if not isinstance(data, dict):
        raise PolicyError("策略文件顶层必须是 mapping")

    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise PolicyError(f"策略缺少必填字段: {missing}")

    if data["version"] != 1:
        raise PolicyError(f"不支持的策略版本: {data['version']!r}（仅支持 1）")

    if not GROUP_ID_RE.match(str(data["type_group_id"])):
        raise PolicyError(f"type_group_id 格式非法: {data['type_group_id']!r}")

    issue_types = data["issue_types"]
    if not isinstance(issue_types, dict) or not issue_types:
        raise PolicyError("issue_types 必须是非空 mapping")

    seen_ids: dict[str, str] = {}
    for route, spec in issue_types.items():
        if not re.match(r"^[a-z][a-z0-9_]*$", str(route)):
            raise PolicyError(f"issue_type key 非法: {route!r}（小写字母数字下划线）")
        if not isinstance(spec, dict):
            raise PolicyError(f"issue_types.{route} 必须是 mapping")
        label_id = spec.get("label_id", "")
        label_name = spec.get("label_name", "")
        if not LABEL_ID_RE.match(str(label_id)):
            raise PolicyError(f"issue_types.{route}.label_id 格式非法: {label_id!r}")
        if not label_name:
            raise PolicyError(f"issue_types.{route}.label_name 不能为空")
        if label_id in seen_ids:
            raise PolicyError(
                f"label_id 重复: {label_id} 同时用于 {seen_ids[label_id]} 和 {route}")
        seen_ids[label_id] = str(route)

    exclusions = data["explicit_exclusions"]
    if not isinstance(exclusions, list):
        raise PolicyError("explicit_exclusions 必须是列表")
    exclusion_ids: set[str] = set()
    for e in exclusions:
        if not isinstance(e, dict) or not LABEL_ID_RE.match(str(e.get("label_id", ""))):
            raise PolicyError(f"排除项 label_id 非法: {e!r}")
        if not e.get("reason"):
            raise PolicyError(f"排除项必须写明 reason: {e.get('label_name')!r}")
        if e["label_id"] in seen_ids:
            raise PolicyError(
                f"排除项与白名单冲突: {e['label_id']} 已是 {seen_ids[e['label_id']]}")
        if e["label_id"] in exclusion_ids:
            raise PolicyError(f"排除项 label_id 重复: {e['label_id']}")
        exclusion_ids.add(e["label_id"])

    # v1 硬性约束：默认路由必须是 no_route（deny-by-default 不允许放宽）
    if data["default_route"] != "no_route":
        raise PolicyError(
            f"default_route 必须是 'no_route'（deny-by-default），当前: "
            f"{data['default_route']!r}")

    routes = data["routes"]
    if not isinstance(routes, dict):
        raise PolicyError("routes 必须是 mapping")
    expected = set(issue_types) | {"no_route"}
    if set(routes) != expected:
        raise PolicyError(
            f"routes 必须恰好覆盖全部 issue_type + no_route，"
            f"缺失: {sorted(expected - set(routes))}，多余: {sorted(set(routes) - expected)}")
    if not isinstance(routes.get("no_route", {}).get("action"), str):
        raise PolicyError("routes.no_route.action 必须是字符串（v1: skip_and_log）")

    return Policy(
        version=data["version"],
        type_group_id=str(data["type_group_id"]),
        issue_types=issue_types,
        explicit_exclusions=exclusions,
        default_route=data["default_route"],
        routes=routes,
    )
