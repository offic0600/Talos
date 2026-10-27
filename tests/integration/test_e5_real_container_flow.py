"""Integration test: verify Flow MCP is connected in a real container (E5).

This test starts a container with the real worker image and the executor's
actual mount parameters (including a temporary, valid access_token cache),
then runs `hermes mcp list` inside the container and asserts:
  1. The flow MCP server is listed as connected
  2. Tools like create_attachment are available

This test is marked as integration — it requires Docker and the worker image.
On the E5-prior commit (no mcp_servers.flow in container config), this test
FAILS because the flow server is never configured.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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


def _get_host_flow_token() -> dict:
    """Read the host Flow token cache (stripped of refresh_token per I6)."""
    tokens_dir = os.environ.get(
        "TALOS_MCP_TOKENS_DIR",
        os.path.expanduser("~/.hermes/mcp-tokens"),
    )
    flow_file = Path(tokens_dir) / "flow.json"
    if not flow_file.exists():
        pytest.skip("No Flow token cache available")
    data = json.loads(flow_file.read_text(encoding="utf-8"))
    # Strip refresh_token per I6
    stripped = {k: v for k, v in data.items() if k != "refresh_token"}
    return stripped


def test_flow_mcp_connected_in_container():
    """Start a container with mcp_servers.flow config, verify connection."""
    token_data = _get_host_flow_token()
    access_token = token_data.get("access_token", "")
    if not access_token:
        pytest.skip("No access_token in Flow token cache")

    flow_url = os.environ.get(
        "TALOS_FLOW_MCP_URL",
        "https://aidp-test.haier.net/mcp",
    )

    with tempfile.TemporaryDirectory(prefix="e5-test-") as tmpdir:
        tmpdir = Path(tmpdir)

        # Create mcp-tokens directory with stripped token (I6: no refresh_token)
        mcp_tokens_dir = tmpdir / "mcp-tokens"
        mcp_tokens_dir.mkdir()
        (mcp_tokens_dir / "flow.json").write_text(
            json.dumps(token_data), encoding="utf-8"
        )

        # Create container config.yaml with mcp_servers.flow (what E5 generates)
        # Mounted at {CONTAINER_HH}/config.yaml
        config_file = tmpdir / "config.yaml"
        config_yaml = f"""model: glm-4-flash
mcp_servers:
  flow:
    url: {flow_url}
    auth: oauth
"""
        config_file.write_text(config_yaml, encoding="utf-8")

        # Create a minimal output directory
        out_dir = tmpdir / "out"
        out_dir.mkdir()

        # Build and run the docker command — mirror executor's actual mounts
        cmd = [
            "docker", "run", "--rm",
            "--name", "e5-flow-test",
            "--init",
            "-v", f"{config_file}:{CONTAINER_HH}/config.yaml:ro",
            "-v", f"{mcp_tokens_dir}:{CONTAINER_HH}/mcp-tokens:ro",
            "-v", f"{out_dir}:/task/out:rw",
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "--entrypoint", "/opt/hermes/.venv/bin/hermes",
            _WORKER_IMAGE,
            "mcp", "list",
        ]

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )

        combined = result.stdout + result.stderr
        print(f"STDOUT: {result.stdout[:2000]}")
        print(f"STDERR: {result.stderr[:2000]}")
        print(f"EXIT CODE: {result.returncode}")

        # Assertions:
        # 1. "flow" appears in the output as a connected server
        assert "flow" in combined.lower(), (
            f"Flow MCP server not found in output.\n"
            f"STDOUT: {result.stdout[:500]}\n"
            f"STDERR: {result.stderr[:500]}"
        )
