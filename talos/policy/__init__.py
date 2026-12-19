"""Talos 策略资产：声明式 YAML + 代码严格解释。

设计原则（2026-12-07 与用户对齐）：
  - md/yaml 文件是"策略"，不是"决策器"；决策器 = 策略文件 + 本加载器。
  - 路由判断必须确定性：按 label id 匹配，不由 LLM 自由解读。
  - deny-by-default：未命中白名单一律 no_route。
  - 权限与安全条款必须由代码强制执行，策略文件只是给人审的声明。

交付主框架（delivery.yaml）与路由策略同级，由 delivery_loader 严格校验；
调度器只取“当前步骤 + 类型变体”注入规划输入。
"""

from talos.policy.delivery_loader import (
    ActionClass,
    ClarificationRules,
    DeliveryFramework,
    DeliveryFrameworkError,
    Step,
    Stagnation,
    load_delivery_framework,
)
from talos.policy.loader import Policy, PolicyError, RouteDecision, load_policy

__all__ = [
    "ActionClass",
    "ClarificationRules",
    "DeliveryFramework",
    "DeliveryFrameworkError",
    "Policy",
    "PolicyError",
    "RouteDecision",
    "Step",
    "Stagnation",
    "load_delivery_framework",
    "load_policy",
]
