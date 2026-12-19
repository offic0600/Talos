"""delivery.yaml 的加载、严格校验与当前步骤注入。

与 routing.yaml / loader.py 同一层设计：YAML 是部署资产（策略），
本模块是唯一的解释器。任何不合法之处一律抛 DeliveryFrameworkError，
拒绝降级加载，也不复用 PolicyError。

消费方式：调度器只取“当前步骤 + 该事项类型的变体”注入规划信封；
整份框架与 machine_rules 不进入模型输入。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

DEFAULT_DELIVERY_PATH = Path(__file__).resolve().parent / "delivery.yaml"

STEP_ORDER: tuple[str, ...] = (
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

ROLES = frozenset({"human", "scheduler", "planner", "worker", "executor"})
ON_TIMEOUT_ACTIONS = frozenset(
    {"remind_human", "alert", "retry_then_human", "fail_validation"})
EVENT_KEYS = frozenset({"new_requirement", "blocked_task", "proposed_subtask"})
VARIANT_STEPS = frozenset({"clarification", "planning", "typed_validation"})
ISSUE_TYPES = frozenset({"it_requirement", "dev_task", "test_task", "defect"})
MACHINE_RULE_KEYS = frozenset(
    {"retry_max", "rejection_replan_max", "stagnation_check_seconds"})
CLARIFICATION_KEYS = frozenset({"assumption_max", "action_classes"})
ACTION_CLASS_KEYS = frozenset({"label", "verdict"})
ACTION_IDS = frozenset({
    "read",
    "write_repo",
    "write_requirement",
    "write_data",
    "call_external",
    "out_of_scope",
})
VERDICTS = frozenset({"proceed", "stop"})

TOP_LEVEL_KEYS = frozenset(
    {"version", "steps", "event_steps", "type_variants", "machine_rules",
     "clarification"})
STEP_KEYS = frozenset(
    {"id", "name", "role", "entry", "output", "exit", "stagnation"})
STAGNATION_KEYS = frozenset({"max_seconds", "on_timeout"})
VARIANT_KEYS = frozenset({"guidance", "hard_stop"})


class DeliveryFrameworkError(Exception):
    """交付主框架文件不合法或无法加载。"""


@dataclass(frozen=True)
class Stagnation:
    max_seconds: int
    on_timeout: str


@dataclass(frozen=True)
class Step:
    id: str
    name: str
    role: str
    entry: str
    output: str
    exit: str
    stagnation: Stagnation


@dataclass(frozen=True)
class ActionClass:
    id: str
    label: str
    verdict: str


@dataclass(frozen=True)
class ClarificationRules:
    assumption_max: int
    #: 按配置文件顺序保留的动作类。
    actions: dict[str, ActionClass]

    @property
    def action_ids(self) -> frozenset[str]:
        """闭集内的全部动作类 id。"""
        return frozenset(self.actions)

    def stop_labels(self, actions) -> list[str]:
        """返回给定动作中命中 stop 的中文标签，去重且按配置顺序。"""
        wanted = set(actions)
        labels: list[str] = []
        for action in self.actions.values():
            if action.id in wanted and action.verdict == "stop":
                if action.label not in labels:
                    labels.append(action.label)
        return labels

    def unknown(self, actions) -> list[str]:
        """返回不在闭集里的动作项（按输入顺序）。"""
        return [item for item in actions
                if not isinstance(item, str) or item not in self.actions]


@dataclass(frozen=True)
class DeliveryFramework:
    version: int
    steps: tuple[Step, ...]
    event_steps: dict[str, str]
    type_variants: dict[str, dict[str, dict[str, str]]]
    machine_rules: dict[str, int]
    clarification: ClarificationRules

    def step(self, step_id: str) -> Step:
        """按 id 取步骤；未知 id 抛 DeliveryFrameworkError。"""
        for item in self.steps:
            if item.id == step_id:
                return item
        raise DeliveryFrameworkError(f"未知步骤 id: {step_id!r}")

    def inject(self, step_id: str, issue_type: Optional[str] = None) -> dict[str, Any]:
        """只返回当前步骤的五要素；有类型变体时追加 variant。

        返回值绝不包含其它步骤、变体全集、machine_rules 或整份框架。
        """
        item = self.step(step_id)
        payload: dict[str, Any] = {
            "step": {
                "id": item.id,
                "name": item.name,
                "role": item.role,
                "entry": item.entry,
                "output": item.output,
                "exit": item.exit,
                "stagnation": {
                    "max_seconds": item.stagnation.max_seconds,
                    "on_timeout": item.stagnation.on_timeout,
                },
            }
        }
        if issue_type:
            variant = self.type_variants.get(issue_type, {}).get(step_id)
            if variant:
                payload["variant"] = dict(variant)
        return payload

    def inject_for_event(
        self, event: str, issue_type: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """按 event_steps 映射注入当前步骤；未知事件返回 None。"""
        step_id = self.event_steps.get(event)
        if step_id is None:
            return None
        return self.inject(step_id, issue_type)


# ── 加载与严格校验 ────────────────────────────────────────────────────────

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise DeliveryFrameworkError(f"{where} 必须是 mapping")
    return value


def _parse_stagnation(raw: Any, where: str) -> Stagnation:
    data = _require_mapping(raw, f"{where}.stagnation")
    unknown = set(data) - STAGNATION_KEYS
    if unknown:
        raise DeliveryFrameworkError(
            f"{where}.stagnation 存在未知键: {sorted(unknown)}")
    missing = STAGNATION_KEYS - set(data)
    if missing:
        raise DeliveryFrameworkError(
            f"{where}.stagnation 缺少必填键: {sorted(missing)}")
    max_seconds = data["max_seconds"]
    if not (_is_int(max_seconds) and max_seconds > 0):
        raise DeliveryFrameworkError(
            f"{where}.stagnation.max_seconds 必须是正整数，当前: {max_seconds!r}")
    on_timeout = data["on_timeout"]
    if on_timeout not in ON_TIMEOUT_ACTIONS:
        raise DeliveryFrameworkError(
            f"{where}.stagnation.on_timeout 非法: {on_timeout!r}"
            f"（允许: {sorted(ON_TIMEOUT_ACTIONS)}）")
    return Stagnation(max_seconds=max_seconds, on_timeout=on_timeout)


def _parse_steps(raw: Any) -> tuple[Step, ...]:
    if not isinstance(raw, list):
        raise DeliveryFrameworkError("steps 必须是列表")
    if len(raw) != len(STEP_ORDER):
        raise DeliveryFrameworkError(
            f"steps 必须恰好 {len(STEP_ORDER)} 条，当前 {len(raw)} 条")

    steps: list[Step] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        where = f"steps[{index}]"
        data = _require_mapping(item, where)
        unknown = set(data) - STEP_KEYS
        if unknown:
            raise DeliveryFrameworkError(f"{where} 存在未知键: {sorted(unknown)}")
        missing = STEP_KEYS - set(data)
        if missing:
            raise DeliveryFrameworkError(f"{where} 缺少必填键: {sorted(missing)}")

        for key in ("id", "name", "entry", "output", "exit"):
            if not _non_empty_str(data[key]):
                raise DeliveryFrameworkError(f"{where}.{key} 必须是非空字符串")

        step_id = data["id"]
        if step_id in seen:
            raise DeliveryFrameworkError(f"步骤 id 重复: {step_id!r}")
        seen.add(step_id)

        role = data["role"]
        if role not in ROLES:
            raise DeliveryFrameworkError(
                f"{where}.role 非法: {role!r}（允许: {sorted(ROLES)}）")

        steps.append(Step(
            id=step_id,
            name=data["name"],
            role=role,
            entry=data["entry"],
            output=data["output"],
            exit=data["exit"],
            stagnation=_parse_stagnation(data["stagnation"], where),
        ))

    ids = tuple(item.id for item in steps)
    if ids != STEP_ORDER:
        raise DeliveryFrameworkError(
            f"步骤 id 顺序必须是 {list(STEP_ORDER)}，当前: {list(ids)}")
    return tuple(steps)


def _parse_event_steps(raw: Any, step_ids: set[str]) -> dict[str, str]:
    data = _require_mapping(raw, "event_steps")
    unknown = set(data) - EVENT_KEYS
    if unknown:
        raise DeliveryFrameworkError(f"event_steps 存在未知事件: {sorted(unknown)}")
    missing = EVENT_KEYS - set(data)
    if missing:
        raise DeliveryFrameworkError(f"event_steps 缺少事件: {sorted(missing)}")
    for event, step_id in data.items():
        if step_id not in step_ids:
            raise DeliveryFrameworkError(
                f"event_steps.{event} 指向未知步骤: {step_id!r}")
    return dict(data)


def _parse_type_variants(raw: Any) -> dict[str, dict[str, dict[str, str]]]:
    data = _require_mapping(raw, "type_variants")
    unknown = set(data) - ISSUE_TYPES
    if unknown:
        raise DeliveryFrameworkError(f"type_variants 存在未知事项类型: {sorted(unknown)}")
    missing = ISSUE_TYPES - set(data)
    if missing:
        raise DeliveryFrameworkError(f"type_variants 缺少事项类型: {sorted(missing)}")

    variants: dict[str, dict[str, dict[str, str]]] = {}
    for issue_type, steps in data.items():
        where = f"type_variants.{issue_type}"
        step_map = _require_mapping(steps, where)
        if not step_map:
            raise DeliveryFrameworkError(f"{where} 不能为空")
        parsed: dict[str, dict[str, str]] = {}
        for step_id, variant in step_map.items():
            if step_id not in VARIANT_STEPS:
                raise DeliveryFrameworkError(
                    f"{where} 只能挂在 {sorted(VARIANT_STEPS)} 上，当前: {step_id!r}")
            v_where = f"{where}.{step_id}"
            v_data = _require_mapping(variant, v_where)
            v_unknown = set(v_data) - VARIANT_KEYS
            if v_unknown:
                raise DeliveryFrameworkError(
                    f"{v_where} 存在未知键: {sorted(v_unknown)}")
            if not _non_empty_str(v_data.get("guidance")):
                raise DeliveryFrameworkError(f"{v_where}.guidance 必须是非空字符串")
            if "hard_stop" in v_data and not _non_empty_str(v_data["hard_stop"]):
                raise DeliveryFrameworkError(f"{v_where}.hard_stop 必须是非空字符串")
            parsed[step_id] = dict(v_data)
        variants[issue_type] = parsed
    return variants


def _parse_machine_rules(raw: Any) -> dict[str, int]:
    data = _require_mapping(raw, "machine_rules")
    unknown = set(data) - MACHINE_RULE_KEYS
    if unknown:
        raise DeliveryFrameworkError(
            f"machine_rules 存在未知规则: {sorted(unknown)}")
    missing = MACHINE_RULE_KEYS - set(data)
    if missing:
        raise DeliveryFrameworkError(f"machine_rules 缺少规则: {sorted(missing)}")

    for key in ("retry_max", "rejection_replan_max"):
        value = data[key]
        if not (_is_int(value) and value >= 0):
            raise DeliveryFrameworkError(f"machine_rules.{key} 必须是非负整数")
    if not (_is_int(data["stagnation_check_seconds"])
            and data["stagnation_check_seconds"] > 0):
        raise DeliveryFrameworkError(
            "machine_rules.stagnation_check_seconds 必须是正整数")
    return dict(data)


def _parse_clarification(raw: Any) -> ClarificationRules:
    data = _require_mapping(raw, "clarification")
    unknown = set(data) - CLARIFICATION_KEYS
    if unknown:
        raise DeliveryFrameworkError(
            f"clarification 存在未知键: {sorted(unknown)}")
    missing = CLARIFICATION_KEYS - set(data)
    if missing:
        raise DeliveryFrameworkError(
            f"clarification 缺少必填键: {sorted(missing)}")

    assumption_max = data["assumption_max"]
    if not (_is_int(assumption_max) and assumption_max > 0):
        raise DeliveryFrameworkError(
            f"clarification.assumption_max 必须是正整数，当前: {assumption_max!r}")

    raw_actions = _require_mapping(
        data["action_classes"], "clarification.action_classes")
    unknown_ids = set(raw_actions) - ACTION_IDS
    if unknown_ids:
        raise DeliveryFrameworkError(
            f"clarification.action_classes 存在未知动作类: {sorted(unknown_ids)}")
    missing_ids = ACTION_IDS - set(raw_actions)
    if missing_ids:
        raise DeliveryFrameworkError(
            f"clarification.action_classes 缺少动作类: {sorted(missing_ids)}")

    actions: dict[str, ActionClass] = {}
    for action_id, spec in raw_actions.items():
        where = f"clarification.action_classes.{action_id}"
        spec_data = _require_mapping(spec, where)
        spec_unknown = set(spec_data) - ACTION_CLASS_KEYS
        if spec_unknown:
            raise DeliveryFrameworkError(
                f"{where} 存在未知键: {sorted(spec_unknown)}")
        spec_missing = ACTION_CLASS_KEYS - set(spec_data)
        if spec_missing:
            raise DeliveryFrameworkError(
                f"{where} 缺少必填键: {sorted(spec_missing)}")
        if not _non_empty_str(spec_data["label"]):
            raise DeliveryFrameworkError(f"{where}.label 必须是非空字符串")
        verdict = spec_data["verdict"]
        if verdict not in VERDICTS:
            raise DeliveryFrameworkError(
                f"{where}.verdict 非法: {verdict!r}（允许: {sorted(VERDICTS)}）")
        actions[action_id] = ActionClass(
            id=action_id,
            label=spec_data["label"],
            verdict=verdict,
        )

    verdicts = {action.verdict for action in actions.values()}
    missing_verdicts = VERDICTS - verdicts
    if missing_verdicts:
        raise DeliveryFrameworkError(
            f"clarification.action_classes 的 verdict 必须同时包含 "
            f"proceed 与 stop，缺少: {sorted(missing_verdicts)}")

    return ClarificationRules(assumption_max=assumption_max, actions=actions)


def load_delivery_framework(path: Optional[Path] = None) -> DeliveryFramework:
    """加载并严格校验交付主框架。任何不合法之处抛 DeliveryFrameworkError。"""
    p = Path(path) if path is not None else DEFAULT_DELIVERY_PATH
    if not p.is_file():
        raise DeliveryFrameworkError(f"交付主框架文件不存在: {p}")

    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise DeliveryFrameworkError(f"交付主框架 YAML 解析失败: {e}") from e

    data = _require_mapping(data, "交付主框架顶层")

    unknown = set(data) - TOP_LEVEL_KEYS
    if unknown:
        raise DeliveryFrameworkError(f"顶层存在未知键: {sorted(unknown)}")
    missing = TOP_LEVEL_KEYS - set(data)
    if missing:
        raise DeliveryFrameworkError(f"顶层缺少必填键: {sorted(missing)}")

    if data["version"] != 1:
        raise DeliveryFrameworkError(
            f"不支持的交付主框架版本: {data['version']!r}（仅支持 1）")

    steps = _parse_steps(data["steps"])
    step_ids = {item.id for item in steps}
    event_steps = _parse_event_steps(data["event_steps"], step_ids)
    type_variants = _parse_type_variants(data["type_variants"])
    machine_rules = _parse_machine_rules(data["machine_rules"])
    clarification = _parse_clarification(data["clarification"])

    return DeliveryFramework(
        version=data["version"],
        steps=steps,
        event_steps=event_steps,
        type_variants=type_variants,
        machine_rules=machine_rules,
        clarification=clarification,
    )
