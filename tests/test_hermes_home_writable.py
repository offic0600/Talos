"""Test: HERMES_HOME inside the worker container is writable.

spawn.py mounts config.yaml as a single file at CONTAINER_HH/config.yaml:ro.
Without a --tmpfs on CONTAINER_HH, hermes cannot create subdirectories
(cron, cache, etc.) → PermissionError on startup.

This test verifies that the docker run command built by spawn.py includes
a writable tmpfs mount for CONTAINER_HH, and that hermes can actually
initialize its home directory inside a container started with the same
mount parameters the executor uses.
"""
import os
import subprocess
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Fail-safe guard
_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip("TALOS_TEST_DB not set", allow_module_level=True)

TALOS_ROOT = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))

from talos.executor.constants import WORKER_IMAGE, CONTAINER_HH

# Skip if Docker daemon is not available.
_DOCKER_OK = subprocess.run(
    ["docker", "info"], capture_output=True, timeout=10
).returncode == 0
# Also skip if the configured worker image is missing.
_IMAGE_OK = subprocess.run(
    ["docker", "image", "inspect", WORKER_IMAGE], capture_output=True, timeout=10
).returncode == 0
_skip = pytest.mark.skipif(
    not _DOCKER_OK, reason="Docker daemon not available"
) or pytest.mark.skipif(
    not _IMAGE_OK, reason=f"镜像 {WORKER_IMAGE} 不存在，需先构建"
)


def test_spawn_cmd_includes_tmpfs_for_hermes_home():
    """The docker run command built by spawn.py must include --tmpfs for CONTAINER_HH.

    Without --tmpfs, CONTAINER_HH is just a Docker mount point for config.yaml
    (a single file), and hermes cannot mkdir subdirectories → PermissionError.
    """
    from talos.executor.spawn import _build_docker_command

    # Build a minimal fake task + declaration
    task = MagicMock()
    task.id = "t_test_tmpfs"
    task.current_run_id = 1
    task.tenant = "XN3RJ"
    task.skills = []

    decl = MagicMock()
    decl.resources.memory_mb = 512
    decl.resources.cpus = 0.5
    decl.git.branch = "talos/t_test"
    decl.git.push_required = True

    # We need a tdir with config.yaml and context.md
    import tempfile
    tdir = Path(tempfile.mkdtemp())
    (tdir / "config.yaml").write_text("model:\n  default: test\n")
    (tdir / "context.md").write_text("test")
    (tdir / "out").mkdir()

    try:
        cmd = _build_docker_command(
            task=task,
            decl=decl,
            tdir=tdir,
            creds={},
            repo_url="",
        )

        # The command must include --tmpfs for CONTAINER_HH
        cmd_str = " ".join(cmd)
        assert "--tmpfs" in cmd_str, (
            f"spawn.py docker run command missing --tmpfs for {CONTAINER_HH}. "
            f"Without it, hermes cannot create subdirectories (cron, cache, etc.) "
            f"→ PermissionError on startup. Command: {cmd_str}"
        )
        # Verify the tmpfs target is CONTAINER_HH
        tmpfs_idx = cmd.index("--tmpfs")
        tmpfs_target = cmd[tmpfs_idx + 1]
        assert CONTAINER_HH in tmpfs_target, (
            f"--tmpfs target is {tmpfs_target}, expected to contain {CONTAINER_HH}"
        )
    finally:
        import shutil
        shutil.rmtree(tdir, ignore_errors=True)


@_skip
def test_hermes_home_writable_in_real_container():
    """End-to-end: start a container with spawn.py's mount parameters and
    verify hermes can create cron/ under HERMES_HOME.

    This test reproduces the exact failure mode: without --tmpfs on
    CONTAINER_HH, mkdir /tmp/hermes-worker-home/cron fails with
    PermissionError.
    """
    cname = f"test-hermes-home-{uuid.uuid4().hex[:8]}"

    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write("model:\n  default: test\n  provider: custom:test\n")
        config_path = f.name

    try:
        # Reproduce spawn.py's mount strategy:
        # - HERMES_HOME = CONTAINER_HH (/tmp/hermes-worker-home)
        # - config.yaml mounted as single file at CONTAINER_HH/config.yaml:ro
        # - PLUS --tmpfs CONTAINER_HH (the fix we're testing)
        cmd = [
            "docker", "run", "--rm",
            "--name", cname,
            "--entrypoint", "sh",
            "--tmpfs", CONTAINER_HH,
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "-v", f"{config_path}:{CONTAINER_HH}/config.yaml:ro",
            WORKER_IMAGE,
            "-c", (
                f"hermes --version 2>&1 | head -1 && "
                f"mkdir -p {CONTAINER_HH}/cron && echo 'cron OK' || echo 'cron FAIL'"
            ),
        ]

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"docker run failed: {r.stderr}"
        assert "cron OK" in r.stdout, (
            f"hermes home not writable: {r.stdout}"
        )
    finally:
        os.unlink(config_path)
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=10)
