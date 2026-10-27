"""Tests for E4 v2: FlowClient integration, platform_id from binding block.

E4 v2 changes:
- _flow_list_embeddings removed; check_deliverables uses FlowClient
- platform_id from task binding block (E1 parse_binding_block)
- No platform_id + platform_attachment declared → I11 missing binding → problem
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock

from talos.executor.adjudicate import check_deliverables
from talos.executor.declarations import DeliverableSpec
from talos.executor.collect import CollectedBundle


class TestE4FlowClientIntegration:
    """E4 v2: uses FlowClient, platform_id from binding block."""

    def test_no_platform_id_with_platform_attachment_is_problem(self, tmp_path):
        """No platform_id + platform_attachment deliverable → I11 missing binding."""
        decl = MagicMock()
        decl.deliverables = [
            DeliverableSpec(kind="platform_attachment", path="report.pdf")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        (tmp_path / "report.pdf").write_text("content")

        # No platform_id passed
        problems, defects, _ = check_deliverables(decl, bundle, platform_id="")

        assert any("缺绑定" in p or "platform_id" in p for p in problems), \
            "missing platform_id with platform_attachment should be a problem (I11)"

    def test_uses_flow_client_when_platform_id_present(self, tmp_path):
        """When platform_id is present, FlowClient.list_issue_attachments is called."""
        decl = MagicMock()
        decl.deliverables = [
            DeliverableSpec(kind="platform_attachment", path="report.pdf")
        ]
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

        fake_client.list_issue_attachments_excluding_uri_list.assert_called_once_with(
            "XN3RJ-75756"
        )
        assert not problems, "matching attachment should not produce problems"
        assert not defects, "Flow reachable should not produce defects"

    def test_flow_client_unreachable_returns_defect(self, tmp_path):
        """FlowClient raises RuntimeError → defect (degraded)."""
        decl = MagicMock()
        decl.deliverables = [
            DeliverableSpec(kind="platform_attachment", path="report.pdf")
        ]
        bundle = MagicMock()
        bundle.result_json = None
        bundle.workspace_path = tmp_path
        bundle.tdir = tmp_path

        (tmp_path / "report.pdf").write_text("content")

        fake_client = MagicMock()
        fake_client.list_issue_attachments_excluding_uri_list = AsyncMock(
            side_effect=RuntimeError("connection refused")
        )

        with patch("talos.executor.adjudicate.FlowClient", return_value=fake_client):
            problems, defects, _ = check_deliverables(
                decl, bundle, platform_id="XN3RJ-75756"
            )

        assert not problems, "Flow unreachable should not be a problem"
        assert any("Flow" in d or "不可达" in d or "裁决器" in d for d in defects), \
            "Flow unreachable should produce a defect"
