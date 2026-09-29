"""Tests for E4: platform_attachment deliverable adjudication via FlowClient.

E4: 经 FlowClient 只读查需求 attachments，排除 text/uri-list，
按声明的文件名匹配；未找到 → problem（unmet）；
Flow 不可达 → defect（外部依赖只告警原则）。
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock, AsyncMock
from pathlib import Path

from talos.executor.adjudicate import check_deliverables
from talos.executor.declarations import DeliverableSpec as Deliverable


def _make_decl():
    decl = MagicMock()
    decl.deliverables = [Deliverable(kind="platform_attachment", path="report.pdf")]
    return decl


def _make_bundle(tmp_path):
    bundle = MagicMock()
    bundle.result_json = None
    bundle.workspace_path = tmp_path
    bundle.tdir = tmp_path
    return bundle


class TestPlatformAttachmentAdjudication:
    """E4: platform_attachment checked via FlowClient."""

    def test_flow_unreachable_returns_defect_not_problem(self, tmp_path):
        """When Flow MCP is unreachable, return a defect (not a problem)."""
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)
        (tmp_path / "report.pdf").write_text("fake content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            side_effect=RuntimeError("Flow MCP unreachable")
        )

        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, verified = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )

        assert not any("不存在" in p for p in problems), \
            "Flow unreachable should not be a problem (unmet)"
        assert any("Flow" in d or "不可达" in d for d in defects), \
            "Flow unreachable should produce a defect"

    def test_attachment_found_in_flow(self, tmp_path):
        """When Flow MCP returns matching attachment, no problem."""
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)
        (tmp_path / "report.pdf").write_text("fake content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            return_value=[{"title": "report.pdf", "contentType": "application/pdf"}]
        )

        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, verified = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )

        assert not problems, "matching attachment should not produce problems"
        assert not defects, "Flow reachable with match should not produce defects"

    def test_attachment_not_found_in_flow(self, tmp_path):
        """When Flow MCP doesn't have the attachment, return a problem."""
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)
        (tmp_path / "report.pdf").write_text("fake content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(return_value=[])

        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, verified = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )

        assert any("未找到" in p for p in problems), \
            "missing attachment should produce a problem"

    def test_uri_list_excluded_from_matching(self, tmp_path):
        """text/uri-list attachments are excluded by FlowClient — empty result → problem."""
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)
        (tmp_path / "report.pdf").write_text("fake content")

        # FlowClient.list_issue_attachments_excluding_uri_list already filters
        # text/uri-list, so if only a uri-list exists, the filtered list is empty
        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(return_value=[])

        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, verified = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )

        assert any("未找到" in p for p in problems), \
            "text/uri-list should not count as a matching attachment"
