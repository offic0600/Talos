"""R24 RED→GREEN: prove that the audit-hook guard intercepts real credential access.

Audit hook (sys.addaudithook) intercepts ALL file access patterns:
  - builtins.open / io.open
  - pathlib.Path.read_text / read_bytes
  - os.open
  - sqlite3.connect
  - os.rename / os.remove

Limitation: subprocesses are NOT protected by the audit hook.
Tests rely on environment variables (HERMES_HOME, TALOS_HOME, etc.)
pointing to tmp_path so subprocess code also uses temp paths.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_guard_blocks_real_mcp_tokens():
    """Opening ~/.hermes/mcp-tokens/flow.json must raise PermissionError."""
    real_hermes = Path.home() / ".hermes"
    token_path = real_hermes / "mcp-tokens" / "flow.json"
    with pytest.raises(PermissionError):
        open(token_path, "r")


def test_guard_blocks_real_talos_log():
    """Opening ~/.hermes/talos/scheduler.jsonl must raise PermissionError."""
    real_hermes = Path.home() / ".hermes"
    log_path = real_hermes / "talos" / "scheduler.jsonl"
    with pytest.raises(PermissionError):
        open(log_path, "r")


def test_guard_allows_tmp_path():
    """Opening files under tmp_path must work normally."""
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write("hello")
        f.flush()
        path = f.name
    with open(path, "r") as f:
        assert f.read() == "hello"
    os.unlink(path)


# ── R24 §4: extended coverage for Path/os.open/sqlite3 access patterns ──

_PROBE = Path.home() / ".hermes" / "mcp-tokens" / "__guard_probe_nonexistent__"


def test_guard_blocks_pathlib_read_text():
    """Path.read_text() on a real mcp-tokens path must raise PermissionError."""
    with pytest.raises(PermissionError):
        _PROBE.read_text()


def test_guard_blocks_pathlib_read_bytes():
    """Path.read_bytes() on a real mcp-tokens path must raise PermissionError."""
    with pytest.raises(PermissionError):
        _PROBE.read_bytes()


def test_guard_blocks_os_open():
    """os.open() on a real mcp-tokens path must raise PermissionError."""
    with pytest.raises(PermissionError):
        os.open(str(_PROBE), os.O_RDONLY)


def test_guard_blocks_sqlite3_connect():
    """sqlite3.connect() on a real mcp-tokens path must raise PermissionError."""
    import sqlite3
    with pytest.raises(PermissionError):
        sqlite3.connect(str(_PROBE))


# ── Container prefix isolation ──

def test_list_exited_uses_worker_prefix(monkeypatch):
    """list_exited_containers() must filter by WORKER_PREFIX, not a hardcoded
    "hermes-worker-" string.  When WORKER_PREFIX is patched to "talos-test-",
    the docker filter must use "name=talos-test-".
    """
    from talos.executor import constants, reap

    monkeypatch.setattr(constants, "WORKER_PREFIX", "talos-test-")

    captured = []

    def mock_run(cmd, **kw):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", mock_run)
    reap.list_exited_containers()

    filter_args = [
        a for cmd in captured
        for a in cmd
        if isinstance(a, str) and a.startswith("name=")
    ]
    assert any("talos-test-" in fa for fa in filter_args), \
        f"Expected 'talos-test-' in docker filter, got: {filter_args}"
