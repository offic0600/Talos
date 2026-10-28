"""Tests for adjudicated event logging — full detail, not just counts.

The adjudicated event in executor.jsonl must include the full problems list,
defects list, and verified artifacts list — not just counts — so that verdict.json
can be fully reconstructed from logs if archive fails.
"""
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from talos.executor.adjudicate import adjudicate
from talos.executor.collect import CollectedBundle
from talos.executor.declarations import Declaration


def _make_bundle(tmpdir: Path, result_status="done", summary="test summary"):
    """Create a minimal CollectedBundle with a result.json."""
    result_path = tmpdir / "out" / "result.json"
    result_path.parent.mkdir(parents=True)
    result_data = {
        "schema": 1,
        "status": result_status,
        "summary": summary,
        "artifacts": [{"kind": "file", "path": "/work/docs/spec.md"}],
        "subtasks": [],
        "request_review": False,
        "comments": [],
        "self_check": {"verification_ran": True, "notes": "test"},
    }
    result_path.write_text(json.dumps(result_data))

    tdir = tmpdir / "tdir"
    tdir.mkdir()
    (tdir / "out").mkdir()
    (tdir / "out" / "result.json").write_text(json.dumps(result_data))
    (tdir / "context.md").write_text("# test")
    (tdir / "work").mkdir()

    bundle = CollectedBundle(
        task_id="test_task",
        run_id=9999,
        tdir=tdir,
        result_path=result_path,
        result_json=result_data,
        result_raw=json.dumps(result_data),
        workspace_path=tdir / "work",
        inspect={"exit_code": 0},
        exit_code=0,
    )
    return bundle


def test_adjudicated_event_includes_full_details(tmp_path, monkeypatch):
    """The adjudicated log event must include problems_list, defects_list,
    and verified_artifacts — not just counts."""
    events = []

    original_log_event = None
    from talos.executor import constants as exec_const

    # Capture log_event calls
    def capture_log(kind, **kwargs):
        events.append({"kind": kind, **kwargs})
        # Also call the original if it exists
        if original_log_event:
            try:
                original_log_event(kind, **kwargs)
            except Exception:
                pass

    # Monkeypatch log_event in adjudicate module
    import talos.executor.adjudicate as adj_mod
    original_log_event = adj_mod.log_event
    monkeypatch.setattr(adj_mod, "log_event", capture_log)

    bundle = _make_bundle(tmp_path)
    decl = Declaration(skills=["talos-doc-demo"])

    # Run adjudication
    verdict = adjudicate("test_task", 9999, bundle, decl)

    # Find the adjudicated event
    adj_events = [e for e in events if e.get("kind") == "adjudicated"]
    assert len(adj_events) == 1, f"Expected 1 adjudicated event, got {len(adj_events)}"

    evt = adj_events[0]
    extra = evt.get("extra", {})

    # Must include full problems list (not just count)
    assert "problems_list" in extra, \
        f"adjudicated event must include problems_list, got keys: {list(extra.keys())}"
    assert isinstance(extra["problems_list"], list), \
        f"problems_list must be a list, got {type(extra['problems_list'])}"

    # Must include full defects list
    assert "defects_list" in extra, \
        f"adjudicated event must include defects_list, got keys: {list(extra.keys())}"
    assert isinstance(extra["defects_list"], list), \
        f"defects_list must be a list, got {type(extra['defects_list'])}"

    # Must include verified_artifacts list
    assert "verified_artifacts" in extra, \
        f"adjudicated event must include verified_artifacts, got keys: {list(extra.keys())}"
    assert isinstance(extra["verified_artifacts"], list), \
        f"verified_artifacts must be a list, got {type(extra['verified_artifacts'])}"
