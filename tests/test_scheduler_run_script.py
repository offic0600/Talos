"""Tests: scheduler run script supports TALOS_REPO_DIR and self-checks sha256.

The deployed run-scheduler.sh at ~/.hermes/talos/run-scheduler.sh must:
1. Support TALOS_REPO_DIR env var (fallback to dirname/../  if not set)
2. Include a self-check that compares its own sha256 against the repo copy
   at deploy/run-scheduler.sh and warns if they differ.
"""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DEPLOYED = Path(os.path.expanduser("~/.hermes/talos/run-scheduler.sh"))
REPO_SCRIPT = REPO / "deploy" / "run-scheduler.sh"


def test_run_scheduler_supports_talos_repo_dir():
    """run-scheduler.sh must use TALOS_REPO_DIR env var."""
    content = REPO_SCRIPT.read_text()
    assert "TALOS_REPO_DIR" in content, \
        "deploy/run-scheduler.sh must reference TALOS_REPO_DIR"


def test_run_scheduler_has_sha256_selfcheck():
    """run-scheduler.sh must include a sha256 self-check against the repo copy."""
    content = REPO_SCRIPT.read_text()
    assert "shasum -a 256" in content or "sha256" in content.lower(), \
        "deploy/run-scheduler.sh must include a sha256 self-check"


# test_deployed_copy_matches_repo removed (评审三.1):
# The scheduler self-check item 6 (deploy/run-scheduler.sh sha256 comparison)
# already covers this at runtime. The test read ~/.hermes/talos/run-scheduler.sh
# which is blocked by the audit hook.
