"""回写前核对远端评论，避免断网重试造成重复评论（2026-12-18）。

生产事故（X9EZE-32054）：第一次 save_comment 已在飞书项目写入成功，
但网络中断导致回执丢失，客户端 read 超时后记 writeback_failed；
下一轮重放又写了一遍，事项上出现两条完全相同的评论。

行为契约：
  T1 首次写入抛异常、远端已有同文 → 视为成功，记已回写，不二次发送
  T2 首次写入抛异常、远端无同文 → 维持失败，记 writeback_failed
  T3 存在「待回写」标记的重试、远端已有同文 → 不调用 save_comment
  T4 远端读取失败 → 不误判为已写，继续按原逻辑发送/失败
  T5 list_comments 按 nextCursor 翻页取尽评论
"""

import json

import pytest

from talos.scheduler import writeback as wb
from talos.scheduler.flow import SchedulerFlowClient


PLATFORM_ID = "X9EZE-32054"
TASK_ID = "t1"

PLANNED_BODY = "[Talos] 已规划 1 个任务：任务A (t1)；理由：理由"
NEEDS_HUMAN_BODY = "[Talos] 需人工介入：原因；需要：需要"
DELIVERED_BODY = "[Talos] 已交付：附件: spec.md"

CASES = [
    (
        "planned",
        lambda c: wb.writeback_planned(
            c, PLATFORM_ID, TASK_ID,
            [{"title": "任务A", "task_id": "t1"}], "理由",
        ),
        PLANNED_BODY,
        PLATFORM_ID,
    ),
    (
        "needs_human",
        lambda c: wb.writeback_needs_human(
            c, PLATFORM_ID, TASK_ID, summary="原因", needed="需要",
        ),
        NEEDS_HUMAN_BODY,
        PLATFORM_ID,
    ),
    (
        "blocked",
        lambda c: wb.writeback_blocked(
            c, PLATFORM_ID, TASK_ID, event_id="e1",
            summary="原因", needed="需要",
        ),
        NEEDS_HUMAN_BODY,
        "e1",
    ),
    (
        "delivered",
        lambda c: wb.writeback_delivered(
            c, PLATFORM_ID, TASK_ID,
            [{"kind": "platform_attachment", "name": "spec.md"}],
        ),
        DELIVERED_BODY,
        PLATFORM_ID,
    ),
]


def _ok(payload):
    class B:
        text = payload
        type = "text"
        annotations = None
        meta = None

    class R:
        content = [B()]
        is_error = False
        structuredContent = None
        meta = None

    return R()


class FakeFlow:
    """假的 Flow 客户端；远端评论用内存列表模拟。"""

    def __init__(self, remote_bodies=(), fail_write=False, fail_list=False):
        self.remote = [{"body": b} for b in remote_bodies]
        self.fail_write = fail_write
        self.fail_list = fail_list
        self.save_calls = []
        self.list_calls = 0

    def save_comment_sync(self, identifier, body):
        self.save_calls.append((identifier, body))
        if self.fail_write:
            raise RuntimeError("read timeout")
        self.remote.append({"body": body})
        return {"id": "comment_1"}

    def list_comments_sync(self, identifier):
        self.list_calls += 1
        if self.fail_list:
            raise RuntimeError("network down")
        return list(self.remote)

    def add_issue_label_sync(self, identifier, label):
        return {"id": identifier}

    def create_issue_label_sync(self, name):
        return {"id": "label_1"}

    def remove_issue_label_sync(self, identifier, label):
        return {"id": identifier}

    def set_issue_state_sync(self, identifier, state):
        return {"id": identifier}


def _patch_board(monkeypatch, pending=None):
    """隔离看板状态，并记录已回写/待回写/日志事件。"""
    state = {
        "done": False,
        "done_calls": [],
        "pending_calls": [],
        "events": [],
    }

    monkeypatch.setattr(wb, "has_writeback_marker", lambda *a: state["done"])

    def _record_done(task_id, kind, key):
        state["done"] = True
        state["done_calls"].append((task_id, kind, key))

    monkeypatch.setattr(wb, "_record_writeback", _record_done)
    monkeypatch.setattr(
        wb, "_record_pending_writeback",
        lambda task_id, kind, key, body: state["pending_calls"].append(
            (task_id, kind, key, body)
        ),
    )
    monkeypatch.setattr(
        wb, "_get_pending_writeback",
        lambda task_id, kind, key: pending,
    )
    monkeypatch.setattr(
        wb, "log_event",
        lambda kind, **kw: state["events"].append((kind, kw)),
    )
    monkeypatch.setattr(wb, "FLOW_STATE_WRITE", False)
    return state


def _events(state, kind):
    return [kw for k, kw in state["events"] if k == kind]


# ── T1：首次写入抛异常，远端已有同文 → 成功且不再发送 ─────────────────────

@pytest.mark.parametrize("kind,invoke,body,key", CASES)
def test_write_failure_but_remote_has_comment_recovers(
    monkeypatch, kind, invoke, body, key,
):
    state = _patch_board(monkeypatch, pending=None)
    client = FakeFlow(remote_bodies=[body], fail_write=True)

    assert invoke(client) is True

    assert len(client.save_calls) == 1, "只应尝试发送一次，不得二次发送"
    assert state["done_calls"] == [(TASK_ID, kind, key)], "应记已回写"
    assert not _events(state, "writeback_failed")
    assert _events(state, "writeback_ok")[-1].get("recovered") is True


# ── T2：首次写入抛异常、远端无同文 → 维持失败 ─────────────────────────────

@pytest.mark.parametrize("kind,invoke,body,key", CASES)
def test_write_failure_and_remote_empty_stays_failed(
    monkeypatch, kind, invoke, body, key,
):
    state = _patch_board(monkeypatch, pending=None)
    client = FakeFlow(remote_bodies=[], fail_write=True)

    assert invoke(client) is False

    assert state["done_calls"] == [], "不得记已回写"
    assert len(client.save_calls) == 1
    assert _events(state, "writeback_failed")


# ── T3：重试路径远端已有同文 → 不调用 save_comment ────────────────────────

@pytest.mark.parametrize("kind,invoke,body,key", CASES)
def test_retry_with_remote_comment_skips_save(
    monkeypatch, kind, invoke, body, key,
):
    state = _patch_board(monkeypatch, pending=body)
    client = FakeFlow(remote_bodies=[body], fail_write=True)

    assert invoke(client) is True

    assert client.save_calls == [], "远端已有同文时不得再次发送"
    assert state["done_calls"] == [(TASK_ID, kind, key)]
    assert _events(state, "writeback_ok")[-1].get("recovered") is True


# ── T4：远端读取失败 → 按原逻辑继续发送/失败 ──────────────────────────────

def test_remote_check_failure_falls_through_to_send(monkeypatch):
    body = PLANNED_BODY
    state = _patch_board(monkeypatch, pending=body)
    client = FakeFlow(remote_bodies=[body], fail_write=False, fail_list=True)

    ok = wb.writeback_planned(
        client, PLATFORM_ID, TASK_ID, [{"title": "任务A", "task_id": "t1"}], "理由",
    )

    assert ok is True, "读远端失败不应阻断正常回写"
    assert len(client.save_calls) == 1, "应继续按原逻辑发送"
    assert _events(state, "writeback_failed") == []
    warns = _events(state, "warn")
    assert any(w.get("remote_check_failed") is True for w in warns)


def test_remote_check_failure_and_send_failure_stays_failed(monkeypatch):
    body = PLANNED_BODY
    state = _patch_board(monkeypatch, pending=body)
    client = FakeFlow(remote_bodies=[body], fail_write=True, fail_list=True)

    ok = wb.writeback_planned(
        client, PLATFORM_ID, TASK_ID, [{"title": "任务A", "task_id": "t1"}], "理由",
    )

    assert ok is False, "远端读取失败不能当成已写"
    assert state["done_calls"] == []
    assert _events(state, "writeback_failed")
    warns = _events(state, "warn")
    assert any(w.get("remote_check_failed") is True for w in warns)


# ── T5：list_comments 分页 ───────────────────────────────────────────────

def test_list_comments_follows_next_cursor(monkeypatch):
    calls = []

    async def fake_call_tool(tool_name, arguments):
        calls.append((tool_name, dict(arguments)))
        if "cursor" not in arguments:
            return _ok(json.dumps({
                "items": [{"body": "第一页"}],
                "nextCursor": "cursor-2",
            }))
        return _ok(json.dumps({
            "items": [{"body": "第二页目标正文"}],
            "nextCursor": "",
        }))

    client = SchedulerFlowClient()
    client._call_tool = fake_call_tool

    comments = client.list_comments_sync(PLATFORM_ID)

    bodies = [c.get("body") for c in comments]
    assert bodies == ["第一页", "第二页目标正文"]

    assert calls[0][0] == "list_comments"
    assert calls[0][1] == {"issueId": PLATFORM_ID, "limit": 100}
    assert calls[1][0] == "list_comments"
    assert calls[1][1] == {
        "issueId": PLATFORM_ID, "cursor": "cursor-2", "limit": 100,
    }
