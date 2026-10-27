"""Test: writeback_delivered lists actual artifacts, not "无制品".

_check_delivered must read verdict.json from the archive directory and pass
artifacts to writeback_delivered. writeback_delivered must:
- For git_branch: list branch link + pipeline link
- For platform_attachment / file: list attachment name
- If no artifacts found: log error, don't write comment, return False

Uses real verdict data from A (code task) and B (doc task).
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip("TALOS_TEST_DB not set", allow_module_level=True)

TALOS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))

from talos.scheduler.writeback import writeback_delivered


def test_writeback_delivered_lists_git_branch():
    """Code task: artifacts has git_branch → comment lists branch link."""
    client = MagicMock()
    client.save_comment_sync = MagicMock()
    client.save_issue_labels_sync = MagicMock()

    artifacts = [
        {
            "kind": "git_branch",
            "repo": "https://hgit.haier.net/S05190/talos-pilot",
            "branch": "talos/t_b11c0d2c",
            "sha": "5de8f0fbb4c2f6e7c7ad908ea598928964666448",
        }
    ]

    with patch("talos.scheduler.writeback.has_writeback_marker", return_value=False):
        with patch("talos.scheduler.writeback._record_pending_writeback"):
            with patch("talos.scheduler.writeback._record_writeback"):
                with patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False):
                    result = writeback_delivered(
                        client, "XN3RJ-75754", "t_b11c0d2c", artifacts
                    )

    assert result is True
    # Check the comment body
    call_args = client.save_comment_sync.call_args
    body = call_args[0][1] if call_args[0] else call_args[1].get("body", "")
    assert "无制品" not in body, f"Comment should not say '无制品': {body}"
    assert "talos/t_b11c0d2c" in body, f"Comment should mention branch: {body}"
    assert "hgit.haier.net" in body, f"Comment should mention repo: {body}"


def test_writeback_delivered_lists_attachment_name():
    """Doc task: artifacts has file/attachment → comment lists attachment name."""
    client = MagicMock()
    client.save_comment_sync = MagicMock()
    client.save_issue_labels_sync = MagicMock()

    # B's self_reported_artifacts includes file path, comments mention attachment name
    artifacts = [
        {
            "kind": "file",
            "path": "/work/docs/spec.md",
            "title": "README 使用说明（talos-pilot）",
        }
    ]

    with patch("talos.scheduler.writeback.has_writeback_marker", return_value=False):
        with patch("talos.scheduler.writeback._record_pending_writeback"):
            with patch("talos.scheduler.writeback._record_writeback"):
                with patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False):
                    result = writeback_delivered(
                        client, "XN3RJ-75756", "t_27af2ff9", artifacts
                    )

    assert result is True
    call_args = client.save_comment_sync.call_args
    body = call_args[0][1] if call_args[0] else call_args[1].get("body", "")
    assert "无制品" not in body, f"Comment should not say '无制品': {body}"
    assert "README" in body or "spec.md" in body, (
        f"Comment should mention attachment name: {body}"
    )


def test_writeback_delivered_no_artifacts_does_not_write_comment():
    """No artifacts found → log error, don't write comment, return False."""
    client = MagicMock()
    client.save_comment_sync = MagicMock()

    with patch("talos.scheduler.writeback.has_writeback_marker", return_value=False):
        with patch("talos.scheduler.writeback._record_pending_writeback"):
            with patch("talos.scheduler.writeback._record_writeback"):
                with patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False):
                    with patch("talos.scheduler.writeback.log_event") as mock_log:
                        result = writeback_delivered(
                            client, "XN3RJ-75754", "t_test", []
                        )

    assert result is False, (
        "writeback_delivered should return False when no artifacts found"
    )
    # Should NOT have written a comment to Flow
    client.save_comment_sync.assert_not_called()
    # Should have logged an error
    error_calls = [c for c in mock_log.call_args_list if c[0][0] == "error"]
    assert len(error_calls) > 0, "Should log error when no artifacts found"
