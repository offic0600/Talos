"""R24 RED→GREEN: prove that the guard intercepts real credential access.

This test intentionally tries to open a file under
~/.hermes/mcp-tokens/ — the _guard_real_paths fixture must raise
PermissionError before the open() succeeds.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_guard_blocks_real_mcp_tokens():
    """Opening ~/.hermes/mcp-tokens/flow.json must raise PermissionError."""
    # Use the real home directory, not the monkeypatched HERMES_HOME
    real_hermes = Path.home() / ".hermes"
    token_path = real_hermes / "mcp-tokens" / "flow.json"

    # If the real file doesn't exist, the test still passes as long
    # as the guard raises PermissionError (not FileNotFoundError).
    with pytest.raises(PermissionError, match="Test attempted to open real file"):
        open(token_path, "r")


def test_guard_blocks_real_talos_log():
    """Opening ~/.hermes/talos/scheduler.jsonl must raise PermissionError."""
    real_hermes = Path.home() / ".hermes"
    log_path = real_hermes / "talos" / "scheduler.jsonl"

    with pytest.raises(PermissionError, match="Test attempted to open real file"):
        open(log_path, "r")


def test_guard_allows_tmp_path():
    """Opening files under tmp_path must work normally."""
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write("hello")
        f.flush()
        path = f.name
    # This should NOT raise
    with open(path, "r") as f:
        assert f.read() == "hello"
    os.unlink(path)
