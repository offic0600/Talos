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
        list_issues with the identifier and extracts the attachments array.

        Returns the raw attachment list from Flow. Does NOT filter —
        use ``list_issue_attachments_excluding_uri_list`` for filtered results.

        Raises:
            RuntimeError: on connection failure or MCP error.
        """
        # Flow's list_issues takes a 'query' parameter; we search by identifier
        result = await self._call_tool("list_issues", {"query": identifier, "limit": 1})
        issues = self._parse_issues_result(result)
        if not issues:
            return []
        issue = issues[0]
        return issue.get("attachments", []) or []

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
        """Parse MCP call_tool result into a list of issue dicts."""
        if result is None:
            return []

        if hasattr(result, "content") and result.content:
            for block in result.content:
                text = getattr(block, "text", None) or (block if isinstance(block, str) else None)
                if text:
                    try:
                        data = json.loads(text)
                        if isinstance(data, dict) and "issues" in data:
                            return data["issues"]
                        if isinstance(data, list):
                            return data
                    except (json.JSONDecodeError, TypeError):
                        continue

        if hasattr(result, "structuredContent") and result.structuredContent:
            data = result.structuredContent
            if isinstance(data, dict) and "issues" in data:
                return data["issues"]

        return []

    @staticmethod
    def _parse_attachments_result(result: Any) -> list[dict]:
        """Parse MCP call_tool result into a list of attachment dicts.

        MCP results come as content blocks with text fields containing JSON.
        """
        if result is None:
            return []

        # Try to extract JSON from content blocks
        if hasattr(result, "content") and result.content:
            for block in result.content:
                text = getattr(block, "text", None) or (block if isinstance(block, str) else None)
                if text:
                    try:
                        data = json.loads(text)
                        if isinstance(data, dict) and "attachments" in data:
                            return data["attachments"]
                        if isinstance(data, list):
                            return data
                    except (json.JSONDecodeError, TypeError):
                        continue

        # Some MCP servers return structuredContent
        if hasattr(result, "structuredContent") and result.structuredContent:
            data = result.structuredContent
            if isinstance(data, dict) and "attachments" in data:
                return data["attachments"]

        return []
