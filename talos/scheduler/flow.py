"""Scheduler Flow MCP client — extends FlowClient with write methods.

All Flow calls go through talos/flow/client.py (FlowClient).
This module adds write methods needed by the scheduler:
  - save_comment(identifier, body)
  - save_issue_labels(identifier, labels)
  - create_issue_label(name)

The read method list_issue_attachments is inherited from FlowClient.

Design §5: writeback always writes a comment; labels are optional.
Design §7.2: Flow MCP via streamable HTTP + hermes OAuth, never read token file directly.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from talos.flow.client import FlowClient
from talos.scheduler.constants import log_event


class SchedulerFlowClient(FlowClient):
    """Flow client with write methods for the scheduler.

    Read methods (list_issue_attachments etc.) are inherited from FlowClient.
    """

    def __init__(self, server_url: Optional[str] = None):
        super().__init__(server_url)
        # v1.1 R3: process-local cache for identifier → internal id mapping
        # v1.4 R18: only id mapping persists across ticks; issue content is per-tick
        self._id_cache: dict[str, str] = {}
        self._issue_cache: dict[str, dict] = {}  # per-tick only, cleared by clear_tick_cache

    async def _resolve_internal_id(self, identifier: str) -> str:
        """Resolve a Flow identifier (XN3RJ-75758) to internal id (issue_75758).

        Uses process-local cache. On cache miss, calls get_issue.
        If the identifier already looks like an internal id (starts with 'issue_'),
        returns it as-is.
        """
        # Already an internal id
        if identifier.startswith("issue_"):
            return identifier

        # Check cache
        if identifier in self._id_cache:
            return self._id_cache[identifier]

        # Cache miss: call get_issue
        result = await self._call_tool("get_issue", {"id": identifier})
        data = self._parse_result(result)
        internal_id = data.get("id", "")
        if not internal_id:
            raise RuntimeError(f"Flow get_issue returned no id for {identifier}")

        self._id_cache[identifier] = internal_id
        # v1.4 R18: don't cache full issue dict in _resolve_internal_id;
        # issue content is per-tick only (cleared by clear_tick_cache)
        return internal_id

    async def get_issue_full(self, identifier: str) -> dict:
        """Get full issue dict (with url field) by identifier.

        v1.4 R18: uses per-tick cache only. Cleared at tick start by
        clear_tick_cache() so human edits are visible without restart.
        list_issues does not return 'url' field; this method does.
        """
        if identifier in self._issue_cache:
            return self._issue_cache[identifier]
        result = await self._call_tool("get_issue", {"id": identifier})
        data = self._parse_result(result)
        self._issue_cache[identifier] = data
        if "id" in data:
            self._id_cache[identifier] = data["id"]
        return data

    def clear_tick_cache(self) -> None:
        """Clear per-tick issue cache (call at the start of each tick).

        v1.4 R18: identifier→internal_id mapping persists across ticks;
        full issue content is re-fetched each tick.
        """
        self._issue_cache.clear()

    async def save_comment(self, identifier: str, body: str) -> dict:
        """Write a comment on a Flow issue (§5 writeback).

        Uses internal id (issue_XXXXX) resolved from identifier (XN3RJ-XXXXX).
        Raises RuntimeError on any failure — never silently swallows errors.
        """
        internal_id = await self._resolve_internal_id(identifier)
        result = await self._call_tool("save_comment", {
            "issueId": internal_id,
            "body": body,
        })
        if result is None:
            raise RuntimeError(f"Flow save_comment returned None for {identifier}")
        return self._parse_result(result)

    async def list_comments(self, identifier: str) -> list[dict]:
        """读取事项的全部评论（回写前核对远端，避免重复评论）。

        调用 Flow MCP ``list_comments``，按 ``nextCursor`` 翻页直到取尽。
        实测 ``issueId`` 可直接接受 identifier（如 X9EZE-32054），无需先
        解析内部 id。

        Returns:
            list[dict]: 评论对象列表，``body`` 字段为正文。

        Raises:
            RuntimeError: 连接失败、MCP 报错或返回结构不可解析。
        """
        comments: list[dict] = []
        args: dict = {"issueId": identifier, "limit": 100}
        while True:
            result = await self._call_tool("list_comments", args)
            if result is None:
                raise RuntimeError(f"Flow list_comments returned None for {identifier}")
            data = self._parse_result(result)
            items = data.get("items")
            if not isinstance(items, list):
                raise RuntimeError(
                    f"Flow list_comments returned no items for {identifier}"
                )
            comments.extend(item for item in items if isinstance(item, dict))
            next_cursor = data.get("nextCursor")
            if not next_cursor:
                break
            args = {"issueId": identifier, "cursor": next_cursor, "limit": 100}
        return comments

    async def save_issue_labels(self, identifier: str, labels: list[str]) -> dict:
        """Set labels on a Flow issue (§5 needs_human label).

        Uses internal id (issue_XXXXX) resolved from identifier (XN3RJ-XXXXX).
        Raises RuntimeError on any failure.
        """
        internal_id = await self._resolve_internal_id(identifier)
        result = await self._call_tool("save_issue", {
            "id": internal_id,
            "labels": labels,
        })
        if result is None:
            raise RuntimeError(f"Flow save_issue_labels returned None for {identifier}")
        self._issue_cache.pop(identifier, None)
        return self._parse_result(result)

    async def create_issue_label(self, name: str) -> dict:
        """Create a label in Flow if it doesn't exist (§5).

        Used once to create the「需人工介入」label.
        Raises RuntimeError on any failure.
        """
        result = await self._call_tool("create_issue_label", {
            "name": name,
        })
        if result is None:
            raise RuntimeError(f"Flow create_issue_label returned None for name={name}")
        return self._parse_result(result)

    async def get_issue_labels(self, identifier: str) -> list[str]:
        """读取事项当前标签名列表（合并/剔除写回的前置读取）。

        2026-12-07 生产缺陷修复：save_issue(labels=...) 是整体替换语义，
        回写必须先读当前标签再做合并/剔除，否则会抹掉用户打的
        事项类型标签（策略闸门依赖）和其他业务标签。

        兼容两种返回形态（实测生产）：get_issue 返回标签名字符串列表，
        list_issues 返回 [{"id","name"}] 对象列表。
        """
        data = await self.get_issue_full(identifier)
        names: list[str] = []
        for lb in data.get("labels", []):
            if isinstance(lb, str):
                names.append(lb)
            elif isinstance(lb, dict) and lb.get("name"):
                names.append(lb["name"])
        return names

    async def add_issue_label(self, identifier: str, label: str) -> dict:
        """合并语义加标签：当前标签 ∪ {label}，已存在则不重复写。"""
        names = await self.get_issue_labels(identifier)
        if label in names:
            return {"id": await self._resolve_internal_id(identifier), "labels": names}
        return await self.save_issue_labels(identifier, names + [label])

    async def remove_issue_label(self, identifier: str, label: str) -> dict:
        """剔除语义删标签：仅移除 label，保留其他标签。"""
        names = await self.get_issue_labels(identifier)
        if label not in names:
            return {"id": await self._resolve_internal_id(identifier), "labels": names}
        return await self.save_issue_labels(identifier, [n for n in names if n != label])

    async def set_issue_state(self, identifier: str, state: str) -> dict:
        """推进事项状态（规划→进行中 / 交付→待验收）。

        实测（2026-12-07 生产 X9EZE-31377）：save_issue 直接接受
        identifier 修改 state，无需解析内部 id。旧的 §8 状态写入
        问题已不存在。
        """
        result = await self._call_tool("save_issue", {
            "id": identifier,
            "state": state,
        })
        if result is None:
            raise RuntimeError(f"Flow set_issue_state returned None for {identifier}")
        self._issue_cache.pop(identifier, None)
        return self._parse_result(result)

    async def list_issues_by_state(self, team: str, state_filter: Optional[dict] = None) -> list[dict]:
        """List issues for a team, optionally filtered by state (§3.1).

        state_filter example: {"type": "unstarted"} or {"name": "待开始"}
        """
        args: dict = {"team": team, "limit": 50}
        if state_filter:
            args.update(state_filter)
        result = await self._call_tool("list_issues", args)
        issues = self._parse_issues_result(result)
        # v1.1 R3: populate id cache from list results
        for issue in issues:
            identifier = issue.get("identifier", "")
            internal_id = issue.get("id", "")
            if identifier and internal_id:
                self._id_cache[identifier] = internal_id
        return issues

    @staticmethod
    def _parse_result(result: Any) -> dict:
        """Parse a generic MCP call_tool result into a dict.

        Raises RuntimeError on unexpected structure.
        """
        import json

        if result is None:
            raise RuntimeError("Flow returned None")

        # v1.1 R4: check is_error before parsing — raise with original text
        if getattr(result, "is_error", None) is True:
            err_text = ""
            if hasattr(result, "content") and result.content:
                for block in result.content:
                    t = getattr(block, "text", None)
                    if t and isinstance(t, str):
                        err_text = t
                        break
            raise RuntimeError(f"Flow 返回错误: {err_text or '(no detail)'}")

        if hasattr(result, "content") and result.content:
            for block in result.content:
                text = getattr(block, "text", None)
                if text:
                    try:
                        data = json.loads(text)
                        if isinstance(data, dict):
                            return data
                        if isinstance(data, list) and data:
                            return data[0] if isinstance(data[0], dict) else {"data": data}
                        return {"data": data}
                    except (json.JSONDecodeError, TypeError):
                        continue

        if hasattr(result, "structuredContent") and result.structuredContent:
            data = result.structuredContent
            if isinstance(data, dict):
                return data

        raise RuntimeError("Flow returned unparseable result")


def run_async(coro):
    """Run an async coroutine from sync code."""
    return asyncio.run(coro)


# ── Sync wrappers on SchedulerFlowClient (for writeback.py) ──────────────

def _save_comment_sync(self, identifier: str, body: str) -> dict:
    return run_async(self.save_comment(identifier, body))

def _list_comments_sync(self, identifier: str) -> list[dict]:
    return run_async(self.list_comments(identifier))

def _save_issue_labels_sync(self, identifier: str, labels: list[str]) -> dict:
    return run_async(self.save_issue_labels(identifier, labels))

def _create_issue_label_sync(self, name: str) -> dict:
    return run_async(self.create_issue_label(name))

def _add_issue_label_sync(self, identifier: str, label: str) -> dict:
    return run_async(self.add_issue_label(identifier, label))

def _remove_issue_label_sync(self, identifier: str, label: str) -> dict:
    return run_async(self.remove_issue_label(identifier, label))

def _set_issue_state_sync(self, identifier: str, state: str) -> dict:
    return run_async(self.set_issue_state(identifier, state))

def _call_tool_sync(self, tool_name: str, arguments: dict) -> Any:
    return run_async(self._call_tool(tool_name, arguments))

# Attach sync wrappers to the class
SchedulerFlowClient.save_comment_sync = _save_comment_sync
SchedulerFlowClient.list_comments_sync = _list_comments_sync
SchedulerFlowClient.save_issue_labels_sync = _save_issue_labels_sync
SchedulerFlowClient.create_issue_label_sync = _create_issue_label_sync
SchedulerFlowClient.add_issue_label_sync = _add_issue_label_sync
SchedulerFlowClient.remove_issue_label_sync = _remove_issue_label_sync
SchedulerFlowClient.set_issue_state_sync = _set_issue_state_sync
SchedulerFlowClient._call_tool_sync = _call_tool_sync
