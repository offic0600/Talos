"""Test: scheduler tick event (v1.2 §3.1, E7).

After one tick, scheduler.jsonl must have a tick event with:
duration_ms, planned, human, writebacks_pending.
If tick > 60s, an additional warn event must be logged.
"""
import sqlite3


class TestSchedulerTickEvent:
    def _setup_db(self, tmp_path):
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
            status TEXT, priority INTEGER, created_by TEXT, created_at REAL,
            started_at REAL, completed_at REAL, workspace_kind TEXT,
            workspace_path TEXT, claim_lock TEXT, claim_expires REAL,
            tenant TEXT, result TEXT, idempotency_key TEXT,
            consecutive_failures INTEGER, worker_pid INTEGER,
            last_failure_error TEXT, max_runtime_seconds INTEGER,
            last_heartbeat_at REAL, current_run_id INTEGER,
            workflow_template_id TEXT, current_step_key TEXT,
            skills TEXT, max_retries INTEGER, branch_name TEXT,
            project_id TEXT, model_override TEXT, provider_override TEXT,
            reasoning_effort TEXT, goal_mode INTEGER, goal_max_turns INTEGER,
            session_id TEXT, block_kind TEXT, block_recurrences INTEGER,
            completion_contract TEXT, worker_started_at REAL
        )""")
        conn.execute("""CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, author TEXT, body TEXT, created_at REAL
        )""")
        conn.execute("""CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT, created_at REAL
        )""")
        conn.commit()
        conn.close()
        return str(db_path)

    def test_tick_event_logged(self, tmp_path, monkeypatch):
        """One tick → one tick event with duration_ms, planned, human, writebacks_pending."""
        from talos.scheduler import loop, constants

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)

        log_events = []
        def capture_log(kind, **extra):
            log_events.append({"kind": kind, **extra})
        monkeypatch.setattr(constants, "log_event", capture_log)
        monkeypatch.setattr(loop, "log_event", capture_log)

        class FakeFlowClient:
            _id_cache = {}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return []
            async def get_issue_full(self, identifier):
                return {"identifier": identifier, "id": "issue_x", "url": "https://x"}
            def save_comment_sync(self, identifier, body):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            async def close(self):
                pass

        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)

        loop.tick(FakeFlowClient())

        tick_events = [e for e in log_events if e["kind"] == "tick"]
        assert len(tick_events) >= 1, f"Expected at least 1 tick event, got {len(tick_events)}: {log_events}"
        t = tick_events[0]
        assert "duration_ms" in t, f"tick event missing duration_ms: {t}"
        assert "planned" in t, f"tick event missing planned: {t}"
        assert "human" in t, f"tick event missing human: {t}"
        assert "writebacks_pending" in t, f"tick event missing writebacks_pending: {t}"
