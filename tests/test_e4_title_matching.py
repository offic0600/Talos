"""Test E4 adjudicator platform_attachment matching by title only.

Uses the real Flow attachment structure from XN3RJ-90475:
  attachments have only {id, title, url} — no filename field.
"""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from talos.executor.adjudicate import check_deliverables
from talos.executor.declarations import Declaration, DeliverableSpec
from talos.executor.collect import CollectedBundle


# Real Flow attachment structure from XN3RJ-90475
REAL_ATTACHMENTS = [
    {"id": "attachment_1793092410518181693", "title": "talos-pilot CHANGELOG", "url": "/uploads/asset_4abe9c45191b0bf3f7a144b94907d6a4.md"},
    {"id": "attachment_1793092703573755723", "title": "talos-pilot CHANGELOG", "url": "/uploads/mcp_1793092703520098189_spec.md"},
]


def _make_decl():
    return Declaration(
        skills=["talos-doc-demo"],
        deliverables=[DeliverableSpec(kind="platform_attachment", path="/work/docs/spec.md")],
    )


def _make_bundle(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs" / "spec.md").write_bytes(b"x" * 200)
    return CollectedBundle(
        task_id="t_test",
        run_id=1,
        tdir=tmp_path,
        workspace_path=workspace,
    )


class TestE4TitleOnlyMatching:
    """E4 must match by title only, not filename."""

    def test_title_not_matching(self, tmp_path, monkeypatch):
        """title='talos-pilot CHANGELOG' should NOT match 'spec.md'."""
        monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)

        with patch("talos.executor.adjudicate.FlowClient") as MockClient:
            mock_instance = MagicMock()
            mock_instance.list_issue_attachments_excluding_uri_list = AsyncMock(return_value=REAL_ATTACHMENTS)
            MockClient.return_value = mock_instance

            problems, defects, artifacts = check_deliverables(decl, bundle, platform_id="XN3RJ-90475")

        assert len(problems) == 1
        assert "spec.md" in problems[0]
        assert "[裁决器]" in problems[0]
        # Must list actual titles for debugging
        assert "talos-pilot CHANGELOG" in problems[0]
        assert len(defects) == 0
        assert len(artifacts) == 0

    def test_title_matching(self, tmp_path, monkeypatch):
        """title='spec.md' should match 'spec.md'."""
        monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)

        matching_attachments = [
            {"id": "attachment_new", "title": "spec.md", "url": "/uploads/mcp_new_spec.md"},
        ]

        with patch("talos.executor.adjudicate.FlowClient") as MockClient:
            mock_instance = MagicMock()
            mock_instance.list_issue_attachments_excluding_uri_list = AsyncMock(return_value=matching_attachments)
            MockClient.return_value = mock_instance

            problems, defects, artifacts = check_deliverables(decl, bundle, platform_id="XN3RJ-90475")

        assert len(problems) == 0
        assert len(defects) == 0
        assert len(artifacts) == 1
        assert artifacts[0]["name"] == "spec.md"
        assert artifacts[0]["title"] == "spec.md"
        assert artifacts[0]["id"] == "attachment_new"

    def test_no_filename_field_checked(self, tmp_path, monkeypatch):
        """Even if attachment has no filename field, matching by title works."""
        monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
        decl = _make_decl()
        bundle = _make_bundle(tmp_path)

        # Attachments with only title (no filename key at all)
        attachments_no_filename = [
            {"id": "att1", "title": "spec.md", "url": "/uploads/spec.md"},
        ]

        with patch("talos.executor.adjudicate.FlowClient") as MockClient:
            mock_instance = MagicMock()
            mock_instance.list_issue_attachments_excluding_uri_list = AsyncMock(return_value=attachments_no_filename)
            MockClient.return_value = mock_instance

            problems, defects, artifacts = check_deliverables(decl, bundle, platform_id="XN3RJ-90475")

        assert len(problems) == 0
        assert len(artifacts) == 1
