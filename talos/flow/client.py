"""Flow MCP read-only client (E4/E5 shared module).

Encapsulates httpx2 + MCP ClientSession + hermes OAuth manager.
Provides read-only methods like list_issue_attachments(identifier).

Uses the connection pattern verified in SCHEDULER_PRECHECK:
  httpx2.AsyncClient(auth=provider) → streamable_http_client → ClientSession
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Optional

# ── Default server URL ───────────────────────────────────────────────────

_DEFAULT_FLOW_URL = "https://aidp-test.haier.net/mcp"


class FlowClient:
    """Read-only Flow MCP client.

    All methods are async. For sync callers, use ``asyncio.run(client.method())``.

    The client does NOT manage token lifecycle — it relies on the hermes OAuth
    manager (HermesTokenStorage) for refresh. The caller is responsible for
    ensuring tokens are valid before calling (E5: spawn-time refresh).
    """

    def __init__(self, server_url: Optional[str] = None):
        self.server_url = server_url or os.environ.get("TALOS_FLOW_URL", _DEFAULT_FLOW_URL)

    async def _get_session(self):
        """Build and return an initialized MCP ClientSession.

        Yields the session inside an async context manager chain.
        Callers should use ``_call_tool`` instead of this directly.
        """
        # Import here so the module can be imported without hermes installed
        # (e.g. in unit tests with mocks).
        sys.path.insert(0, os.environ.get(
            "HERMES_AGENT_PATH",
            os.path.expanduser("~/.hermes/hermes-agent")
        ))
        import httpx2 as httpx
        from tools.mcp_oauth_manager import get_manager
        from mcp.client.streamable_http import streamable_http_client
        from mcp.client.session import ClientSession

        manager = get_manager()
        provider = manager.get_or_build_provider("flow", self.server_url, {})

        http_client = httpx.AsyncClient(
            auth=provider,
            follow_redirects=True,
            timeout=httpx.Timeout(30, read=300),
        )
        return http_client, streamable_http_client, ClientSession

    async def _call_tool(self, tool_name: str, arguments: dict) -> Any:
        """Call a Flow MCP tool and return the raw result.

        Raises:
            RuntimeError: on any connection or MCP-level error.
        """
        try:
            http_client, transport_factory, session_cls = await self._get_session()
        except Exception as e:
            raise RuntimeError(f"Flow client init failed: {e}")

        try:
            async with http_client:
                async with transport_factory(url=self.server_url, http_client=http_client) as streams:
                    if len(streams) == 3:
                        read, write, _ = streams
                    else:
                        read, write = streams
                    async with session_cls(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool(tool_name, arguments)
                        return result
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"Flow MCP call '{tool_name}' failed: {e}")

    async def list_issue_attachments(self, identifier: str) -> list[dict]:
        """List attachments for a Flow issue by its identifier (e.g. XN3RJ-75756).

        Flow MCP doesn't have a dedicated list_attachments tool — attachments
        are returned as part of list_issues results. This method calls
        list_issues with the identifier and extracts the attachments array
        from the issue whose identifier matches exactly.

        Returns the raw attachment list from Flow. Does NOT filter —
        use ``list_issue_attachments_excluding_uri_list`` for filtered results.

        Raises:
            RuntimeError: on connection failure, MCP error, or if the
            requested identifier is not found in the results (defect path,
            not "attachments missing").
        """
        result = await self._call_tool("list_issues", {"query": identifier, "limit": 5})
        issues = self._parse_issues_result(result)
        if not issues:
            raise RuntimeError(f"Flow 未找到需求 {identifier}")
        # Find the exact identifier match (list_issues may do fuzzy query)
        for issue in issues:
            if issue.get("identifier") == identifier:
                return issue.get("attachments", []) or []
        # No exact match — fuzzy hit returned a different issue
        found_ids = [i.get("identifier", "?") for i in issues]
        raise RuntimeError(
            f"Flow 未找到需求 {identifier}（模糊查询返回: {found_ids}）"
        )

    async def list_issue_attachments_excluding_uri_list(self, identifier: str) -> list[dict]:
        """List attachments, excluding text/uri-list (external links).

        E4 uses this to check platform_attachment deliverables —
        text/uri-list entries are external links, not uploaded files.
        """
        all_attachments = await self.list_issue_attachments(identifier)
        return [
            att for att in all_attachments
            if att.get("contentType") != "text/uri-list"
        ]

    @staticmethod
    def _parse_issues_result(result: Any) -> list[dict]:
        """Parse MCP call_tool result into a list of issue dicts.

        Raises RuntimeError on unexpected structure — never returns [].
        Only Flow returning an empty list counts as "no issues".
        """
        if result is None:
            raise RuntimeError("Flow 返回 None，无法解析 issues")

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

        # Try content blocks (standard MCP result format)
        if hasattr(result, "content") and result.content:
            for block in result.content:
                text = getattr(block, "text", None) or (block if isinstance(block, str) else None)
                if text:
                    try:
                        data = json.loads(text)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(data, dict):
                        # Real Flow format: {"items": [...], "nextCursor": ...}
                        if "items" in data and isinstance(data["items"], list):
                            return data["items"]
                        # Legacy format: {"issues": [...]}
                        if "issues" in data and isinstance(data["issues"], list):
                            return data["issues"]
                    if isinstance(data, list):
                        return data
                    # Parsed JSON but unexpected structure
                    raise RuntimeError(
                        f"Flow 返回结构无法解析: 顶层键={list(data.keys()) if isinstance(data, dict) else type(data).__name__}"
                    )

        # Try structuredContent (some MCP servers)
        if hasattr(result, "structuredContent") and result.structuredContent:
            data = result.structuredContent
            if isinstance(data, dict):
                if "items" in data and isinstance(data["items"], list):
                    return data["items"]
                if "issues" in data and isinstance(data["issues"], list):
                    return data["issues"]
            raise RuntimeError(
                f"Flow structuredContent 无法解析: 键={list(data.keys()) if isinstance(data, dict) else type(data).__name__}"
            )

        raise RuntimeError("Flow 返回无 content 且无 structuredContent，无法解析")

    @staticmethod
    def _parse_attachments_result(result: Any) -> list[dict]:
        """Parse MCP call_tool result into a list of attachment dicts.

        Raises RuntimeError on unexpected structure — never returns [].
        Only Flow returning an empty list counts as "no attachments".
        """
        if result is None:
            raise RuntimeError("Flow 返回 None，无法解析 attachments")

        if hasattr(result, "content") and result.content:
            for block in result.content:
                text = getattr(block, "text", None) or (block if isinstance(block, str) else None)
                if text:
                    try:
                        data = json.loads(text)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(data, dict):
                        if "attachments" in data and isinstance(data["attachments"], list):
                            return data["attachments"]
                        if "items" in data and isinstance(data["items"], list):
                            return data["items"]
                    if isinstance(data, list):
                        return data
                    raise RuntimeError(
                        f"Flow attachments 返回结构无法解析: 顶层键={list(data.keys()) if isinstance(data, dict) else type(data).__name__}"
                    )

        if hasattr(result, "structuredContent") and result.structuredContent:
            data = result.structuredContent
            if isinstance(data, dict):
                if "attachments" in data and isinstance(data["attachments"], list):
                    return data["attachments"]
                if "items" in data and isinstance(data["items"], list):
                    return data["items"]
            raise RuntimeError(
                f"Flow attachments structuredContent 无法解析: 键={list(data.keys()) if isinstance(data, dict) else type(data).__name__}"
            )

        raise RuntimeError("Flow attachments 返回无 content 且无 structuredContent，无法解析")
