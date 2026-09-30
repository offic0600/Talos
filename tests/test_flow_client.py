"""Tests for talos.flow.client — Flow MCP read-only client.

Fake MCP server via mock _call_tool; no real network calls.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from talos.flow.client import FlowClient


class TestFlowClientInit:
    """FlowClient construction."""

    def test_construct_with_server_url(self):
        """FlowClient can be constructed with a server URL."""
        client = FlowClient(server_url="https://aidp-test.haier.net/mcp")
        assert client.server_url == "https://aidp-test.haier.net/mcp"

    def test_default_server_url_from_env(self):
        """FlowClient reads TALOS_FLOW_URL from env if no URL given."""
        import os
        old = os.environ.get("TALOS_FLOW_URL")
        os.environ["TALOS_FLOW_URL"] = "https://example.com/mcp"
        try:
            client = FlowClient()
            assert client.server_url == "https://example.com/mcp"
        finally:
            if old is not None:
                os.environ["TALOS_FLOW_URL"] = old
            else:
                os.environ.pop("TALOS_FLOW_URL", None)


def _make_issues_result(issues):
    """Build a fake MCP call_tool result with items JSON (real Flow format)."""
    fake_result = MagicMock()
    fake_result.content = [MagicMock(text=json.dumps({"items": issues, "nextCursor": None}))]
    fake_result.structuredContent = None
    return fake_result


class TestListIssueAttachments:
    """FlowClient.list_issue_attachments(identifier)."""

    def test_returns_attachment_list(self):
        """list_issue_attachments returns a list of attachment dicts."""
        client = FlowClient(server_url="https://example.com/mcp")

        fake_attachments = [
            {"id": "link_1", "title": "report.pdf",
             "contentType": "application/pdf", "url": "https://x/file1", "size": 1024},
            {"id": "link_2", "title": "external-link",
             "contentType": "text/uri-list", "url": "https://x/link", "size": 0},
        ]
        fake_issues = [{"identifier": "XN3RJ-75756", "attachments": fake_attachments}]
        fake_result = _make_issues_result(fake_issues)

        with patch.object(client, "_call_tool", new=AsyncMock(return_value=fake_result)):
            attachments = asyncio.run(client.list_issue_attachments("XN3RJ-75756"))

        assert isinstance(attachments, list)
        assert len(attachments) == 2
        assert attachments[0]["title"] == "report.pdf"
        assert attachments[1]["contentType"] == "text/uri-list"

    def test_raises_on_mcp_error(self):
        """list_issue_attachments raises RuntimeError when MCP call fails."""
        client = FlowClient(server_url="https://example.com/mcp")

        with patch.object(client, "_call_tool", new=AsyncMock(side_effect=RuntimeError("connection refused"))):
            with pytest.raises(RuntimeError, match="connection refused"):
                asyncio.run(client.list_issue_attachments("XN3RJ-75756"))

    def test_returns_empty_list_when_no_attachments(self):
        """Returns empty list when issue has no attachments."""
        client = FlowClient(server_url="https://example.com/mcp")

        fake_issues = [{"identifier": "XN3RJ-99999", "attachments": []}]
        fake_result = _make_issues_result(fake_issues)

        with patch.object(client, "_call_tool", new=AsyncMock(return_value=fake_result)):
            attachments = asyncio.run(client.list_issue_attachments("XN3RJ-99999"))

        assert attachments == []

    def test_raises_when_issue_not_found(self):
        """Raises RuntimeError when issue doesn't exist (defect, not 'no attachments')."""
        client = FlowClient(server_url="https://example.com/mcp")

        fake_result = _make_issues_result([])

        with patch.object(client, "_call_tool", new=AsyncMock(return_value=fake_result)):
            with pytest.raises(RuntimeError, match="Flow 未找到需求 XN3RJ-99999"):
                asyncio.run(client.list_issue_attachments("XN3RJ-99999"))


class TestExcludeUriList:
    """list_issue_attachments_excluding_uri_list helper."""

    def test_excludes_text_uri_list(self):
        """Helper excludes text/uri-list entries."""
        client = FlowClient(server_url="https://example.com/mcp")

        all_attachments = [
            {"title": "doc.pdf", "contentType": "application/pdf"},
            {"title": "link.txt", "contentType": "text/uri-list"},
            {"title": "img.png", "contentType": "image/png"},
        ]
        fake_issues = [{"identifier": "XN3RJ-75756", "attachments": all_attachments}]
        fake_result = _make_issues_result(fake_issues)

        with patch.object(client, "_call_tool", new=AsyncMock(return_value=fake_result)):
            filtered = asyncio.run(
                client.list_issue_attachments_excluding_uri_list("XN3RJ-75756")
            )

        assert len(filtered) == 2
        titles = [a["title"] for a in filtered]
        assert "link.txt" not in titles
        assert "doc.pdf" in titles
        assert "img.png" in titles
