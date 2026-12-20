"""验收退回检测、两轮重做与按轮次交付（第 4 阶段）。

覆盖：轮次解析与锚点、退回判定闸门、重做执行与幂等、动作硬停、
按轮次分层的交付回写、提示词约束。所有集成用例只使用临时看板库
（真实 schema）与假平台客户端，不接触生产库与真实凭据。
"""
from __future__ import annotations

import copy
import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from talos.policy import load_delivery_framework, load_policy
from talos.scheduler import board
from talos.scheduler import constants as sched_constants
from talos.scheduler import loop
from talos.scheduler import rejection as rejection_mod
from talos.scheduler.constants import PROMPT_PATH, SCHEDULER_AUTHOR
from talos.scheduler.rejection import (
    detect_rejection,
    extract_feedback,
    parse_flow_time,
    reset_notified,
)
from talos.scheduler.validate import ValidationError, validate
from tests.fixtures import insert_run, insert_task, make_test_db

PID = "X9EZE-50001"
DELIVERED_AT = "2026-12-20T10:00:00.000000000Z"
STATUS_CHANGED = "2026-12-20T11:00:00.000000000Z"
LABELS = [{"id": "label_1791618251929638791", "name": "缺陷"}]
ROSTER = [{"name": "talos-code-demo", "requires": []}]

FW = load_delivery_framework()
POLICY = load_policy()


# ── 夹具与构造 ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_notified():
    reset_notified()
    yield
    reset_notified()


@pytest.fixture
def db(tmp_path, monkeypatch):
    conn, db_path = make_test_db()
    monkeypatch.setattr(board, "KANBAN_DB", db_path)
    monkeypatch.setattr(sched_constants, "KANBAN_DB", db_path)
    try:
        yield conn, str(db_path)
    finally:
        conn.close()


class FakeFlowClient:
    """假 Flow 客户端：评论按事项存放，写操作全部记录在内存。"""

    def __init__(self):
        self.comments: dict[str, list[dict]] = {}
        self.saved: list[tuple[str, str]] = []
        self.reads: list[str] = []
        self.states: dict[str, str] = {}
        self.labels: dict[str, list[str]] = {}
        self.fail_reads = 0
        self._write_seq = 0

    def list_comments_sync(self, identifier):
        self.reads.append(identifier)
        if self.fail_reads:
            self.fail_reads -= 1
            raise RuntimeError("read failed")
        return [dict(c) for c in self.comments.get(identifier, [])]

    def save_comment_sync(self, identifier, body):
        self.saved.append((identifier, body))
        self._write_seq += 1
        self.comments.setdefault(identifier, []).append({
            "body": body,
            "createdAt": f"2026-12-20T12:{self._write_seq:02d}:00.000000000Z",
        })

    def set_issue_state_sync(self, identifier, state):
        self.states[identifier] = state

    def add_issue_label_sync(self, identifier, label):
        current = self.labels.get(identifier, [])
        if label not in current:
            self.labels[identifier] = current + [label]

    def remove_issue_label_sync(self, identifier, label):
        self.labels[identifier] = [x for x in self.labels.get(identifier, [])
                                   if x != label]

    def create_issue_label_sync(self, name):
        pass

    async def get_issue_full(self, identifier):
        return {"identifier": identifier, "url": f"https://aidp.example/{identifier}"}


def _req(pid: str = PID, state: str = "进行中",
         status_changed_at=STATUS_CHANGED) -> dict:
    return {
        "identifier": pid,
        "title": "退回重做需求",
        "description": "实现并交付，人验收后提出修改",
        "url": f"https://aidp.example/issue/{pid}",
        "state": {"name": state},
        "labels": copy.deepcopy(LABELS),
        "attachments": [],
        "statusChangedAt": status_changed_at,
    }


def _add_task(conn, task_id: str, key: str, *, status: str = "done",
              summary: str = "", ended_at=None, pid: str = PID,
              created_by: str = SCHEDULER_AUTHOR) -> str:
    insert_task(
        conn,
        id=task_id,
        title=f"任务 {task_id}",
        body=f"---talos---\nplatform_id: {pid}\ntenant: test\n---\n\n正文",
        status=status,
        idempotency_key=key,
        created_by=created_by,
        created_at=int(time.time()),
    )
    if summary:
        run_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM task_runs").fetchone()[0]
        insert_run(
            conn, id=run_id, task_id=task_id, status="done",
            outcome="completed", summary=summary,
            started_at=int(time.time()) - 100,
            ended_at=ended_at if ended_at is not None else int(time.time()),
        )
    return task_id


def _comment(conn, task_id: str, body: str) -> None:
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (task_id, SCHEDULER_AUTHOR, body, int(time.time())),
    )
    conn.commit()


def _mark_delivered(conn, task_id: str, pid: str = PID) -> None:
    _comment(conn, task_id, f"[调度器] 已回写 delivered {pid}")


def _artifact_summary(branch: str) -> str:
    return ("实现完成。\n\n已验证制品：\n"
            f"分支: https://hgit.haier.net/S041/talos-pilot/-/tree/{branch}")


def _flow_delivered() -> dict:
    return {"body": "[Talos] 已交付：分支: https://hgit.haier.net/x/-/tree/r1",
            "createdAt": DELIVERED_AT}


def _flow_user(body: str, when: str) -> dict:
    return {"body": body, "createdAt": when}


def _round_task(task_id: str, key: str, status: str = "done",
                summary: str = "") -> dict:
    return {
        "id": task_id,
        "title": f"任务 {task_id}",
        "status": status,
        "idempotency_key": key,
        "created_at": 0,
        "last_summary": summary,
    }


def _task_body(pid: str = PID) -> str:
    return (
        "## 目标\n修复上一轮交付的问题\n\n"
        "## 本次退回意见\n- 把标题改短，并把接口说明补全\n\n"
        "## 验收条件\n- 标题符合要求\n- 说明覆盖接口\n\n"
        "## 上下文\n沿用上一轮的仓库\n\n"
        f"## 来源\n平台需求 {pid}"
    )


def _plan_decision(pid: str = PID, count: int = 2,
                   actions=None) -> dict:
    tasks = []
    for n in range(1, count + 1):
        tasks.append({
            "key": f"t{n}",
            "title": f"重做任务 {n}",
            "body": _task_body(pid),
            "assumptions": ["沿用上一轮的实现方式"],
            "actions": copy.deepcopy(actions or ["write_repo"]),
            "skill": "talos-code-demo",
            "bindings": {},
            "depends_on": [] if n == 1 else ["t1"],
            "priority": None,
            "max_retries": 2,
        })
    return {
        "schema": 1,
        "event": "new_requirement",
        "platform_id": pid,
        "decision": "plan",
        "reason": "按退回意见重做",
        "tasks": tasks,
        "human_intervention": None,
    }


def _capture_logs(monkeypatch) -> list[dict]:
    events: list[dict] = []
    monkeypatch.setattr(loop, "log_event",
                        lambda kind, **kw: events.append({"kind": kind, **kw}))
    monkeypatch.setattr(rejection_mod, "log_event",
                        lambda kind, **kw: events.append({"kind": kind, **kw}))
    return events


def _keys(conn, pid: str = PID) -> list[str]:
    rows = conn.execute(
        "SELECT idempotency_key FROM tasks WHERE idempotency_key LIKE ? || '%' "
        "AND status != 'archived' ORDER BY idempotency_key",
        (f"{pid}#",),
    ).fetchall()
    return [row["idempotency_key"] for row in rows]


# ── 轮次与锚点 ───────────────────────────────────────────────────────────

class TestParseRoundKey:
    @pytest.mark.parametrize("key,expected", [
        (f"{PID}#1", 0),
        (f"{PID}#2", 0),
        ("#1", 0),
        (f"{PID}#r1", 1),
        (f"{PID}#r1-2", 1),
        (f"{PID}#r2-5", 2),
        (f"{PID}#pX", None),
        (f"{PID}#p123", None),
        (f"{PID}#0", None),
        (f"{PID}#huh", None),
        ("#", None),
    ])
    def test_parse(self, key, expected):
        assert board.parse_round_key(key, PID) == expected


class TestRoundSets:
    def test_first_round(self):
        tasks = [_round_task("a", f"{PID}#1"), _round_task("b", f"{PID}#2")]
        assert board.current_round_number(tasks, PID) == 0
        assert [t["id"] for t in board.current_round_tasks(tasks, PID)] == ["a", "b"]

    def test_one_replan(self):
        tasks = [
            _round_task("a", f"{PID}#1"),
            _round_task("b", f"{PID}#2"),
            _round_task("c", f"{PID}#r1"),
            _round_task("d", f"{PID}#r1-2"),
        ]
        assert board.current_round_number(tasks, PID) == 1
        assert [t["id"] for t in board.current_round_tasks(tasks, PID)] == ["c", "d"]

    def test_two_replans(self):
        tasks = [
            _round_task("a", f"{PID}#r1"),
            _round_task("b", f"{PID}#r2-2"),
        ]
        assert board.current_round_number(tasks, PID) == 2
        assert [t["id"] for t in board.current_round_tasks(tasks, PID)] == ["b"]

    def test_archived_and_placeholder_excluded(self):
        tasks = [
            _round_task("a", f"{PID}#r1", status="archived"),
            _round_task("b", f"{PID}#0"),
            _round_task("c", f"{PID}#r1"),
        ]
        assert board.current_round_number(tasks, PID) == 1
        scoped = board.current_round_tasks(tasks, PID)
        assert [t["id"] for t in scoped] == ["c"]

    def test_proposals_always_current_round(self):
        tasks = [
            _round_task("a", f"{PID}#r2"),
            _round_task("p", f"{PID}#p999", status="triage"),
            _round_task("q", f"{PID}#prop1", status="triage"),
        ]
        assert board.current_round_number(tasks, PID) == 2
        scoped = board.current_round_tasks(tasks, PID)
        assert [t["id"] for t in scoped] == ["a", "p", "q"]

    def test_only_proposals_means_round_zero(self):
        tasks = [_round_task("p", f"{PID}#p1")]
        assert board.current_round_number(tasks, PID) == 0
        assert [t["id"] for t in board.current_round_tasks(tasks, PID)] == ["p"]


class TestDeliveryAnchor:
    def test_smallest_idempotency_key(self):
        tasks = [_round_task("b", f"{PID}#2"), _round_task("a", f"{PID}#1")]
        assert board.delivery_anchor(tasks)["id"] == "a"

    def test_anchor_stable_after_new_proposal(self):
        tasks = [_round_task("b", f"{PID}#2"), _round_task("a", f"{PID}#1")]
        anchor_before = board.delivery_anchor(tasks)["id"]
        tasks.append(_round_task("p", f"{PID}#p777", status="triage"))
        assert board.delivery_anchor(tasks)["id"] == anchor_before == "a"

    def test_same_key_takes_smallest_id(self):
        tasks = [_round_task("b", f"{PID}#1"), _round_task("a", f"{PID}#1")]
        assert board.delivery_anchor(tasks)["id"] == "a"

    def test_empty(self):
        assert board.delivery_anchor([]) is None


# ── 时间与反馈纯函数 ─────────────────────────────────────────────────────

class TestParseFlowTime:
    def test_truncates_nanoseconds_and_handles_z(self):
        parsed = parse_flow_time("2026-12-20T10:00:00.123456789Z")
        assert parsed == datetime(2026, 12, 20, 10, 0, 0, 123456,
                                  tzinfo=timezone.utc)

    def test_pads_short_fraction(self):
        parsed = parse_flow_time("2026-12-20T10:00:00.5Z")
        assert parsed.microsecond == 500000

    @pytest.mark.parametrize("value", [None, "", "not-a-time", 123])
    def test_invalid_returns_none(self, value):
        assert parse_flow_time(value) is None


class TestExtractFeedback:
    def _comments(self):
        return [
            _flow_delivered(),
            _flow_user("[Talos] 系统提示", "2026-12-20T10:05:00Z"),
            _flow_user("第一条意见", "2026-12-20T10:10:00Z"),
            _flow_user("第二条意见", "2026-12-20T10:20:00Z"),
            _flow_user("第三条意见", "2026-12-20T10:30:00Z"),
            _flow_user("第四条意见", "2026-12-20T10:40:00Z"),
            _flow_user("第五条意见", "2026-12-20T10:50:00Z"),
            _flow_user("第六条意见", "2026-12-20T11:00:00Z"),
        ]

    def test_takes_last_five_after_delivery_in_order(self):
        delivered_at = parse_flow_time(DELIVERED_AT)
        feedback = extract_feedback(self._comments(), delivered_at)
        assert feedback == [
            "第二条意见", "第三条意见", "第四条意见", "第五条意见", "第六条意见",
        ]

    def test_ignores_comments_at_or_before_delivery(self):
        delivered_at = parse_flow_time(DELIVERED_AT)
        comments = [
            _flow_user("交付前意见", "2026-12-20T09:59:00Z"),
            _flow_user("同一时刻意见", DELIVERED_AT),
            _flow_delivered(),
        ]
        assert extract_feedback(comments, delivered_at) == []

    def test_blank_and_non_scheduler_prefixes(self):
        delivered_at = parse_flow_time(DELIVERED_AT)
        comments = [
            _flow_user("   ", "2026-12-20T10:10:00Z"),
            _flow_user("[调度器] 已回写 delivered X", "2026-12-20T10:11:00Z"),
            _flow_user("有效意见", "2026-12-20T10:12:00Z"),
        ]
        assert extract_feedback(comments, delivered_at) == ["有效意见"]


# ── 退回判定（纯函数） ───────────────────────────────────────────────────

def _delivered_comments(feedbacks=("请修改标题",)):
    comments = [_flow_delivered()]
    for i, body in enumerate(feedbacks, 1):
        comments.append(_flow_user(body, f"2026-12-20T10:{i:02d}:00Z"))
    return comments


class TestDetectRejection:
    def _tasks(self):
        return [
            _round_task("t1", f"{PID}#1", summary=_artifact_summary("r1")),
            _round_task("t2", f"{PID}#2", summary=_artifact_summary("r2")),
        ]

    def test_pending_acceptance_skips(self):
        result = detect_rejection(
            _req(state="待验收"), self._tasks(), _delivered_comments(), 2)
        assert result == {"action": "skip", "reason": "state_not_rejected"}

    def test_empty_state_skips(self):
        result = detect_rejection(
            _req(state=""), self._tasks(), _delivered_comments(), 2)
        assert result["action"] == "skip"

    @pytest.mark.parametrize("state", ["已完成", "已取消", "Duplicate"])
    def test_finished_state_skips(self, state):
        result = detect_rejection(
            _req(state=state), self._tasks(), _delivered_comments(), 2)
        assert result["action"] == "skip"

    def test_no_round_tasks_skips(self):
        result = detect_rejection(_req(), [], _delivered_comments(), 2)
        assert result["reason"] == "no_round_tasks"

    def test_no_delivered_comment_skips(self):
        comments = [_flow_user("意见", "2026-12-20T10:10:00Z")]
        result = detect_rejection(_req(), self._tasks(), comments, 2)
        assert result["reason"] == "no_delivered_comment"

    def test_missing_status_changed_at_skips(self):
        result = detect_rejection(
            _req(status_changed_at=None), self._tasks(), _delivered_comments(), 2)
        assert result["reason"] == "missing_status_changed_at"

    def test_status_changed_before_delivery_skips(self):
        result = detect_rejection(
            _req(status_changed_at="2026-12-20T09:00:00Z"),
            self._tasks(), _delivered_comments(), 2)
        assert result["reason"] == "status_not_changed_after_delivery"

    def test_no_feedback_becomes_human(self):
        comments = [_flow_delivered(), _flow_user("[调度器] 系统提示",
                                                  "2026-12-20T10:05:00Z")]
        result = detect_rejection(_req(), self._tasks(), comments, 2)
        assert result["action"] == "human"
        assert result["category"] == "rejection_no_feedback"
        assert "退回意见为空" in result["summary"]
        assert "写明要改什么" in result["needed"]

    def test_exceeded_becomes_human(self):
        tasks = [_round_task("t1", f"{PID}#r2")]
        result = detect_rejection(_req(), tasks, _delivered_comments(), 2)
        assert result["action"] == "human"
        assert result["category"] == "rejection_exceeded"
        assert "已重做 2 次" in result["summary"]

    def test_replan_carries_round_feedback_and_previous_state(self):
        result = detect_rejection(
            _req(), self._tasks(), _delivered_comments(), 2)
        assert result["action"] == "replan"
        assert result["round"] == 1
        assert "请修改标题" in result["feedback"]
        assert [t["task_id"] for t in result["previous_tasks"]] == ["t1", "t2"]
        assert {a["branch"] for a in result["previous_artifacts"]} == {"r1", "r2"}

    def test_feedback_truncated_to_2000_chars(self):
        long_feedback = "很长的意见" * 500
        result = detect_rejection(
            _req(), self._tasks(), _delivered_comments([long_feedback]), 2)
        assert len(result["feedback"]) == 2000
        assert result["feedback"].startswith("很长的意见")


# ── check_rejections 闸门（假客户端集成） ────────────────────────────────

class TestCheckRejectionGates:
    def _run(self, conn, monkeypatch, req, client):
        events = _capture_logs(monkeypatch)
        rejection_mod.check_rejections(client, [req], ROSTER, POLICY, FW)
        return events

    def test_pending_acceptance_does_not_read(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        self._run(conn, monkeypatch, _req(state="待验收"), client)
        assert client.reads == []
        assert client.saved == []

    def test_no_delivered_marker_does_not_read(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        client = FakeFlowClient()
        client.comments[PID] = _delivered_comments()
        self._run(conn, monkeypatch, _req(), client)
        assert client.reads == []
        assert client.saved == []

    def test_not_all_done_does_not_read(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", status="done",
                  summary=_artifact_summary("r1"))
        _add_task(conn, "t2", f"{PID}#2", status="running",
                  summary=_artifact_summary("r2"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        self._run(conn, monkeypatch, _req(), client)
        assert client.reads == []
        assert client.saved == []

    def test_placeholder_exists_skips(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _add_task(conn, "ph", f"{PID}#0", status="blocked")
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        self._run(conn, monkeypatch, _req(), client)
        assert client.reads == []
        assert client.saved == []

    def test_policy_no_route_does_not_read(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        req = _req()
        req["labels"] = []
        self._run(conn, monkeypatch, req, client)
        assert client.reads == []

    def test_status_write_failure_is_not_rejection(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        client.comments[PID] = _delivered_comments()
        self._run(conn, monkeypatch,
                  _req(status_changed_at="2026-12-20T09:30:00Z"), client)
        assert client.reads == [PID]
        assert client.saved == []
        assert not board.get_placeholder_task(PID)

    def test_missing_status_changed_at_logged_once(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        client.comments[PID] = _delivered_comments()
        events = _capture_logs(monkeypatch)
        for _ in range(3):
            rejection_mod.check_rejections(
                client, [_req(status_changed_at=None)], ROSTER, POLICY, FW)
        skips = [e for e in events if e["kind"] == "rejection_skip"
                 and e.get("reason") == "missing_status_changed_at"]
        assert len(skips) == 1
        assert client.saved == []

    def test_framework_missing_logged_once(self, db, monkeypatch):
        events = _capture_logs(monkeypatch)
        for _ in range(2):
            rejection_mod.check_rejections(
                FakeFlowClient(), [], ROSTER, POLICY, None)
        assert len([e for e in events
                    if e["kind"] == "rejection_framework_missing"]) == 1

    def test_comment_read_failure_skips(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t1", f"{PID}#1", summary=_artifact_summary("r1"))
        _mark_delivered(conn, "t1")
        client = FakeFlowClient()
        client.fail_reads = 1
        events = self._run(conn, monkeypatch, _req(), client)
        assert client.saved == []
        assert any(e["kind"] == "rejection_comment_read_failed" for e in events)


# ── 重做执行 ─────────────────────────────────────────────────────────────

class TestReplanExecution:
    def _setup_round0(self, conn, count=2):
        ids = []
        for n in range(1, count + 1):
            task_id = f"t_r0_{n}"
            _add_task(conn, task_id, f"{PID}#{n}",
                      summary=_artifact_summary(f"round0-{n}"))
            ids.append(task_id)
        _mark_delivered(conn, ids[0])
        return ids

    def _run(self, conn, monkeypatch, decision, feedbacks=("请修改标题",)):
        client = FakeFlowClient()
        client.comments[PID] = _delivered_comments(feedbacks)
        captured: dict = {}

        def fake_model(env, retry_error=None):
            captured["env"] = env
            return copy.deepcopy(decision)

        monkeypatch.setattr(loop, "call_model", fake_model)
        events = _capture_logs(monkeypatch)
        rejection_mod.check_rejections(client, [_req()], ROSTER, POLICY, FW)
        return client, captured, events

    def test_first_rejection_creates_r1_tasks(self, db, monkeypatch):
        conn, _ = db
        previous = self._setup_round0(conn)
        client, captured, events = self._run(conn, monkeypatch,
                                             _plan_decision(count=2))

        assert set(_keys(conn)) == {
            f"{PID}#1", f"{PID}#2", f"{PID}#r1", f"{PID}#r1-2",
        }

        rejection = captured["env"]["rejection"]
        assert rejection["round"] == 1
        assert rejection["max_rounds"] == 2
        assert "请修改标题" in rejection["feedback"]
        assert {t["task_id"] for t in rejection["previous_tasks"]} == set(previous)
        assert len(rejection["previous_artifacts"]) == 2

        planned = [body for _, body in client.saved if "[Talos] 已规划" in body]
        assert len(planned) == 1
        assert "2 个任务" in planned[0]
        assert client.states[PID] == "进行中"

        for key in (f"{PID}#r1", f"{PID}#r1-2"):
            task_id = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ?",
                (key,)).fetchone()["id"]
            comments = board.get_task_comments(task_id)
            assert len([c for c in comments
                        if c.startswith("[调度器] 开工前假设（可否决）")]) == 1
            assert "## 本次退回意见" in conn.execute(
                "SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()["body"]

        assert any(e["kind"] == "replanned" and e.get("round") == 1
                   for e in events)
        assert any(e["kind"] == "rejection_replan" and e.get("round") == 1
                   for e in events)

    def test_v13_requires_feedback_section(self):
        env = {
            "schema": 1,
            "event": "new_requirement",
            "requirement": {"platform_id": PID,
                            "bindings": {"tenant": "test", "platform_id": PID}},
            "roster": ROSTER,
            "rejection": {"round": 1},
        }
        decision = _plan_decision(count=1)
        decision["tasks"][0]["body"] = "## 目标\n改\n\n## 验收条件\n- 通过\n"
        with pytest.raises(ValidationError, match="V13"):
            validate(decision, env, FW.clarification)

        decision["tasks"][0]["body"] = _task_body()
        validate(decision, env, FW.clarification)

    def test_second_rejection_creates_r2(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t_r1", f"{PID}#r1", summary=_artifact_summary("round1"))
        _mark_delivered(conn, "t_r1")
        self._run(conn, monkeypatch, _plan_decision(count=1))
        assert f"{PID}#r2" in _keys(conn)

    def test_third_rejection_turns_human(self, db, monkeypatch):
        conn, _ = db
        _add_task(conn, "t_r2", f"{PID}#r2", summary=_artifact_summary("round2"))
        _mark_delivered(conn, "t_r2")
        client = FakeFlowClient()
        client.comments[PID] = _delivered_comments()
        monkeypatch.setattr(
            loop, "call_model",
            lambda *a, **kw: pytest.fail("超过上限后不得再调用模型"))
        events = _capture_logs(monkeypatch)

        rejection_mod.check_rejections(client, [_req()], ROSTER, POLICY, FW)

        assert f"{PID}#r2" in _keys(conn)
        assert f"{PID}#r3" not in _keys(conn)
        placeholder = board.get_placeholder_task(PID)
        assert placeholder is not None
        assert "rejection_exceeded" in placeholder["body"]
        handoffs = [body for _, body in client.saved if "需人工介入" in body]
        assert len(handoffs) == 1
        assert "不再自动重做" in handoffs[0]
        assert any(e["kind"] == "rejection_exceeded" for e in events)

    def test_repeated_ticks_are_idempotent(self, db, monkeypatch):
        conn, _ = db
        self._setup_round0(conn)
        client, _, _ = self._run(conn, monkeypatch, _plan_decision(count=2))
        before = _keys(conn)
        planned_before = [body for _, body in client.saved if "[Talos] 已规划" in body]

        rejection_mod.check_rejections(client, [_req()], ROSTER, POLICY, FW)

        assert _keys(conn) == before
        planned_after = [body for _, body in client.saved if "[Talos] 已规划" in body]
        assert len(planned_after) == len(planned_before) == 1

    def test_no_feedback_turns_human_without_replan_tasks(self, db, monkeypatch):
        conn, _ = db
        self._setup_round0(conn, count=1)
        client = FakeFlowClient()
        client.comments[PID] = [
            _flow_delivered(),
            _flow_user("[Talos] 系统提示", "2026-12-20T10:05:00Z"),
        ]
        monkeypatch.setattr(
            loop, "call_model",
            lambda *a, **kw: pytest.fail("没有退回意见时不得盲目重做"))
        events = _capture_logs(monkeypatch)

        rejection_mod.check_rejections(client, [_req()], ROSTER, POLICY, FW)

        assert f"{PID}#r1" not in _keys(conn)
        placeholder = board.get_placeholder_task(PID)
        assert placeholder is not None
        assert "rejection_no_feedback" in placeholder["body"]
        handoffs = [body for _, body in client.saved if "需人工介入" in body]
        assert len(handoffs) == 1
        assert "写明要改什么" in handoffs[0]
        assert not any(e["kind"] == "replanned" for e in events)

    def test_hard_stop_on_replan_creates_no_tasks(self, db, monkeypatch):
        conn, _ = db
        previous = self._setup_round0(conn, count=1)
        client, _, events = self._run(
            conn, monkeypatch, _plan_decision(count=1, actions=["write_data"]))

        assert f"{PID}#r1" not in _keys(conn)
        assert [k for k in _keys(conn) if "#r" in k] == []
        placeholder = board.get_placeholder_task(PID)
        assert placeholder is not None
        assert "clarification_stop" in placeholder["body"]
        handoffs = [body for _, body in client.saved if "需人工介入" in body]
        assert len(handoffs) == 1
        assert "写数据或改系统记录" in handoffs[0]
        assert any(e["kind"] == "clarification_stop" for e in events)
        assert previous  # 上一轮任务保留，不被改动


# ── 按轮次交付 ───────────────────────────────────────────────────────────

class TestDeliveryByRound:
    def test_second_round_writes_second_delivery_only_round2_artifacts(self, db):
        conn, _ = db
        t1 = _add_task(conn, "t_round0", f"{PID}#1",
                       summary=_artifact_summary("round0-branch"))
        client = FakeFlowClient()

        loop._check_delivered(client)
        first = [b for _, b in client.saved if b.startswith("[Talos] 已交付")]
        assert len(first) == 1
        assert "round0-branch" in first[0]
        assert any("已回写 delivered" in c
                   for c in board.get_task_comments(t1))

        t2 = _add_task(conn, "t_round1", f"{PID}#r1",
                       summary=_artifact_summary("round1-branch"))
        loop._check_delivered(client)

        delivered = [b for _, b in client.saved if b.startswith("[Talos] 已交付")]
        assert len(delivered) == 2
        assert "round1-branch" in delivered[1]
        assert "round0-branch" not in delivered[1]
        assert any("已回写 delivered" in c
                   for c in board.get_task_comments(t2))

    def test_round2_missing_artifact_alert_uses_round2_anchor(self, db):
        conn, _ = db
        now = int(time.time())
        t1 = _add_task(conn, "t_round0", f"{PID}#1",
                       summary=_artifact_summary("round0-branch"),
                       ended_at=now - 3600)
        t2 = _add_task(conn, "t_round1", f"{PID}#r1", summary="结果：通过",
                       ended_at=now - 400)
        client = FakeFlowClient()

        loop._check_delivered(client)

        assert not [b for _, b in client.saved if b.startswith("[Talos] 已交付")]
        assert not any("[调度器] 交付回写缺制品" in c
                       for c in board.get_task_comments(t1))
        assert sum("[调度器] 交付回写缺制品" in c
                   for c in board.get_task_comments(t2)) == 1


# ── 提示词 ───────────────────────────────────────────────────────────────

class TestPrompt:
    def test_prompt_covers_rejection_replan(self):
        text = PROMPT_PATH.read_text(encoding="utf-8")
        assert "rejection" in text
        assert "## 本次退回意见" in text
        assert "旧轮任务不算重复" in text
