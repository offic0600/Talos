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

    async def save_comment(self, identifier: str, body: str) -> dict:
        """Write a comment on a Flow issue (§5 writeback).

        Raises RuntimeError on any failure — never silently swallows errors.
        """
        result = await self._call_tool("save_comment", {
            "issueId": identifier,
            "body": body,
        })
        if result is None:
            raise RuntimeError(f"Flow save_comment returned None for {identifier}")
        return self._parse_result(result)

    async def save_issue_labels(self, identifier: str, labels: list[str]) -> dict:
        """Set labels on a Flow issue (§5 needs_human label).

        Raises RuntimeError on any failure.
        """
        result = await self._call_tool("save_issue", {
            "id": identifier,
            "labels": labels,
        })
        if result is None:
            raise RuntimeError(f"Flow save_issue_labels returned None for {identifier}")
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

    async def list_issues_by_state(self, team: str, state_filter: Optional[dict] = None) -> list[dict]:
        """List issues for a team, optionally filtered by state (§3.1).

        state_filter example: {"type": "unstarted"} or {"name": "待开始"}
        """
        args: dict = {"team": team, "limit": 50}
        if state_filter:
            args.update(state_filter)
        result = await self._call_tool("list_issues", args)
        return self._parse_issues_result(result)

    @staticmethod
    def _parse_result(result: Any) -> dict:
        """Parse a generic MCP call_tool result into a dict.

        Raises RuntimeError on unexpected structure.
        """
        import json

        if result is None:
            raise RuntimeError("Flow returned None")

        # v1.1 R4: check is_error before parsing — raise with original text
        if hasattr(result, "is_error") and result.is_error:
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

def _save_issue_labels_sync(self, identifier: str, labels: list[str]) -> dict:
    return run_async(self.save_issue_labels(identifier, labels))

def _create_issue_label_sync(self, name: str) -> dict:
    return run_async(self.create_issue_label(name))

def _call_tool_sync(self, tool_name: str, arguments: dict) -> Any:
    return run_async(self._call_tool(tool_name, arguments))

# Attach sync wrappers to the class
SchedulerFlowClient.save_comment_sync = _save_comment_sync
SchedulerFlowClient.save_issue_labels_sync = _save_issue_labels_sync
SchedulerFlowClient.create_issue_label_sync = _create_issue_label_sync
SchedulerFlowClient._call_tool_sync = _call_tool_sync
