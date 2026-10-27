"""Test: executor self-check (8/8) verifies httpx2 + mcp are importable.

The executor's adjudicator uses FlowClient (talos/flow/client.py) to verify
platform attachments (E4 check). FlowClient needs httpx2 + mcp.
/usr/local/bin/python3 (3.12) lacks these; the hermes venv python (3.14) has them.

This test verifies that the _self_check function in loop.py includes a
Flow deps check that imports httpx2 and mcp. The actual import test happens
at executor startup (self-check (8/8)), not in the test suite (which runs
under /usr/local/bin/python3, not the hermes venv).
"""
import os
import sys
from pathlib import Path

import pytest

_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip("TALOS_TEST_DB not set", allow_module_level=True)

TALOS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))


def test_self_check_includes_flow_deps():
    """The _self_check function in loop.py must include a Flow deps check.

    The check must:
    - Import httpx2 and mcp
    - Exit with failure if either is missing
    - Print a hint about using hermes venv python
    """
    loop_py = TALOS_ROOT.parent / "talos" / "executor" / "loop.py"
    content = loop_py.read_text()

    assert "httpx2" in content, (
        "_self_check must verify httpx2 is importable. "
        "Without this check, the executor silently degrades doc-task verdicts "
        "because E4 (platform attachment verification) can't init FlowClient."
    )
    assert "mcp" in content, (
        "_self_check must verify mcp is importable."
    )
    assert "Flow deps" in content, (
        "_self_check must have a 'Flow deps' check item."
    )
    assert "sys.exit(1)" in content, (
        "_self_check Flow deps check must hard-fail (sys.exit(1)) on ImportError."
    )
    # (9) deploy script sha256 check
    assert "deploy script sha256" in content, (
        "_self_check must have a deploy script sha256 check (item 9)."
    )
