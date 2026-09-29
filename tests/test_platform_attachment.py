"""Tests for E4: platform_attachment deliverable adjudication via Flow MCP.

E4: 经 Flow MCP 只读查需求 attachments，排除 text/uri-list，
按声明的文件名匹配；未找到 → problem（unmet）；
Flow 不可达 → defect（外部依赖只告警原则）。
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock, AsyncMock
from pathlib import Path

from talos.executor.adjudicate import check_deliverables, Verdict
from talos.executor.declarations import Declaration, DeliverableSpec as Deliverable
from talos.executor.collect import CollectedBundle


class TestPlatformAttachmentAdjudication:
    """E4: platform_attachment checked via Flow MCP."""

    def test_flow_unreachable_returns_defect_not_problem(self, tmp_path):
        """When Flow MCP is unreachable, return a defect (not a problem)."""
        # Build a minimal declaration with a platform_attachment deliverable
        decl = MagicMock()
        decl.deliverables = [
            Deliverable(kind="platform_attachment", path="report.pdf",
                        repo="", branch="")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        # Create the file locally so the local check passes
        (tmp_path / "report.pdf").write_text("fake content")

        # Mock Flow MCP to raise (unreachable)
        with patch("talos.executor.adjudicate._flow_list_attachments",
                   side_effect=RuntimeError("Flow MCP unreachable")):
            problems, defects, verified = check_deliverables(decl, bundle)

        # Should have a defect, not a problem
        assert not any("不存在" in p for p in problems), \
            "Flow unreachable should not be a problem (unmet)"
        assert any("Flow" in d or "不可达" in d or "flow" in d.lower() for d in defects), \
            "Flow unreachable should produce a defect"

    def test_attachment_found_in_flow(self, tmp_path):
        """When Flow MCP returns matching attachment, no problem."""
        decl = MagicMock()
        decl.deliverables = [
            Deliverable(kind="platform_attachment", path="report.pdf",
                        repo="", branch="")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        (tmp_path / "report.pdf").write_text("fake content")

        # Mock Flow MCP to return a matching attachment
        with patch("talos.executor.adjudicate._flow_list_attachments",
                   return_value=[
                       {"title": "report.pdf", "contentType": "application/pdf",
                        "url": "https://example.com/report.pdf"}
                   ]):
            problems, defects, verified = check_deliverables(decl, bundle)

        assert not problems, "matching attachment should not produce problems"
        assert not defects, "Flow reachable with match should not produce defects"

    def test_attachment_not_found_in_flow(self, tmp_path):
        """When Flow MCP doesn't have the attachment, return a problem."""
        decl = MagicMock()
        decl.deliverables = [
            Deliverable(kind="platform_attachment", path="report.pdf",
                        repo="", branch="")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        (tmp_path / "report.pdf").write_text("fake content")

        # Mock Flow MCP to return empty list
        with patch("talos.executor.adjudicate._flow_list_attachments",
                   return_value=[]):
            problems, defects, verified = check_deliverables(decl, bundle)

        assert any("未找到" in p or "不存在" in p or "Flow" in p for p in problems), \
            "missing attachment should produce a problem"

    def test_uri_list_excluded_from_matching(self, tmp_path):
        """text/uri-list attachments should be excluded from matching."""
        decl = MagicMock()
        decl.deliverables = [
            Deliverable(kind="platform_attachment", path="report.pdf",
                        repo="", branch="")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        (tmp_path / "report.pdf").write_text("fake content")

        # Mock Flow MCP to return only a text/uri-list attachment with matching title
        with patch("talos.executor.adjudicate._flow_list_attachments",
                   return_value=[
                       {"title": "report.pdf", "contentType": "text/uri-list",
                        "url": "https://example.com/link"}
                   ]):
            problems, defects, verified = check_deliverables(decl, bundle)

        assert any("未找到" in p or "不存在" in p or "Flow" in p for p in problems), \
            "text/uri-list should not count as a matching attachment"
