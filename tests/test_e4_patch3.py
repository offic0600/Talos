"""Tests for E4 FlowClient patch 3: identifier filter, strict parsing, title matching.

Patch 3 changes:
1. list_issue_attachments: only return attachments from the issue whose
   identifier == requested; no match → RuntimeError("Flow 未找到需求 <号>")
2. _parse_issues_result / _parse_attachments_result: raise RuntimeError on
   unexpected structure instead of returning []
3. Attachment matching: filename matches title OR filename field; title can differ
   from filename. Fuzzy identifier hit on a different issue → RuntimeError.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from talos.flow.client import FlowClient


def _make_list_issues_result(items: list[dict]):
    """Build a fake MCP call_tool result with items JSON (real Flow format)."""
    fake = MagicMock()
    fake.content = [MagicMock(text=json.dumps({"items": items, "nextCursor": None}))]
    fake.structuredContent = None
    return fake


class TestIdentifierFilter:
    """Patch 3.1: only return attachments from the exact identifier match."""

    def test_exact_identifier_match_returns_attachments(self):
        """Attachments from the exact identifier are returned."""
        client = FlowClient(server_url="https://x/mcp")
        items = [
            {"identifier": "XN3RJ-75756", "attachments": [
                {"title": "report.pdf", "contentType": "application/pdf"}
            ]}
        ]
        with patch.object(client, "_call_tool", new=AsyncMock(
            return_value=_make_list_issues_result(items)
        )):
            atts = asyncio.run(client.list_issue_attachments("XN3RJ-75756"))
        assert len(atts) == 1
        assert atts[0]["title"] == "report.pdf"

    def test_fuzzy_identifier_hit_different_issue_raises(self):
        """If list_issues returns a different identifier, raise RuntimeError."""
        client = FlowClient(server_url="https://x/mcp")
        items = [
            {"identifier": "XN3RJ-75757", "attachments": [
                {"title": "other.pdf", "contentType": "application/pdf"}
            ]}
        ]
        with patch.object(client, "_call_tool", new=AsyncMock(
            return_value=_make_list_issues_result(items)
        )):
            with pytest.raises(RuntimeError, match="Flow 未找到需求 XN3RJ-75756"):
                asyncio.run(client.list_issue_attachments("XN3RJ-75756"))

    def test_empty_items_raises_not_found(self):
        """If list_issues returns empty items, raise RuntimeError (defect path)."""
        client = FlowClient(server_url="https://x/mcp")
        with patch.object(client, "_call_tool", new=AsyncMock(
            return_value=_make_list_issues_result([])
        )):
            with pytest.raises(RuntimeError, match="Flow 未找到需求 XN3RJ-99999"):
                asyncio.run(client.list_issue_attachments("XN3RJ-99999"))


class TestStrictParsing:
    """Patch 3.2: _parse_issues_result raises on unexpected structure."""

    def test_parse_issues_unexpected_structure_raises(self):
        """_parse_issues_result raises RuntimeError on unexpected JSON structure."""
        fake = MagicMock()
        fake.content = [MagicMock(text=json.dumps({"unexpected": "data"}))]
        fake.structuredContent = None
        with pytest.raises(RuntimeError, match="无法解析"):
            FlowClient._parse_issues_result(fake)

    def test_parse_issues_valid_items_key(self):
        """_parse_issues_result handles 'items' key (real Flow format)."""
        items = [{"identifier": "X1", "attachments": []}]
        fake = MagicMock()
        fake.content = [MagicMock(text=json.dumps({"items": items, "nextCursor": None}))]
        fake.structuredContent = None
        result = FlowClient._parse_issues_result(fake)
        assert len(result) == 1
        assert result[0]["identifier"] == "X1"

    def test_parse_issues_valid_issues_key(self):
        """_parse_issues_result still handles 'issues' key (backward compat)."""
        issues = [{"identifier": "X1", "attachments": []}]
        fake = MagicMock()
        fake.content = [MagicMock(text=json.dumps({"issues": issues}))]
        fake.structuredContent = None
        result = FlowClient._parse_issues_result(fake)
        assert len(result) == 1

    def test_parse_issues_none_result_raises(self):
        """_parse_issues_result raises on None."""
        with pytest.raises(RuntimeError, match="无法解析"):
            FlowClient._parse_issues_result(None)


class TestTitleMatching:
    """E4 matching: title must equal declared filename (ZhaoC decision).

    Previously matched by title OR filename field, but Flow attachments
    don't have a filename field — only {id, title, url}. Now matches
    by title only.
    """

    def test_match_by_title_equal_to_declared_filename(self, tmp_path):
        """Attachment with title == declared filename matches."""
        from talos.executor.adjudicate import check_deliverables
        from talos.executor.declarations import DeliverableSpec

        decl = MagicMock()
        decl.deliverables = [DeliverableSpec(kind="platform_attachment", path="spec.md")]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path
        (tmp_path / "spec.md").write_text("content")

        # Attachment title is "spec.md" — matches
        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            return_value=[{"title": "spec.md", "url": "/uploads/spec.md"}]
        )
        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, _ = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )
        assert not problems, "title == declared filename should not produce problems"

    def test_no_match_when_title_differs_from_filename(self, tmp_path):
        """Attachment with title != declared filename does NOT match (even if
        a filename field exists that would match)."""
        from talos.executor.adjudicate import check_deliverables
        from talos.executor.declarations import DeliverableSpec

        decl = MagicMock()
        decl.deliverables = [DeliverableSpec(kind="platform_attachment", path="spec.md")]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path
        (tmp_path / "spec.md").write_text("content")

        # Attachment title is "规格说明.md" — does NOT match "spec.md"
        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            return_value=[{"title": "规格说明.md", "filename": "spec.md",
                           "contentType": "text/markdown"}]
        )
        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, _ = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )
        assert any("未找到" in p for p in problems), (
            "title != declared filename should produce a problem"
        )

    def test_match_by_title_when_no_filename_field(self, tmp_path):
        """Attachment with only title field matching declared filename still matches."""
        from talos.executor.adjudicate import check_deliverables
        from talos.executor.declarations import DeliverableSpec

        decl = MagicMock()
        decl.deliverables = [DeliverableSpec(kind="platform_attachment", path="report.pdf")]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path
        (tmp_path / "report.pdf").write_text("content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            return_value=[{"title": "report.pdf", "contentType": "application/pdf"}]
        )
        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, _ = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )
        assert not problems, "title match should not produce problems"

    def test_no_match_when_neither_title_nor_filename(self, tmp_path):
        """Neither title nor filename matching → problem."""
        from talos.executor.adjudicate import check_deliverables
        from talos.executor.declarations import DeliverableSpec

        decl = MagicMock()
        decl.deliverables = [DeliverableSpec(kind="platform_attachment", path="report.pdf")]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path
        (tmp_path / "report.pdf").write_text("content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            return_value=[{"title": "other.txt", "filename": "other.txt",
                           "contentType": "text/plain"}]
        )
        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, _ = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )
        assert any("未找到" in p for p in problems), "no match should produce a problem"
