"""Test: worker container runs as root and can write to /work and HERMES_HOME.

spawn.py calls the venv hermes binary directly (TALOS_WORKER_HERMES_BIN),
bypassing the s6 main-wrapper.sh drop() shim.  This means the process runs
as root (uid 0), which can:
  - mkdir /work (needed for artifact collection via docker cp /work/)
  - mkdir HERMES_HOME/cron (needed for hermes startup)
  - write files that survive container exit (no tmpfs)

This test verifies:
  1. spawn.py's docker run command uses TALOS_WORKER_HERMES_BIN (not PATH hermes)
  2. spawn.py's docker run command does NOT include --tmpfs for CONTAINER_HH
  3. Real container: uid=0, /work creatable, HERMES_HOME/cron creatable,
     and files survive after container exit (docker cp works).
"""
import os
import subprocess
import tempfile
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

from talos.executor.constants import WORKER_IMAGE, CONTAINER_HH, TALOS_WORKER_HERMES_BIN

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


def test_spawn_cmd_uses_venv_hermes_not_tmpfs():
    """The docker run command must:
      - use TALOS_WORKER_HERMES_BIN (not PATH hermes)
      - NOT include --tmpfs for CONTAINER_HH (tmpfs loses state.db on exit)
    """
    from talos.executor.spawn import _build_docker_command

    task = MagicMock()
    task.id = "t_test_root"
    task.current_run_id = 1
    task.tenant = "XN3RJ"
    task.skills = []

    decl = MagicMock()
    decl.resources.memory_mb = 512
    decl.resources.cpus = 0.5
    decl.git.branch = "talos/t_test"
    decl.git.push_required = True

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

        cmd_str = " ".join(cmd)

        # Must use TALOS_WORKER_HERMES_BIN, not bare "hermes"
        assert TALOS_WORKER_HERMES_BIN in cmd_str, (
            f"spawn.py docker run command must use TALOS_WORKER_HERMES_BIN "
            f"({TALOS_WORKER_HERMES_BIN}), not PATH hermes. "
            f"Command: {cmd_str}"
        )

        # Must NOT include --tmpfs for CONTAINER_HH (tmpfs loses state.db)
        assert "--tmpfs" not in cmd_str, (
            f"spawn.py docker run command must NOT include --tmpfs. "
            f"tmpfs content is lost on container exit, making state.db "
            f"uncollectable via docker cp. Command: {cmd_str}"
        )
    finally:
        import shutil
        shutil.rmtree(tdir, ignore_errors=True)


@_skip
def test_container_runs_as_root_and_work_survives():
    """End-to-end: start a container with spawn.py's parameters and verify:
      - uid=0 (root)
      - /work is creatable
      - HERMES_HOME/cron is creatable
      - Files in HERMES_HOME survive container exit (docker cp works)
    """
    cname = f"test-root-{uuid.uuid4().hex[:8]}"

    with tempfile.NamedTemporaryFile(mode="w", suffix="..yaml", delete=False) as f:
        f.write("model:\n  default: test\n  provider: custom:test\n")
        config_path = f.name

    try:
        cmd = [
            "docker", "run",
            "--name", cname,
            "--entrypoint", "sh",
            "-e", f"HERMES_HOME={CONTAINER_HH}",
            "-v", f"{config_path}:{CONTAINER_HH}/config.yaml:ro",
            WORKER_IMAGE,
            "-c", (
                f"id && "
                f"mkdir -p /work && echo 'work OK' && "
                f"mkdir -p {CONTAINER_HH}/cron && echo 'cron OK' && "
                f"echo 'survive' > {CONTAINER_HH}/probe.txt && "
                f"{TALOS_WORKER_HERMES_BIN} --version 2>&1 | head -1"
            ),
        ]

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"docker run failed: {r.stderr}"
        assert "uid=0(root)" in r.stdout, f"not root: {r.stdout}"
        assert "work OK" in r.stdout, f"/work not creatable: {r.stdout}"
        assert "cron OK" in r.stdout, f"cron not creatable: {r.stdout}"
        assert "449fae0" in r.stdout, f"wrong hermes version: {r.stdout}"

        # Container has exited. Now verify docker cp can retrieve the probe file.
        cp_cmd = [
            "docker", "cp",
            f"{cname}:{CONTAINER_HH}/probe.txt",
            "/tmp/root-probe.txt",
        ]
        cp_r = subprocess.run(cp_cmd, capture_output=True, text=True, timeout=10)
        assert cp_r.returncode == 0, (
            f"docker cp failed (exit={cp_r.returncode}): {cp_r.stderr}. "
            f"This means files in HERMES_HOME do not survive container exit."
        )

        with open("/tmp/root-probe.txt") as f:
            content = f.read().strip()
        assert content == "survive", f"probe content mismatch: {content!r}"

    finally:
        os.unlink(config_path)
        if os.path.exists("/tmp/root-probe.txt"):
            os.unlink("/tmp/root-probe.txt")
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=10)
