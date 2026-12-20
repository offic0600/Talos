"""Test: platform_url in binding block comes from Flow get_issue's url field.

list_issues does NOT return 'url'; get_issue DOES.
plan_requirement must fetch full issue to get platform_url.
Binding block must contain platform_url = get_issue's url value.
"""
import sqlite3


class TestPlatformUrlFromFlow:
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

    def test_platform_url_from_get_issue(self, tmp_path, monkeypatch):
        """Binding block platform_url = get_issue's url field."""
        from talos.scheduler import loop, constants

        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(constants, "KANBAN_DB", db_path)

        created_bodies = []
        flow_url = "https://aidp-test.haier.net/haier/issue/XN3RJ-75754"

        class FakeFlowClient:
            _id_cache = {"XN3RJ-75754": "issue_75754"}
            _issue_cache = {}
            async def list_issues_by_state(self, team, state_filter=None):
                return [{"identifier": "XN3RJ-75754", "title": "test",
                         "labels": [{"id": "label_1791618251929638791", "name": "缺陷"}],
                         "description": "test", "id": "issue_75754"}]
            async def get_issue_full(self, identifier):
                return {"identifier": "XN3RJ-75754", "id": "issue_75754",
                        "title": "test", "description": "test",
                        "url": flow_url}
            def save_comment_sync(self, identifier, body):
                pass
            def save_issue_labels_sync(self, identifier, labels):
                pass
            def create_issue_label_sync(self, name):
                pass
            async def close(self):
                pass

        def mock_call_model(env, retry_error=None):
            return {
                "schema": 1, "event": "new_requirement",
                "platform_id": "XN3RJ-75754",
                "decision": "plan", "reason": "test",
                "tasks": [{"title": "test task", "skill": "talos-code-demo",
                           "depends_on": []}],
            }
        monkeypatch.setattr(loop, "call_model", mock_call_model)
        monkeypatch.setattr(loop, "validate", lambda d, e, clarification=None: None)
        monkeypatch.setattr(loop, "board_has_tasks", lambda prefix: False)
        monkeypatch.setattr(loop, "get_roster", lambda: [{"name": "talos-code-demo"}])
        monkeypatch.setattr(loop, "get_triage_tasks", lambda: [])
        monkeypatch.setattr(loop, "get_blocked_tasks", lambda: [])
        monkeypatch.setattr(loop, "requirements_all_done", lambda pid: False)
        monkeypatch.setattr(loop, "_check_delivered", lambda client: None)
        monkeypatch.setattr(loop, "log_event", lambda kind, **kw: None)

        def mock_create_tasks(client, pid, req, decision, bindings, **kwargs):
            binding_lines = ["---talos---"]
            binding_lines.append(f"platform_id: {pid}")
            if "platform_url" in bindings:
                binding_lines.append(f"platform_url: {bindings['platform_url']}")
            if "repo" in bindings:
                binding_lines.append(f"repo: {bindings['repo']}")
            if "tenant" in bindings:
                binding_lines.append(f"tenant: {bindings['tenant']}")
            binding_lines.append("---")
            created_bodies.append("\n".join(binding_lines))
            return []
        monkeypatch.setattr(loop, "_create_tasks", mock_create_tasks)
        monkeypatch.setattr(loop, "writeback_planned", lambda *a, **kw: True)

        loop.tick(FakeFlowClient())

        assert len(created_bodies) > 0, f"No task body created. bodies={created_bodies}"
        body = created_bodies[0]
        assert f"platform_url: {flow_url}" in body, \
            f"platform_url missing from binding block:\n  expected: platform_url: {flow_url}\n  body: {body}"
