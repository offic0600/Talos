"""R17 content fingerprint tests (v1.4 §3.3).

Tests that the scheduler uses content fingerprinting (not updatedAt) to
decide whether to re-plan a requirement with a placeholder.

(a) Scheduler writes comment + label (writeback), updatedAt moves forward,
    but fingerprint unchanged → two ticks, model_call=0, no replan.
(b) Human adds a "仓库" external link → fingerprint changes → archive
    placeholder, re-plan, model_call=1.
(c) Old placeholder without fingerprint comment → first tick writes
    fingerprint, no replan, model_call=0.

These tests must RED on code before R17 (which uses _is_updated_after):
- (a) REDS because old code sees updatedAt > created_at → replans
- (c) REDS because old code has no fingerprint-writing path
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.fixtures import SCHEMA_SQL


# ── Helpers ──────────────────────────────────────────────────────────────


def _setup_test_db(tmp_path):
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()
    return db_path


def _make_requirement(identifier="XN3RJ-FP1", title="指纹测试需求",
                      repo_url=None, updated_at="2026-09-29T10:00:00Z"):
    return {
        "identifier": identifier,
        "title": title,
        "description": f"实现 {title}",
        "state": {"name": "待开始"},
        # 策略闸门 v1：测试事项默认带"缺陷"类型标签（白名单内，正常处理）
        "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
        "url": f"https://aidp-test.haier.net/issue/{identifier}",
        "attachments": [
            {"id": f"link_{identifier}", "title": "仓库", "url": repo_url,
             "contentType": "text/uri-list"}
        ] if repo_url else [],
        "createdAt": "2026-09-28T08:00:00Z",
        "updatedAt": updated_at,
    }


class FakeFlowClient:
    """Fake Flow client that tracks write calls."""

    def __init__(self):
        self.comments: dict[str, list[str]] = {}
        self.labels: dict[str, list[str]] = {}
        self.issues: list[dict] = []
        self.created_labels: list[str] = []

    def set_issues(self, issues: list[dict]):
        self.issues = issues

    def list_issues_by_state_sync(self, team):
        return self.issues

    def save_comment_sync(self, identifier, body):
        self.comments.setdefault(identifier, []).append(body)

    def save_issue_labels_sync(self, identifier, labels):
        self.labels[identifier] = labels

    def create_issue_label_sync(self, name):
        self.created_labels.append(name)

    def _call_tool_sync(self, tool_name, arguments):
        pass


def _insert_placeholder(db_path, platform_id, title="[需人工] 测试", created_at=None):
    """Insert a placeholder #0 task directly into the DB."""
    if created_at is None:
        created_at = int(time.time()) - 3600
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO tasks (id, title, body, status, assignee, idempotency_key, "
        "created_by, created_at, workspace_kind, priority, consecutive_failures) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"t-ph-{platform_id}", title,
         f"---talos---\nplatform_id: {platform_id}\ntenant: XN3RJ\n---",
         "blocked", None, f"{platform_id}#0", "talos-scheduler",
         created_at, "scratch", 0, 0)
    )
    conn.commit()
    conn.close()


def _insert_placeholder_with_fingerprint(db_path, platform_id, fingerprint_hex,
                                          created_at=None):
    """Insert a placeholder #0 and write a fingerprint comment on it."""
    _insert_placeholder(db_path, platform_id, created_at=created_at)

    # Add fingerprint comment
    from hermes_cli.kanban_db import add_comment
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    task_id = conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key = ?", (f"{platform_id}#0",)
    ).fetchone()["id"]
    add_comment(conn, task_id, "talos-scheduler",
                f"[调度器] 需求指纹 {fingerprint_hex}")
    conn.commit()
    conn.close()


def _human_decision(identifier):
    return {
        "schema": 1, "event": "new_requirement",
        "platform_id": identifier,
        "decision": "human", "reason": "test",
        "tasks": [],
        "human_intervention": {
            "category": "test", "summary": "test", "needed_from_human": "test",
        },
    }


def _plan_decision(identifier):
    return {
        "schema": 1, "event": "new_requirement",
        "platform_id": identifier,
        "decision": "plan", "reason": "test",
        "tasks": [{"key": "t1", "title": "test task",
                   "body": "## 目标\ntest\n\n## 验收条件\n- test\n",
                   "assumptions": ["需求信息完整，无需额外假设"],
                   "actions": ["write_repo"],
                   "skill": "talos-code-demo",
                   "bindings": {"repo": "https://gitlab.example.com/team/a.git"},
                   "depends_on": [], "priority": None, "max_retries": 2}],
    }


class TestR17ContentFingerprint:
    """R17: content fingerprint replaces updatedAt for replan decisions."""

    # ── (a) writeback doesn't change fingerprint → no replan ──────────

    def test_a_writeback_does_not_trigger_replan(self, tmp_path):
        """Scheduler writes comment+label (updating updatedAt), but the
        content fingerprint is unchanged → two ticks, model_call=0.

        On old code (with _is_updated_after), this REDS because the
        updatedAt moves past placeholder.created_at → replan.
        """
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()

        # Requirement with no repo link (needs human → placeholder created)
        req = _make_requirement("XN3RJ-FP1", "指纹测试A", repo_url=None,
                                updated_at="2026-09-29T10:00:00Z")

        # Compute the fingerprint that the scheduler would write
        from talos.scheduler.envelope import compute_fingerprint
        fp = compute_fingerprint(req)

        # Pre-create a placeholder WITH the fingerprint comment
        _insert_placeholder_with_fingerprint(db_path, "XN3RJ-FP1", fp)

        # Now simulate: Flow returns the same requirement but with a much
        # newer updatedAt (as if the scheduler's own writeback refreshed it)
        req_after_writeback = _make_requirement(
            "XN3RJ-FP1", "指纹测试A", repo_url=None,
            updated_at="2026-10-26T05:21:04Z"  # much later
        )
        fake_client.set_issues([req_after_writeback])

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return _plan_decision("XN3RJ-FP1")

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code",
                 "requires": ["repo"], "deliverables": ["git_branch"],
                 "verification_source": "none", "credentials": []},
            ]),
            patch("talos.scheduler.loop._replay_writebacks", lambda c, p: None),
            patch("talos.scheduler.loop._check_delivered", lambda c: None),
            patch("talos.scheduler.loop.get_triage_tasks", lambda: []),
            patch("talos.scheduler.loop.get_blocked_tasks", lambda: []),
            patch("talos.scheduler.loop.requirements_all_done", lambda p: False),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            # Tick 1: should see same fingerprint, skip (no replan)
            tick(fake_client)
            assert call_count[0] == 0, \
                f"tick 1: model should NOT be called (same fingerprint), got {call_count[0]}"

            # Tick 2: still same fingerprint, still skip
            tick(fake_client)
            assert call_count[0] == 0, \
                f"tick 2: model should NOT be called (same fingerprint), got {call_count[0]}"
        finally:
            for p in patches:
                p.stop()

    # ── (b) content changes → fingerprint changes → replan ────────────

    def test_b_content_change_triggers_replan(self, tmp_path):
        """Human adds a "仓库" external link → fingerprint changes →
        archive placeholder, re-plan, model_call=1.
        """
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()

        # Original requirement: no repo link
        req_original = _make_requirement("XN3RJ-FP2", "指纹测试B", repo_url=None)
        from talos.scheduler.envelope import compute_fingerprint
        fp_original = compute_fingerprint(req_original)

        # Pre-create placeholder with original fingerprint
        _insert_placeholder_with_fingerprint(db_path, "XN3RJ-FP2", fp_original)

        # Now the requirement has a repo link added by a human
        repo_url = "https://hgit.haier.net/S05190/talos-pilot"
        req_with_repo = _make_requirement(
            "XN3RJ-FP2", "指纹测试B", repo_url=repo_url
        )
        fake_client.set_issues([req_with_repo])

        # Decision with bindings matching the requirement's repo url (V6)
        decision = {
            "schema": 1, "event": "new_requirement",
            "platform_id": "XN3RJ-FP2",
            "decision": "plan", "reason": "test",
            "tasks": [{"key": "t1", "title": "test task",
                       "body": "## 目标\ntest\n\n## 验收条件\n- test\n",
                       "assumptions": ["需求信息完整，无需额外假设"],
                       "actions": ["write_repo"],
                       "skill": "talos-code-demo",
                       "bindings": {"repo": repo_url},
                       "depends_on": [], "priority": None, "max_retries": 2}],
        }

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return decision

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code",
                 "requires": ["repo"], "deliverables": ["git_branch"],
                 "verification_source": "none", "credentials": []},
            ]),
            patch("talos.scheduler.loop._replay_writebacks", lambda c, p: None),
            patch("talos.scheduler.loop._check_delivered", lambda c: None),
            patch("talos.scheduler.loop.get_triage_tasks", lambda: []),
            patch("talos.scheduler.loop.get_blocked_tasks", lambda: []),
            patch("talos.scheduler.loop.requirements_all_done", lambda p: False),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            tick(fake_client)

            # Model should be called once (re-plan due to fingerprint change)
            assert call_count[0] == 1, \
                f"model should be called once (fingerprint changed), got {call_count[0]}"

            # Placeholder should be archived
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            ph = conn.execute(
                "SELECT status FROM tasks WHERE idempotency_key = 'XN3RJ-FP2#0'"
            ).fetchone()
            assert ph is not None, "placeholder should exist"
            assert ph["status"] == "archived", \
                f"placeholder should be archived, got {ph['status']}"

            # New task #1 should be created
            t1 = conn.execute(
                "SELECT id, title FROM tasks WHERE idempotency_key = 'XN3RJ-FP2#1'"
            ).fetchone()
            assert t1 is not None, "new task #1 should be created"
            conn.close()
        finally:
            for p in patches:
                p.stop()

    # ── (c) old placeholder without fingerprint → write, don't replan ──

    def test_c_old_placeholder_no_fingerprint_writes_only(self, tmp_path):
        """Old placeholder (pre-R17) has no fingerprint comment →
        first tick writes fingerprint, does NOT replan, model_call=0.

        On old code, this REDS because there's no fingerprint-writing
        path — the old code either replans (if updatedAt > created_at)
        or skips entirely.
        """
        db_path = _setup_test_db(tmp_path)
        fake_client = FakeFlowClient()

        # Requirement with no repo link
        req = _make_requirement("XN3RJ-FP3", "指纹测试C", repo_url=None)

        # Pre-create a placeholder WITHOUT any fingerprint comment
        _insert_placeholder(db_path, "XN3RJ-FP3")

        fake_client.set_issues([req])

        call_count = [0]
        def counting_model(env, retry_error=None):
            call_count[0] += 1
            return _plan_decision("XN3RJ-FP3")

        patches = [
            patch("talos.scheduler.constants.KANBAN_DB", db_path),
            patch("talos.scheduler.board.KANBAN_DB", db_path),
            patch("talos.scheduler.flow.SchedulerFlowClient", lambda: fake_client),
            patch("talos.scheduler.loop.call_model", counting_model),
            patch("talos.scheduler.loop.get_roster", lambda: [
                {"name": "talos-code-demo", "description": "code",
                 "requires": ["repo"], "deliverables": ["git_branch"],
                 "verification_source": "none", "credentials": []},
            ]),
            patch("talos.scheduler.loop._replay_writebacks", lambda c, p: None),
            patch("talos.scheduler.loop._check_delivered", lambda c: None),
            patch("talos.scheduler.loop.get_triage_tasks", lambda: []),
            patch("talos.scheduler.loop.get_blocked_tasks", lambda: []),
            patch("talos.scheduler.loop.requirements_all_done", lambda p: False),
        ]
        for p in patches:
            p.start()
        try:
            from talos.scheduler.loop import tick

            tick(fake_client)

            # Model should NOT be called (just write fingerprint)
            assert call_count[0] == 0, \
                f"model should NOT be called (just write fingerprint), got {call_count[0]}"

            # Placeholder should NOT be archived
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            ph = conn.execute(
                "SELECT status FROM tasks WHERE idempotency_key = 'XN3RJ-FP3#0'"
            ).fetchone()
            assert ph is not None, "placeholder should exist"
            assert ph["status"] != "archived", \
                f"placeholder should NOT be archived, got {ph['status']}"

            # A fingerprint comment should have been written
            comments = conn.execute(
                "SELECT body FROM task_comments WHERE task_id = "
                "(SELECT id FROM tasks WHERE idempotency_key = 'XN3RJ-FP3#0')"
            ).fetchall()
            fp_comments = [c["body"] for c in comments
                          if c["body"].startswith("[调度器] 需求指纹 ")]
            assert len(fp_comments) >= 1, \
                f"should have 1+ fingerprint comment, got {len(fp_comments)}"
            conn.close()
        finally:
            for p in patches:
                p.stop()

    # ── (d) fingerprint computation is deterministic ──────────────────

    def test_d_fingerprint_deterministic(self):
        """Same requirement → same fingerprint. Different → different."""
        from talos.scheduler.envelope import compute_fingerprint

        req1 = _make_requirement("XN3RJ-FP4", "test", repo_url="https://a.git")
        req2 = _make_requirement("XN3RJ-FP4", "test", repo_url="https://a.git")
        assert compute_fingerprint(req1) == compute_fingerprint(req2)

        req3 = _make_requirement("XN3RJ-FP4", "test", repo_url="https://b.git")
        assert compute_fingerprint(req1) != compute_fingerprint(req3)

    # ── (e) fingerprint excludes updatedAt ─────────────────────────────

    def test_e_fingerprint_excludes_updated_at(self):
        """Fingerprint should not change when only updatedAt changes."""
        from talos.scheduler.envelope import compute_fingerprint

        req1 = _make_requirement("XN3RJ-FP5", "test", updated_at="2026-01-01T00:00:00Z")
        req2 = _make_requirement("XN3RJ-FP5", "test", updated_at="2026-10-26T05:21:04Z")
        assert compute_fingerprint(req1) == compute_fingerprint(req2), \
            "fingerprint must not change when only updatedAt changes"
