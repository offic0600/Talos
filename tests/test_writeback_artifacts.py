"""Test: delivery comment lists actual artifacts from task summaries.

Tests the full flow: _check_delivered reads task_runs.summary (E6 format),
parses the '已验证制品：' block, and writeback_delivered writes a comment
listing branch links, pipeline links, and attachment names.

Uses real summary formats from A (code task) and B (doc task), plus a
C-style scenario with two tasks (one code, one doc).
"""
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_TEST_DB = os.environ.get("TALOS_TEST_DB")
if not _TEST_DB:
    pytest.skip("TALOS_TEST_DB not set", allow_module_level=True)

TALOS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))

from talos.executor.constants import format_artifacts_block, format_artifact_line, ARTIFACT_MARKER
from talos.scheduler.writeback import writeback_delivered
from talos.scheduler.loop import _read_artifacts_from_summary


# ── Round-trip test: format → parse → verify fields match ────────────────

def test_round_trip_branch_pipeline_attachment():
    """Format artifacts with E6, parse back with scheduler, fields must match."""
    original = [
        {
            "kind": "git_branch",
            "repo": "https://hgit.haier.net/S05190/talos-pilot",
            "branch": "talos/t_test123",
        },
        {
            "kind": "pipeline",
            "web_url": "https://hgit.haier.net/S05190/talos-pilot/-/pipelines/999",
            "id": 999,
        },
        {
            "kind": "platform_attachment",
            "title": "CHANGELOG 说明",
            "id": "attachment_12345",
        },
    ]

    # E6 formats into summary
    block = format_artifacts_block(original)
    summary = f"Task completed.{block}"

    # Scheduler parses back
    parsed = _read_artifacts_from_summary(summary)

    assert len(parsed) == 3

    # Branch
    assert parsed[0]["kind"] == "git_branch"
    assert parsed[0]["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
    assert parsed[0]["branch"] == "talos/t_test123"

    # Pipeline
    assert parsed[1]["kind"] == "pipeline"
    assert parsed[1]["web_url"] == "https://hgit.haier.net/S05190/talos-pilot/-/pipelines/999"

    # Attachment
    assert parsed[2]["kind"] == "platform_attachment"
    assert parsed[2]["title"] == "CHANGELOG 说明"
    assert parsed[2]["id"] == "attachment_12345"


def test_format_artifact_line_branch():
    art = {"kind": "git_branch", "repo": "https://git.example.com/team/proj", "branch": "talos/t_x"}
    assert format_artifact_line(art) == "分支: https://git.example.com/team/proj/-/tree/talos/t_x"


def test_format_artifact_line_pipeline():
    art = {"kind": "pipeline", "web_url": "https://git.example.com/team/proj/-/pipelines/42"}
    assert format_artifact_line(art) == "流水线: https://git.example.com/team/proj/-/pipelines/42"


def test_format_artifact_line_attachment_with_id():
    art = {"kind": "platform_attachment", "title": "README", "id": "att_123"}
    assert format_artifact_line(art) == "附件: README（att_123）"


def test_format_artifact_line_attachment_without_id():
    art = {"kind": "platform_attachment", "title": "README"}
    assert format_artifact_line(art) == "附件: README"


def test_format_artifacts_block_empty():
    assert format_artifacts_block([]) == ""
    assert format_artifacts_block([{"kind": "unknown"}]) == ""


# ── Real summary data from the third --once run ──────────────────────────

SUMMARY_A_CODE = (
    "Implemented utc_now_iso() in /work/src/feature.py (1589 bytes). "
    "All 22 tests pass locally under pytest. Committed as 5de8f0fbb4c2 "
    "and pushed to branch talos/t_b11c0d2c.\n\n"
    "已验证制品：\n"
    "分支: https://hgit.haier.net/S05190/talos-pilot/-/tree/talos/t_b11c0d2c"
)

SUMMARY_B_DOC = (
    "⚠️ 降级放行: Flow 附件验证不可达: No module named 'httpx2'\n\n"
    "为 talos-pilot 仓库编写了 README 使用说明（/work/docs/spec.md，6161 字节）。"
    "附件通过 Flow MCP create_attachment 工具上传，附件 ID attachment_1793079524598735024。"
)

# After E4 fix, doc tasks will have verified artifacts in summary:
SUMMARY_B_DOC_FIXED = (
    "为 talos-pilot 仓库编写了 README 使用说明。\n\n"
    "已验证制品：\n"
    "附件: README 使用说明（attachment_1793079524598735024）"
)

SUMMARY_C_CODE = (
    "Implemented slugify() in /work/src/feature.py.\n\n"
    "已验证制品：\n"
    "分支: https://hgit.haier.net/S05190/talos-pilot/-/tree/talos/t_c90ef3ef\n"
    "流水线: https://hgit.haier.net/S05190/talos-pilot/-/pipelines/414731"
)

SUMMARY_C_DOC = (
    "编写了 slugify() 使用说明文档。\n\n"
    "已验证制品：\n"
    "附件: slugify() 使用说明（attachment_1793079777693035050）"
)


# ── Unit tests for _read_artifacts_from_summary ──────────────────────────

def test_parse_code_task_summary():
    """A (code task): summary has branch + pipeline."""
    arts = _read_artifacts_from_summary(SUMMARY_A_CODE)
    assert len(arts) == 1
    assert arts[0]["kind"] == "git_branch"
    assert arts[0]["branch"] == "talos/t_b11c0d2c"
    assert "hgit.haier.net" in arts[0]["repo"]


def test_parse_code_task_summary_with_pipeline():
    """C-code: summary has branch + pipeline."""
    arts = _read_artifacts_from_summary(SUMMARY_C_CODE)
    assert len(arts) == 2
    assert arts[0]["kind"] == "git_branch"
    assert arts[0]["branch"] == "talos/t_c90ef3ef"
    assert arts[1]["kind"] == "pipeline"
    assert arts[1]["web_url"] == "https://hgit.haier.net/S05190/talos-pilot/-/pipelines/414731"


def test_parse_doc_task_summary_no_artifacts():
    """B (doc task, before E4 fix): no '已验证制品' block → empty list."""
    arts = _read_artifacts_from_summary(SUMMARY_B_DOC)
    assert len(arts) == 0


def test_parse_doc_task_summary_with_artifacts():
    """B (doc task, after E4 fix): '附件: title（id）' → platform_attachment with id."""
    arts = _read_artifacts_from_summary(SUMMARY_B_DOC_FIXED)
    assert len(arts) == 1
    assert arts[0]["kind"] == "platform_attachment"
    assert arts[0]["title"] == "README 使用说明"
    assert arts[0]["id"] == "attachment_1793079524598735024"


def test_parse_empty_summary():
    arts = _read_artifacts_from_summary("")
    assert arts == []


def test_parse_no_marker():
    arts = _read_artifacts_from_summary("just a regular summary with no artifacts")
    assert arts == []


# ── Integration tests for writeback_delivered ────────────────────────────

def _setup_test_db(tmp_path):
    """Create a test kanban DB with the required schema."""
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT,
            assignee TEXT, idempotency_key TEXT, created_by TEXT,
            skills TEXT, created_at INTEGER, completed_at INTEGER,
            workspace_kind TEXT, priority INTEGER, consecutive_failures INTEGER,
            result TEXT, result_status TEXT
        );
        CREATE TABLE IF NOT EXISTS task_runs (
            id INTEGER PRIMARY KEY, task_id TEXT, status TEXT,
            outcome TEXT, summary TEXT, started_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, kind TEXT, msg TEXT, ts INTEGER
        );
    """)
    conn.commit()
    conn.close()
    return db_path


def test_delivered_comment_lists_branch_pipeline_and_attachment(tmp_path):
    """C scenario: two tasks (code + doc) → comment has branch link, pipeline link, and attachment name."""
    db_path = _setup_test_db(tmp_path)

    conn = sqlite3.connect(str(db_path))
    now = int(time.time())
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_c_code", "实现功能C", "---talos---\nplatform_id: XN3RJ-75757\n---",
         "done", "default", "XN3RJ-75757#1", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_c_doc", "文档C", "---talos---\nplatform_id: XN3RJ-75757\n---",
         "done", "default", "XN3RJ-75757#2", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    conn.execute(
        "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) VALUES (?, ?, ?, ?, ?, ?)",
        (1, "t_c_code", "done", "completed", SUMMARY_C_CODE, now)
    )
    conn.execute(
        "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) VALUES (?, ?, ?, ?, ?, ?)",
        (2, "t_c_doc", "done", "completed", SUMMARY_C_DOC, now)
    )
    conn.commit()
    conn.close()

    flow_comments = []
    client = MagicMock()
    client.save_comment_sync = MagicMock(side_effect=lambda pid, body: flow_comments.append((pid, body)))
    client.save_issue_labels_sync = MagicMock()
    client.create_issue_label_sync = MagicMock()

    with patch("talos.scheduler.constants.KANBAN_DB", db_path), \
         patch("talos.scheduler.board.KANBAN_DB", db_path), \
         patch("talos.scheduler.writeback.has_writeback_marker", return_value=False), \
         patch("talos.scheduler.writeback._record_pending_writeback"), \
         patch("talos.scheduler.writeback._record_writeback"), \
         patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False):
        from talos.scheduler.loop import _check_delivered
        _check_delivered(client)

    assert len(flow_comments) == 1, f"Expected 1 comment, got {len(flow_comments)}"
    pid, body = flow_comments[0]
    assert pid == "XN3RJ-75757"
    assert "[Talos] 已交付" in body
    assert "无制品" not in body
    assert "talos/t_c90ef3ef" in body, f"Comment should mention code branch: {body}"
    assert "pipelines/414731" in body, f"Comment should mention pipeline link: {body}"
    assert "slugify() 使用说明" in body, f"Comment should mention doc attachment: {body}"


def test_delivered_comment_skips_when_task_missing_artifacts(tmp_path):
    """B scenario: task summary has no '已验证制品' block → no comment, error logged."""
    db_path = _setup_test_db(tmp_path)

    conn = sqlite3.connect(str(db_path))
    now = int(time.time())
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_b_doc", "文档B", "---talos---\nplatform_id: XN3RJ-75756\n---",
         "done", "default", "XN3RJ-75756#1", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    conn.execute(
        "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) VALUES (?, ?, ?, ?, ?, ?)",
        (1, "t_b_doc", "done", "completed", SUMMARY_B_DOC, now)
    )
    conn.commit()
    conn.close()

    flow_comments = []
    client = MagicMock()
    client.save_comment_sync = MagicMock(side_effect=lambda pid, body: flow_comments.append((pid, body)))

    with patch("talos.scheduler.constants.KANBAN_DB", db_path), \
         patch("talos.scheduler.board.KANBAN_DB", db_path), \
         patch("talos.scheduler.writeback.has_writeback_marker", return_value=False), \
         patch("talos.scheduler.writeback._record_pending_writeback"), \
         patch("talos.scheduler.writeback._record_writeback"), \
         patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False), \
         patch("talos.scheduler.loop.log_event") as mock_log:
        from talos.scheduler.loop import _check_delivered
        _check_delivered(client)

    assert len(flow_comments) == 0, "Should not write comment when artifacts missing"
    error_calls = [c for c in mock_log.call_args_list if c[0][0] == "error"]
    assert len(error_calls) > 0, "Should log error when artifacts missing"


def test_delivered_comment_excludes_archived_and_zero_placeholder(tmp_path):
    """_check_delivered must skip archived tasks and #0 placeholders
    when collecting artifacts — same scope as requirements_all_done."""
    db_path = _setup_test_db(tmp_path)

    conn = sqlite3.connect(str(db_path))
    now = int(time.time())
    # #0 placeholder (done but should be excluded)
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_zero", "占位", "---talos---\nplatform_id: XN3RJ-999\n---",
         "done", "default", "XN3RJ-999#0", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    # Archived proposal (should be excluded)
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_prop", "提案", "---talos---\nplatform_id: XN3RJ-999\n---",
         "archived", "default", "XN3RJ-999#prop1", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    # Real task #1 (done, has artifacts)
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, created_by, "
        "created_at, completed_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t_real", "实现功能", "---talos---\nplatform_id: XN3RJ-999\n---",
         "done", "default", "XN3RJ-999#1", "talos-scheduler",
         now - 3600, now, "scratch", 0, 0)
    )
    # #0 has no artifacts in summary (would cause missing if not excluded)
    conn.execute(
        "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) VALUES (?, ?, ?, ?, ?, ?)",
        (1, "t_zero", "done", "completed", "placeholder, no artifacts", now)
    )
    # Real task has artifacts
    conn.execute(
        "INSERT INTO task_runs (id, task_id, status, outcome, summary, started_at) VALUES (?, ?, ?, ?, ?, ?)",
        (2, "t_real", "done", "completed",
         "Implemented feature.\n\n已验证制品：\n分支: https://hgit.haier.net/S05190/talos-pilot/-/tree/talos/t_real",
         now)
    )
    conn.commit()
    conn.close()

    flow_comments = []
    client = MagicMock()
    client.save_comment_sync = MagicMock(side_effect=lambda pid, body: flow_comments.append((pid, body)))
    client.save_issue_labels_sync = MagicMock()
    client.create_issue_label_sync = MagicMock()

    with patch("talos.scheduler.constants.KANBAN_DB", db_path), \
         patch("talos.scheduler.board.KANBAN_DB", db_path), \
         patch("talos.scheduler.writeback.has_writeback_marker", return_value=False), \
         patch("talos.scheduler.writeback._record_pending_writeback"), \
         patch("talos.scheduler.writeback._record_writeback"), \
         patch("talos.scheduler.writeback.FLOW_STATE_WRITE", False):
        from talos.scheduler.loop import _check_delivered
        _check_delivered(client)

    # Should write comment — #0 and archived are excluded, not counted as missing
    assert len(flow_comments) == 1, f"Expected 1 comment, got {len(flow_comments)}: {flow_comments}"
    pid, body = flow_comments[0]
    assert pid == "XN3RJ-999"
    assert "talos/t_real" in body
