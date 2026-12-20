"""停滞检测与平台通知（第 3 阶段）。

纯函数用例覆盖停留起点、状态映射、阈值与分级；集成用例走临时看板库
（真实 schema）与假平台客户端，验证去重、不写看板、失败重试等行为。
"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from talos.policy.delivery_loader import Stagnation, Step, load_delivery_framework
from talos.scheduler import board
from talos.scheduler import constants as sched_constants
from talos.scheduler.stagnation import (
    check_stagnation,
    dwell_seconds,
    find_stagnant,
    reset_notified,
)
from tests.fixtures import SCHEMA_SQL, insert_task

PID = "X9EZE-40001"
BINDING = f"---talos---\nplatform_id: {PID}\ntenant: test\n---\n\n正文"


@pytest.fixture(autouse=True)
def _clean_notified():
    reset_notified()
    yield
    reset_notified()


# ── 纯函数 ───────────────────────────────────────────────────────────────

def _task(**kwargs) -> dict:
    base = {
        "id": "t_stag01",
        "title": "停滞任务",
        "body": BINDING,
        "status": "running",
        "created_at": 1000,
        "started_at": None,
        "last_event_at": None,
        "idempotency_key": f"{PID}#1",
    }
    base.update(kwargs)
    return base


def _framework(on_timeout: str, max_seconds: int = 300, name: str = "规划"):
    step = Step(
        id="planning", name=name, role="planner", entry="e", output="o", exit="x",
        stagnation=Stagnation(max_seconds=max_seconds, on_timeout=on_timeout),
    )

    class _Framework:
        def step(self, step_id: str) -> Step:
            return step

    return _Framework()


class TestDwellSeconds:
    def test_takes_max_of_available_timestamps(self):
        task = _task(created_at=1000, started_at=1200, last_event_at=1250)
        assert dwell_seconds(task, 1300) == 50

    def test_ignores_missing_fields(self):
        assert dwell_seconds(_task(created_at=1000), 1300) == 300
        assert dwell_seconds(
            _task(created_at=None, started_at=1100, last_event_at=None), 1300) == 200

    def test_all_missing_returns_zero(self):
        task = _task(created_at=None, started_at=None, last_event_at=None)
        assert dwell_seconds(task, 1300) == 0


class TestFindStagnant:
    def test_maps_triage_and_running_to_steps(self):
        framework = load_delivery_framework()
        tasks = [
            _task(id="t_triage", status="triage", created_at=0),
            _task(id="t_running", status="running", created_at=0),
        ]
        hits = find_stagnant(tasks, 10000, framework)
        assert {h["task_id"]: h["step_id"] for h in hits} == {
            "t_triage": "planning",
            "t_running": "execution",
        }
        names = {h["task_id"]: h["step_name"] for h in hits}
        assert names == {"t_triage": "规划", "t_running": "执行"}

    @pytest.mark.parametrize("status", ["todo", "blocked", "done", "archived"])
    def test_ignores_other_statuses(self, status):
        framework = load_delivery_framework()
        assert find_stagnant([_task(status=status, created_at=0)], 10000, framework) == []

    def test_threshold_uses_seconds_and_is_inclusive(self):
        framework = _framework("retry_then_human", max_seconds=300)
        task = _task(status="triage", created_at=1000)
        assert find_stagnant([task], 1299, framework) == []  # 差一秒
        hits = find_stagnant([task], 1300, framework)        # 正好等于上限
        assert len(hits) == 1
        assert hits[0]["dwell_seconds"] == 300
        assert hits[0]["limit_seconds"] == 300

    @pytest.mark.parametrize("action,level", [
        ("remind_human", "remind"),
        ("alert", "remind"),
        ("retry_then_human", "escalate"),
        ("fail_validation", "escalate"),
    ])
    def test_level_by_on_timeout(self, action, level):
        task = _task(status="triage", created_at=1000)
        hits = find_stagnant([task], 1300, _framework(action))
        assert hits[0]["level"] == level
        assert hits[0]["on_timeout"] == action

    def test_hit_fields_include_platform_and_title(self):
        task = _task(status="triage", created_at=1000, title="标题甲")
        hit = find_stagnant([task], 1300, _framework("alert"))[0]
        assert hit["platform_id"] == PID
        assert hit["title"] == "标题甲"
        assert hit["step_name"] == "规划"


# ── 集成：临时看板库 + 假平台客户端 ───────────────────────────────────────

class FakeFlowClient:
    def __init__(self):
        self.remote: dict[str, list[dict]] = {}
        self.saved: list[tuple[str, str]] = []
        self.reads: list[str] = []
        self.fail_reads = 0
        self.fail_writes = 0

    def list_comments_sync(self, identifier):
        self.reads.append(identifier)
        if self.fail_reads:
            self.fail_reads -= 1
            raise RuntimeError("read failed")
        return [dict(c) for c in self.remote.get(identifier, [])]

    def save_comment_sync(self, identifier, body):
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("write failed")
        self.saved.append((identifier, body))
        self.remote.setdefault(identifier, []).append({"body": body})


def _make_db(tmp_path):
    db_path = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn, db_path


def _patch_db(monkeypatch, db_path):
    monkeypatch.setattr(sched_constants, "KANBAN_DB", db_path)
    monkeypatch.setattr(board, "KANBAN_DB", db_path)


def _insert_task(conn, *, task_id="t_stag01", status="running", body=BINDING,
                 created_at=None, started_at=None):
    now = int(time.time())
    return insert_task(
        conn,
        id=task_id,
        title="停滞任务",
        status=status,
        body=body,
        created_at=now - 1900 if created_at is None else created_at,
        started_at=now - 1900 if started_at is None else started_at,
    )


def _log_records():
    path = sched_constants.SCHEDULER_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class TestCheckStagnation:
    def test_notifies_once_without_touching_board(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn)
        client = FakeFlowClient()
        framework = load_delivery_framework()

        assert check_stagnation(client, framework) == 1
        assert check_stagnation(client, framework) == 0

        assert len(client.saved) == 1
        platform_id, body = client.saved[0]
        assert platform_id == PID
        assert task_id in body
        assert "执行" in body
        assert "31 分钟" in body   # 1900 秒向下取整
        assert "30 分钟" in body   # planning/execution 上限 1800 秒
        assert len(client.reads) == 1  # 第二次命中走进程内去重，不再读平台

        # 本阶段不写看板评论，也不改状态
        assert conn.execute("SELECT COUNT(*) FROM task_comments").fetchone()[0] == 0
        assert conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()["status"] == "running"

        records = _log_records()
        assert any(r["kind"] == "stagnation_escalate"
                   and r["task_id"] == task_id
                   and r["step"] == "execution"
                   and r["limit_seconds"] == 1800
                   for r in records)

    def test_existing_platform_comment_prevents_duplicate(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn)
        client = FakeFlowClient()
        client.remote[PID] = [
            {"body": f"[Talos] 停滞提醒：任务 {task_id}「停滞任务」在「执行」已停留 31 分钟"}
        ]

        assert check_stagnation(client, load_delivery_framework()) == 0
        assert client.saved == []
        assert any(r["kind"] == "stagnation_skip"
                   and r["task_id"] == task_id
                   and r["reason"] == "already_notified"
                   for r in _log_records())

    def test_write_failure_warns_and_retries_next_cycle(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn)
        client = FakeFlowClient()
        client.fail_writes = 1
        framework = load_delivery_framework()

        assert check_stagnation(client, framework) == 0
        assert client.saved == []
        assert any(r["kind"] == "warn" and task_id in r.get("msg", "")
                   for r in _log_records())

        assert check_stagnation(client, framework) == 1
        assert len(client.saved) == 1
        assert conn.execute("SELECT COUNT(*) FROM task_comments").fetchone()[0] == 0

    def test_read_failure_does_not_write_and_retries(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn)
        client = FakeFlowClient()
        client.fail_reads = 1
        framework = load_delivery_framework()

        assert check_stagnation(client, framework) == 0
        assert client.saved == []
        assert any(r["kind"] == "warn" and task_id in r.get("msg", "")
                   for r in _log_records())

        assert check_stagnation(client, framework) == 1
        assert len(client.saved) == 1

    def test_task_without_platform_id_is_skipped(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn, body="没有绑定块的任务正文")
        client = FakeFlowClient()

        assert check_stagnation(client, load_delivery_framework()) == 0
        assert client.saved == []
        assert client.reads == []
        assert any(r["kind"] == "stagnation_skip"
                   and r["task_id"] == task_id
                   and r["reason"] == "no_platform_id"
                   for r in _log_records())

    def test_no_platform_id_skip_logged_once(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        task_id = _insert_task(conn, body="没有绑定块的任务正文")
        client = FakeFlowClient()
        framework = load_delivery_framework()

        assert check_stagnation(client, framework) == 0
        assert check_stagnation(client, framework) == 0

        skips = [r for r in _log_records()
                 if r["kind"] == "stagnation_skip"
                 and r.get("reason") == "no_platform_id"
                 and r.get("task_id") == task_id]
        assert len(skips) == 1
        assert client.reads == []
        assert client.saved == []

    def test_framework_none_does_nothing(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        _insert_task(conn)
        client = FakeFlowClient()

        assert check_stagnation(client, None) == 0
        assert client.reads == []
        assert client.saved == []

    def test_framework_unavailable_logged_once(self):
        client = FakeFlowClient()

        assert check_stagnation(client, None) == 0
        assert check_stagnation(client, None) == 0

        skips = [r for r in _log_records()
                 if r["kind"] == "stagnation_skip"
                 and r.get("reason") == "framework_unavailable"]
        assert len(skips) == 1
        assert client.reads == []
        assert client.saved == []

    def test_recent_status_event_resets_dwell(self, tmp_path, monkeypatch):
        conn, db_path = _make_db(tmp_path)
        _patch_db(monkeypatch, db_path)
        now = int(time.time())
        task_id = _insert_task(conn, status="triage", created_at=now - 9000,
                               started_at=now - 9000)
        conn.execute(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
            (task_id, "status", now - 50),
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
            (task_id, "heartbeat", now - 10),
        )
        conn.commit()

        candidates = board.get_stagnation_candidates()
        assert len(candidates) == 1
        assert candidates[0]["last_event_at"] == now - 50  # 只认规定事件类型

        client = FakeFlowClient()
        assert check_stagnation(client, load_delivery_framework()) == 0
        assert client.saved == []
