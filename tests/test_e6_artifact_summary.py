"""Tests for E6: verified artifacts appended to complete_task summary.

E6: pass AND degraded paths both append artifact list to summary.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from talos.executor.adjudicate import Verdict
from talos.executor.finalize import finalize


class TestE6ArtifactSummary:
    """E6: complete_task summary includes verified artifacts."""

    def test_pass_summary_has_artifact_list(self):
        """Pass verdict: summary passed to complete_task includes artifact list."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            summary="Task completed",
            artifacts=[
                {"kind": "git_branch", "repo": "https://git.example.com/x/y",
                 "branch": "talos/t1", "sha": "abc123"},
            ],
        )
        with patch("hermes_cli.kanban_db.complete_task", return_value=True) as mock_complete, \
             patch("hermes_cli.kanban_db.add_comment"), \
             patch("talos.executor.finalize._create_subtasks"):
            finalize(conn, "t_test01", 1, verdict)

        summary_arg = mock_complete.call_args.kwargs.get("summary", "")
        assert "已验证制品" in summary_arg, \
            "pass summary should contain '已验证制品'"
        assert "分支:" in summary_arg or "talos/t1" in summary_arg, \
            "pass summary should contain branch link"

    def test_degraded_summary_has_artifact_list(self):
        """Degraded verdict: summary passed to complete_task includes artifact list."""
        conn = MagicMock()
        verdict = Verdict(
            status="degraded",
            summary="Task completed with warnings",
            defects=["minor issue"],
            artifacts=[
                {"kind": "git_branch", "repo": "https://git.example.com/x/y",
                 "branch": "talos/t2", "sha": "def456"},
            ],
        )
        with patch("hermes_cli.kanban_db.complete_task", return_value=True) as mock_complete, \
             patch("hermes_cli.kanban_db.add_comment"), \
             patch("talos.executor.finalize._create_subtasks"):
            finalize(conn, "t_test02", 1, verdict)

        summary_arg = mock_complete.call_args.kwargs.get("summary", "")
        assert "已验证制品" in summary_arg, \
            "degraded summary should contain '已验证制品'"
        assert "分支:" in summary_arg or "talos/t2" in summary_arg, \
            "degraded summary should contain branch link"

    def test_pass_no_artifacts_no_append(self):
        """Pass verdict with no artifacts: summary unchanged (no '已验证制品')."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            summary="Simple task",
            artifacts=[],
        )
        with patch("hermes_cli.kanban_db.complete_task", return_value=True) as mock_complete, \
             patch("hermes_cli.kanban_db.add_comment"), \
             patch("talos.executor.finalize._create_subtasks"):
            finalize(conn, "t_test03", 1, verdict)

        summary_arg = mock_complete.call_args.kwargs.get("summary", "")
        assert "已验证制品" not in summary_arg, \
            "pass with no artifacts should not append '已验证制品'"
