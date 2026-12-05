"""Self-check item 5 (team key) must be WARN-only, never a hard fail.

Background (2026-12-04 incident): switching to the production Flow left
TALOS_FLOW_TEAM pointing at a test-env team. Self-check item 5 hard-failed,
the scheduler exited, and launchd KeepAlive restarted it 75+ times in 19
minutes — hammering the production list_teams API ~20×/min. The Flow
degradation path (skip + counter + single alert) already handles a wrong
team at runtime, so the hard exit buys nothing. These tests pin the WARN
behavior.
"""

from pathlib import Path

import talos.scheduler.main as main_mod
from talos.scheduler.main import self_check


class _FakeResult:
    """Minimal stand-in for a CallToolResult."""

    content = []


class _FakeSchedulerFlowClient:
    """Stands in for SchedulerFlowClient; the parse step is monkeypatched."""

    async def _call_tool(self, tool_name, arguments):
        return _FakeResult()


def _patch_hard_deps(monkeypatch, tmp_path):
    """Make items 1-3 pass so only item 5 behavior is under test."""
    db = tmp_path / "kanban.db"
    db.touch()
    monkeypatch.setattr(main_mod, "KANBAN_DB", db)
    monkeypatch.setattr(main_mod, "MODEL", "GLM-5")
    monkeypatch.setattr(main_mod, "MODEL_BASE_URL", "https://example.internal")
    import talos.scheduler.board as board_mod
    monkeypatch.setattr(board_mod, "get_roster", lambda: [{"name": "talos-code-demo"}])
    import talos.scheduler.constants as const_mod
    monkeypatch.setattr(const_mod, "SCHEDULER_MODEL", "GLM-5")
    import talos.scheduler.flow as flow_mod
    monkeypatch.setattr(flow_mod, "SchedulerFlowClient", _FakeSchedulerFlowClient)
    import talos.flow.client as client_mod
    monkeypatch.setattr(
        client_mod.FlowClient, "_parse_issues_result", staticmethod(lambda result: [])
    )


def test_team_not_found_is_warn_not_fail(monkeypatch, tmp_path, capsys):
    """Item 5: team missing from list_teams → WARN, self_check still True."""
    _patch_hard_deps(monkeypatch, tmp_path)
    monkeypatch.setattr(main_mod, "FLOW_TEAM", "XN3RJ")  # not in parsed teams []

    assert self_check() is True, (
        "self_check must not hard-fail on a missing team: with KeepAlive it "
        "restart-loops and hammers the Flow API (2026-12-04 incident)"
    )
    out = capsys.readouterr().out
    assert "WARN" in out and "XN3RJ" in out


def test_team_multiple_matches_is_warn_not_fail(monkeypatch, tmp_path, capsys):
    """Item 5: ambiguous team key → WARN, self_check still True."""
    _patch_hard_deps(monkeypatch, tmp_path)
    import talos.flow.client as client_mod
    monkeypatch.setattr(
        client_mod.FlowClient,
        "_parse_issues_result",
        staticmethod(lambda result: [{"identifier": "X"}, {"identifier": "X"}]),
    )
    monkeypatch.setattr(main_mod, "FLOW_TEAM", "X")

    assert self_check() is True
    out = capsys.readouterr().out
    assert "WARN" in out and "multiple" in out


def test_team_found_still_ok(monkeypatch, tmp_path, capsys):
    """Item 5: exactly one match → OK (unchanged behavior)."""
    _patch_hard_deps(monkeypatch, tmp_path)
    import talos.flow.client as client_mod
    monkeypatch.setattr(
        client_mod.FlowClient,
        "_parse_issues_result",
        staticmethod(lambda result: [{"identifier": "X9EZE"}]),
    )
    monkeypatch.setattr(main_mod, "FLOW_TEAM", "X9EZE")

    assert self_check() is True
    out = capsys.readouterr().out
    assert "team key: OK" in out
