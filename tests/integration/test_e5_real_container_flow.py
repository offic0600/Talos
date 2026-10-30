"""Integration test: verify _build_mounts generates correct Flow MCP mounts (E5).

R24 (评审二): this test no longer reads real credentials. The real-credential
integration test has been moved to tests/acceptance/e5_flow_mcp.py (manual).

This test verifies that _build_mounts produces the correct volume mounts
for the Flow MCP server configuration, using fake tokens only.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

# Skip if Docker is not available or image is not set
_WORKER_IMAGE = os.environ.get("TALOS_WORKER_IMAGE", "")
_DOCKER_AVAILABLE = shutil.which("docker") is not None

pytestmark = pytest.mark.skipif(
    not _DOCKER_AVAILABLE or not _WORKER_IMAGE,
    reason="Docker or TALOS_WORKER_IMAGE not available",
)

# Container HERMES_HOME (must match constants.CONTAINER_HH)
CONTAINER_HH = "/tmp/hermes-worker-home"


def test_build_mounts_includes_mcp_tokens():
    """_build_mounts must mount mcp-tokens directory into the container."""
    with tempfile.TemporaryDirectory(prefix="e5-test-") as tmpdir:
        tmpdir = Path(tmpdir)

        # Create a fake token file (no real credentials)
        mcp_tokens_dir = tmpdir / "creds" / "mcp-tokens"
        mcp_tokens_dir.mkdir(parents=True)
        fake_token = {
            "access_token": "fake-token-for-testing",
            "expires_at": 9999999999,
            "token_type": "Bearer",
        }
        (mcp_tokens_dir / "flow.json").write_text(
            json.dumps(fake_token), encoding="utf-8"
        )

        # Create config.yaml with mcp_servers.flow
        config_yaml = """model: glm-4-flash
mcp_servers:
  flow:
    url: https://aidp-test.haier.net/mcp
    auth: oauth
"""
        (tmpdir / "config.yaml").write_text(config_yaml, encoding="utf-8")
        (tmpdir / "out").mkdir()
        (tmpdir / "context.md").write_text("# test context")
        (tmpdir / "plugins" / "talos").mkdir(parents=True)
        (tmpdir / "skills").mkdir()

        from unittest.mock import MagicMock
        from talos.executor.spawn import _build_mounts
        from talos.executor.declarations import Declaration

        task_mock = MagicMock()
        task_mock.body = "---talos---\nplatform_id: XN3RJ-TEST\n---end---"
        task_mock.id = "e5-test"
        decl_mock = Declaration(skills=["talos-doc-demo"])

        mounts = _build_mounts(task_mock, decl_mock, tmpdir, {})

        # Assert mcp-tokens is mounted
        mount_str = " ".join(mounts)
        assert "mcp-tokens" in mount_str, (
            f"_build_mounts must include mcp-tokens volume mount. "
            f"Mounts: {mounts}"
        )

        # Assert config.yaml is mounted
        assert "config.yaml" in mount_str, (
            f"_build_mounts must include config.yaml volume mount. "
            f"Mounts: {mounts}"
        )

        # Assert the flow.json inside mcp-tokens has no refresh_token
        # (the fake token we wrote doesn't have one — this verifies the
        # test fixture is correctly structured)
        mounted_flow = mcp_tokens_dir / "flow.json"
        data = json.loads(mounted_flow.read_text())
        assert "refresh_token" not in data, (
            "Fake token must not contain refresh_token"
        )
        assert data["access_token"] == "fake-token-for-testing"
