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
    """Read the host Flow token cache (stripped of refresh_token per I6).

    Does NOT skip — if the token cache is missing, the caller should fail.
    """
    tokens_dir = os.environ.get(
        "TALOS_MCP_TOKENS_DIR",
        os.path.expanduser("~/.hermes/mcp-tokens"),
    )
    flow_file = Path(tokens_dir) / "flow.json"
    if not flow_file.exists():
        raise FileNotFoundError(f"Flow token cache not found: {flow_file}")
    data = json.loads(flow_file.read_text(encoding="utf-8"))
    # Strip refresh_token per I6
    stripped = {k: v for k, v in data.items() if k != "refresh_token"}
    return stripped


def _refresh_flow_token_before_test():
    """Ensure the Flow token is valid before running the integration test.

    If the token is expired, calls _refresh_flow_token to trigger OAuth refresh.
    If the token is still valid, no refresh is needed.

    Uses hermes venv python (has httpx2 + mcp) via subprocess because pytest
    runs under system python which lacks these deps.

    Raises AssertionError if the token is expired and refresh fails.
    """
    hermes_python = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python"
    if not hermes_python.exists():
        raise AssertionError(f"hermes venv python not found: {hermes_python}")

    repo_path = str(Path(__file__).resolve().parents[2])
    # Check if token is expired; if so, try to refresh it.
    # _refresh_flow_token only returns non-None when expires_at changed.
    # If token is still valid, that's fine — we just need a valid token.
    script = f"""
import sys
sys.path.insert(0, '{repo_path}')
import os, json, time
os.environ.setdefault('HERMES_KANBAN_DB', '/Users/zhaoc/.hermes/kanban/kanban.db')
os.environ['HERMES_HOME'] = '{str(Path.home() / ".hermes")}'

# Check current token validity
hermes_home = os.environ.get('HERMES_HOME', os.path.expanduser('~/.hermes'))
token_path = os.path.join(hermes_home, 'mcp-tokens', 'flow.json')
try:
    with open(token_path) as f:
        token = json.load(f)
except Exception as e:
    print(json.dumps({{'valid': False, 'error': f'Cannot read token: {{e}}'}}))
    sys.exit(0)

expires_at = token.get('expires_at', 0)
remaining = expires_at - time.time()
has_access_token = bool(token.get('access_token'))

if remaining > 0 and has_access_token:
    # Token is still valid — no refresh needed
    print(json.dumps({{'valid': True, 'refreshed': False, 'remaining_s': int(remaining)}}))
else:
    # Token expired — try to refresh
    from talos.executor.spawn import _refresh_flow_token
    result = _refresh_flow_token()
    if result is not None:
        new_remaining = result.get('expires_at', 0) - time.time()
        print(json.dumps({{'valid': True, 'refreshed': True, 'remaining_s': int(new_remaining)}}))
    else:
        print(json.dumps({{'valid': False, 'error': 'Token expired and refresh returned None'}}))
"""
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
        f.write(script)
        script_path = f.name

    try:
        clean_env = dict(os.environ)
        clean_env.pop("PYTHONPATH", None)
        clean_env["HERMES_HOME"] = str(Path.home() / ".hermes")
        result = subprocess.run(
            [str(hermes_python), script_path],
            capture_output=True, text=True, timeout=30,
            env=clean_env,
        )
    finally:
        os.unlink(script_path)

    if result.returncode != 0:
        raise AssertionError(
            f"Flow token check failed (exit {result.returncode}): "
            f"{result.stderr[-300:]}"
        )
    data = json.loads(result.stdout.strip().split("\n")[-1])
    if not data.get("valid"):
        raise AssertionError(
            f"Flow token is not valid and could not be refreshed: {result.stdout[-200:]}"
        )


def test_flow_mcp_connected_in_container():
    """Start a container with mcp_servers.flow config, verify connection."""
    # Refresh Flow token before starting — fail if refresh doesn't work
    _refresh_flow_token_before_test()

    token_data = _get_host_flow_token()
    access_token = token_data.get("access_token", "")
    if not access_token:
        pytest.fail("No access_token in Flow token cache after refresh")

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

        # Build and run the docker command — use spawn's actual mount parameters
        # Step 1: 'hermes mcp list' verifies the flow server is configured + enabled
        # Step 2: 'hermes mcp test flow' verifies actual connection + tool discovery
        #         (mcp-tokens is now mounted rw in production, so mcp test can write meta)

        # Generate mounts using the executor's actual _build_mounts function
        from unittest.mock import MagicMock
        from talos.executor.spawn import _build_mounts
        from talos.executor.declarations import Declaration

        task_mock = MagicMock()
        task_mock.body = "---talos---\nplatform_id: XN3RJ-TEST\n---end---"
        task_mock.id = "e5-test"
        decl_mock = Declaration(skills=["talos-doc-demo"])

        # _build_mounts expects tdir to have creds/mcp-tokens, out/, context.md, etc.
        # We already created mcp_tokens_dir and out_dir; create the rest
        # _build_mounts uses tdir/creds/mcp-tokens, tdir/out, tdir/context.md
        test_tdir = tmpdir / "tdir"
        test_tdir.mkdir()
        (test_tdir / "creds").mkdir()
        # Symlink mcp-tokens into tdir/creds/
        import shutil as _shutil
        _shutil.copytree(mcp_tokens_dir, test_tdir / "creds" / "mcp-tokens")
        (test_tdir / "out").mkdir()
        (test_tdir / "context.md").write_text("# test context")

        # Create config.yaml in the expected location
        managed_config = test_tdir / "config.yaml"
        managed_config.write_text(config_yaml, encoding="utf-8")

        # Also need plugins dir and skills dir — create empty ones
        (test_tdir / "plugins" / "talos").mkdir(parents=True)
        (test_tdir / "skills").mkdir()

        # Generate the actual mount list
        mounts = _build_mounts(task_mock, decl_mock, test_tdir, {})

        # Build docker -v args from the mount list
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
            _WORKER_IMAGE,
            "mcp", "list",
        ]

        test_cmd = [
            "docker", "run", "--rm",
            "--name", "e5-flow-test",
            "--init",
        ] + volume_args + [
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "--entrypoint", "/opt/hermes/.venv/bin/hermes",
            _WORKER_IMAGE,
            "mcp", "test", "flow",
        ]

        # Step 1: list — verify enabled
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

        # Step 2: test — verify connected + create_attachment tool
        test_result = subprocess.run(
            test_cmd, capture_output=True, text=True, timeout=60,
        )
        combined = test_result.stdout + test_result.stderr
        print(f"TEST STDOUT: {test_result.stdout[:2000]}")
        print(f"TEST STDERR: {test_result.stderr[:2000]}")
        print(f"TEST EXIT CODE: {test_result.returncode}")

        # 1. Flow server is connected (not just "enabled" — must say "Connected")
        assert "connected" in combined.lower(), (
            f"Flow MCP must show as 'Connected', not just 'enabled'.\n"
            f"STDOUT: {test_result.stdout[:500]}\n"
            f"STDERR: {test_result.stderr[:500]}"
        )

        # 2. create_attachment tool must be listed in the discovered tools
        assert "create_attachment" in combined.lower(), (
            f"create_attachment tool not found in discovered tools.\n"
            f"STDOUT: {test_result.stdout[:1000]}\n"
            f"STDERR: {test_result.stderr[:500]}"
        )
