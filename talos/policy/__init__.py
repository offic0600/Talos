"""Talos 路由策略：声明式 YAML + 代码严格解释。

设计原则（2026-12-07 与用户对齐）：
  - md/yaml 文件是"策略"，不是"决策器"；决策器 = 策略文件 + 本加载器。
  - 路由判断必须确定性：按 label id 匹配，不由 LLM 自由解读。
  - deny-by-default：未命中白名单一律 no_route。
  - 权限与安全条款必须由代码强制执行，策略文件只是给人审的声明。
"""

from talos.policy.loader import Policy, PolicyError, RouteDecision, load_policy

__all__ = ["Policy", "PolicyError", "RouteDecision", "load_policy"]
