#!/usr/bin/env python3
"""Manual acceptance script: verify Flow MCP is connected in a real container (E5).

⚠️  使用真实凭据，只在验收时手动运行。不要通过 pytest 收集。

Usage:
    TALOS_WORKER_IMAGE=hermes-worker:<tag> \
    HERMES_AGENT_DIR=~/.hermes/hermes-agent \
    python3 tests/acceptance/e5_flow_mcp.py

This script:
  1. Reads the real ~/.hermes/mcp-tokens/flow.json
  2. Starts a container with the real worker image and executor mount params
  3. Runs `hermes mcp list` and `hermes mcp test flow` inside the container
  4. Asserts Flow MCP is connected and create_attachment tool is available

Moved from tests/integration/test_e5_real_container_flow.py per 评审二:
pytest tests must not use real credentials (AGENTS.md).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORKER_IMAGE = os.environ.get("TALOS_WORKER_IMAGE", "")
FLOW_URL = os.environ.get("TALOS_FLOW_MCP_URL", "https://aidp-test.haier.net/mcp")
CONTAINER_HH = "/tmp/hermes-worker-home"


def _get_host_flow_token() -> dict:
    """Read the host Flow token cache (stripped of refresh_token per I6)."""
    tokens_dir = os.environ.get(
        "TALOS_MCP_TOKENS_DIR",
        os.path.expanduser("~/.hermes/mcp-tokens"),
    )
    flow_file = Path(tokens_dir) / "flow.json"
    if not flow_file.exists():
        raise FileNotFoundError(f"Flow token cache not found: {flow_file}")
    data = json.loads(flow_file.read_text(encoding="utf-8"))
    stripped = {k: v for k, v in data.items() if k != "refresh_token"}
    return stripped


def _check_flow_token_validity():
    """Check that the Flow token is valid before running the test."""
    token_path = Path.home() / ".hermes" / "mcp-tokens" / "flow.json"
    if not token_path.exists():
        raise AssertionError(
            "No flow.json token cache — run 'hermes mcp login flow' first"
        )
    data = json.loads(token_path.read_text())
    expires_at = data.get("expires_at", 0)
    remaining = expires_at - time.time()
    has_access_token = bool(data.get("access_token"))

    if not has_access_token:
        raise AssertionError("Flow token has no access_token")
    if remaining <= 0:
        raise AssertionError(
            f"Flow token is expired (remaining={int(remaining)}s). "
            f"Run 'deploy/run-scheduler.sh --once' to refresh, then re-run."
        )
    if remaining < 600:
        raise AssertionError(
            f"Flow token has only {int(remaining)}s remaining (< 10 min). "
            f"Run 'deploy/run-scheduler.sh --once' to refresh, then re-run."
        )


def main():
    if not WORKER_IMAGE:
        print("ERROR: TALOS_WORKER_IMAGE not set", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("docker"):
        print("ERROR: docker not available", file=sys.stderr)
        sys.exit(1)

    # Ensure hermes-agent is importable
    hermes_dir = os.environ.get("HERMES_AGENT_DIR")
    if hermes_dir:
        sys.path.insert(0, str(Path(hermes_dir).resolve()))
    # Also ensure talos root is importable
    talos_root = Path(__file__).resolve().parent.parent.parent
    sys.path.insert(0, str(talos_root))

    _check_flow_token_validity()
    token_data = _get_host_flow_token()
    access_token = token_data.get("access_token", "")
    if not access_token:
        print("ERROR: No access_token in Flow token cache", file=sys.stderr)
        sys.exit(1)

    with tempfile.TemporaryDirectory(prefix="e5-test-") as tmpdir:
        tmpdir = Path(tmpdir)

        mcp_tokens_dir = tmpdir / "mcp-tokens"
        mcp_tokens_dir.mkdir()
        (mcp_tokens_dir / "flow.json").write_text(
            json.dumps(token_data), encoding="utf-8"
        )

        config_file = tmpdir / "config.yaml"
        config_yaml = f"""model: glm-4-flash
mcp_servers:
  flow:
    url: {FLOW_URL}
    auth: oauth
"""
        config_file.write_text(config_yaml, encoding="utf-8")

        out_dir = tmpdir / "out"
        out_dir.mkdir()

        from unittest.mock import MagicMock
        from talos.executor.spawn import _build_mounts
        from talos.executor.declarations import Declaration

        task_mock = MagicMock()
        task_mock.body = "---talos---\nplatform_id: XN3RJ-TEST\n---end---"
        task_mock.id = "e5-test"
        decl_mock = Declaration(skills=["talos-doc-demo"])

        test_tdir = tmpdir / "tdir"
        test_tdir.mkdir()
        (test_tdir / "creds").mkdir()
        shutil.copytree(mcp_tokens_dir, test_tdir / "creds" / "mcp-tokens")
        (test_tdir / "out").mkdir()
        (test_tdir / "context.md").write_text("# test context")
        managed_config = test_tdir / "config.yaml"
        managed_config.write_text(config_yaml, encoding="utf-8")
        (test_tdir / "plugins" / "talos").mkdir(parents=True)
        (test_tdir / "skills").mkdir()

        mounts = _build_mounts(task_mock, decl_mock, test_tdir, {})

        volume_args = []
        for m in mounts:
            volume_args.extend(["-v", m])

        list_cmd = [
            "docker", "run", "--rm",
            "--name", "e5-flow-list",
            "--init",
        ] + volume_args + [
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "--entrypoint", "/opt/hermes/.venv/bin/hermes",
            WORKER_IMAGE,
            "mcp", "list",
        ]

        test_cmd = [
            "docker", "run", "--rm",
            "--name", "e5-flow-test",
            "--init",
        ] + volume_args + [
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "--entrypoint", "/opt/hermes/.venv/bin/hermes",
            WORKER_IMAGE,
            "mcp", "test", "flow",
        ]

        # Step 1: list
        list_result = subprocess.run(
            list_cmd, capture_output=True, text=True, timeout=60,
        )
        list_output = (list_result.stdout + list_result.stderr).lower()
        print(f"LIST STDOUT: {list_result.stdout[:2000]}")
        print(f"LIST STDERR: {list_result.stderr[:2000]}")

        assert "flow" in list_output and "enabled" in list_output, (
            f"Flow MCP must be listed as 'enabled'.\n"
            f"STDOUT: {list_result.stdout[:500]}\n"
            f"STDERR: {list_result.stderr[:500]}"
        )

        # Step 2: test
        test_result = subprocess.run(
            test_cmd, capture_output=True, text=True, timeout=60,
        )
        combined = test_result.stdout + test_result.stderr
        print(f"TEST STDOUT: {test_result.stdout[:2000]}")
        print(f"TEST STDERR: {test_result.stderr[:2000]}")
        print(f"TEST EXIT CODE: {test_result.returncode}")

        assert "connected" in combined.lower(), (
            f"Flow MCP must show as 'Connected'.\n"
            f"STDOUT: {test_result.stdout[:500]}\n"
            f"STDERR: {test_result.stderr[:500]}"
        )

        assert "create_attachment" in combined.lower(), (
            f"create_attachment tool not found.\n"
            f"STDOUT: {test_result.stdout[:1000]}\n"
            f"STDERR: {test_result.stderr[:500]}"
        )

    print("\n✅ E5 PASSED: Flow MCP connected, create_attachment available")


if __name__ == "__main__":
    main()
