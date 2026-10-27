"""Test that mcp-tokens is mounted rw (not ro) in the container.

Production containers need rw access because the MCP client writes .flow.meta
and other cache files at runtime.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from talos.executor.spawn import _build_mounts
from talos.executor.declarations import Declaration


def test_mcp_tokens_mounted_rw(tmp_path):
    """mcp-tokens must be mounted :rw, not :ro."""
    tdir = tmp_path / "tasks" / "t_test" / "1"
    tdir.mkdir(parents=True)

    # Create creds/mcp-tokens directory
    creds_dir = tdir / "creds"
    creds_dir.mkdir()
    (creds_dir / "mcp-tokens").mkdir()
    (creds_dir / "mcp-tokens" / "flow.json").write_text(
        json.dumps({"access_token": "test", "expires_at": 9999999999})
    )

    # Minimal task mock
    task = MagicMock()
    task.body = "---talos---\nplatform_id: XN3RJ-TEST\n---end---"
    task.id = "t_test"

    decl = Declaration(skills=["talos-doc-demo"])
    creds = {}

    mounts = _build_mounts(task, decl, tdir, creds)

    # Find the mcp-tokens mount
    mcp_mounts = [m for m in mounts if "mcp-tokens" in m]
    assert len(mcp_mounts) == 1, f"Expected 1 mcp-tokens mount, got {mcp_mounts}"
    assert ":rw" in mcp_mounts[0], (
        f"mcp-tokens must be mounted :rw (not :ro). Got: {mcp_mounts[0]}"
    )
    assert ":ro" not in mcp_mounts[0], (
        f"mcp-tokens must NOT be mounted :ro. Got: {mcp_mounts[0]}"
    )
