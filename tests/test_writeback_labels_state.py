"""回写标签保留 + 事项状态流转测试（2026-12-07 生产缺陷修复）。

生产事故（X9EZE-31377）：全链路交付后——
  缺陷 A：回写用 save_issue(labels=[...]) 整体覆盖，把用户打的事项类型标签
          （缺陷/IT需求等）和一切业务标签抹掉；交付回写清标签直接写空列表。
  缺陷 B：事项状态全程停在"待规划"，规划→执行→交付状态从不流转
          （FLOW_STATE_WRITE 默认关 + 当时记录的 §8 状态写入问题已不存在，
           实测 save_issue 直接接受 identifier 修改 state）。

行为契约：
  T1 needs_human：加"需人工介入"= 当前标签 ∪ {需人工介入}，不抹原有标签
  T2 blocked：同 T1 合并语义
  T3 delivered：剔除"需人工介入"但保留其他标签（不写空列表）
  T4 planned：成功后事项状态推进为"进行中"
  T5 delivered：成功后事项状态推进为"待验收"
  T6 状态写入失败：回写本身仍算成功（状态降级为警告，不阻断）
"""

import json
from unittest.mock import patch

from talos.scheduler.flow import SchedulerFlowClient
from talos.scheduler.writeback import (
    HUMAN_LABEL,
    writeback_blocked,
    writeback_delivered,
    writeback_needs_human,
    writeback_planned,
)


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


class CallRecorder:
    """记录工具调用；按预设返回结果。

    get_issue 返回真实生产形态（labels 为字符串名列表，2026-12-07
    实测 X9EZE-31377）；另设 dict_labels 开关模拟 list_issues 形态。
    """

    def __init__(self, issue_labels, dict_labels=False):
        self.calls = []
        self.issue_labels = list(issue_labels)
        self.dict_labels = dict_labels

    async def __call__(self, tool_name, args):
        self.calls.append((tool_name, args))
        if tool_name == "get_issue":
            if self.dict_labels:
                labels_payload = [{"name": n} for n in self.issue_labels]
            else:
                labels_payload = list(self.issue_labels)
            return _ok(json.dumps({"id": "issue_1", "identifier": "X-1",
                                   "labels": labels_payload}))
        if tool_name == "save_issue":
            if "labels" in args:
                self.issue_labels = list(args["labels"])
            return _ok(json.dumps({"id": "issue_1"}))
        return _ok(json.dumps({"id": "ok"}))

    def label_writes(self):
        return [args["labels"] for name, args in self.calls
                if name == "save_issue" and "labels" in args]

    def state_writes(self):
        return [args.get("state") for name, args in self.calls
                if name == "save_issue" and "state" in args]


def _client(recorder):
    c = SchedulerFlowClient()
    c._id_cache = {"X-1": "issue_1"}
    c._call_tool = recorder
    return c


def _no_board(monkeypatch):
    monkeypatch.setattr("talos.scheduler.writeback.has_writeback_marker",
                        lambda task_id, kind, pid: False)
    monkeypatch.setattr("talos.scheduler.writeback._record_writeback",
                        lambda task_id, kind, key: None)
    monkeypatch.setattr("talos.scheduler.writeback._record_pending_writeback",
                        lambda task_id, kind, key, body: None)


# ── T1：needs_human 合并标签 ──────────────────────────────────────────────

def test_needs_human_preserves_existing_labels(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷", "S05190"])
    _no_board(monkeypatch)

    ok = writeback_needs_human(_client(rec), "X-1", "t1", "原因", "需要")
    assert ok is True
    writes = rec.label_writes()
    assert writes, "应有标签写入"
    assert HUMAN_LABEL in writes[-1], "需人工介入标签应被加入"
    assert "缺陷" in writes[-1] and "S05190" in writes[-1], "原有标签必须保留"


def test_needs_human_no_duplicate_when_label_present(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷", HUMAN_LABEL])
    _no_board(monkeypatch)

    writeback_needs_human(_client(rec), "X-1", "t1", "原因", "需要")
    writes = rec.label_writes()
    # 已存在时不重复写（零写入），或写入时只含一个
    assert all(w.count(HUMAN_LABEL) == 1 for w in writes), "不应重复添加需人工介入"


# ── T2：blocked 合并标签 ──────────────────────────────────────────────────

def test_blocked_preserves_existing_labels(monkeypatch):
    rec = CallRecorder(issue_labels=["IT需求"])
    _no_board(monkeypatch)

    ok = writeback_blocked(_client(rec), "X-1", "t1", event_id="e1",
                           summary="原因", needed="需要")
    assert ok is True
    writes = rec.label_writes()
    assert set(writes[-1]) == {"IT需求", HUMAN_LABEL}


# ── T3：delivered 剔除需人工但保留其他 ────────────────────────────────────

def test_delivered_removes_only_human_label(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷", HUMAN_LABEL])
    _no_board(monkeypatch)

    ok = writeback_delivered(_client(rec), "X-1", "t1",
                             [{"kind": "platform_attachment", "name": "spec.md"}])
    assert ok is True
    writes = rec.label_writes()
    assert writes, "应有标签写入"
    assert HUMAN_LABEL not in writes[-1], "需人工介入应被移除"
    assert "缺陷" in writes[-1], "类型标签必须保留"
    assert writes[-1] != [], "不允许写空列表整体清空"


def test_delivered_without_human_label_keeps_labels_untouched(monkeypatch):
    """本来就没有需人工介入标签时，不应产生任何标签写入。"""
    rec = CallRecorder(issue_labels=["开发任务"])
    _no_board(monkeypatch)

    writeback_delivered(_client(rec), "X-1", "t1",
                        [{"kind": "platform_attachment", "name": "spec.md"}])
    assert rec.label_writes() == [], "无该标签时不应写标签"


# ── T4/T5：状态流转 ──────────────────────────────────────────────────────

def test_planned_moves_state_to_started(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷"])
    _no_board(monkeypatch)

    ok = writeback_planned(_client(rec), "X-1", "t1",
                           [{"title": "任务A", "task_id": "t1"}], "理由")
    assert ok is True
    assert "进行中" in rec.state_writes(), "规划成功后事项应推进到进行中"


def test_delivered_moves_state_to_review(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷"])
    _no_board(monkeypatch)

    ok = writeback_delivered(_client(rec), "X-1", "t1",
                             [{"kind": "platform_attachment", "name": "spec.md"}])
    assert ok is True
    assert "待验收" in rec.state_writes(), "交付后事项应推进到待验收"


# ── T6：状态写入失败不阻断回写 ────────────────────────────────────────────

def test_state_write_failure_does_not_fail_writeback(monkeypatch):
    rec = CallRecorder(issue_labels=["缺陷"])
    _no_board(monkeypatch)
    client = _client(rec)

    async def fail_state(tool_name, args):
        if tool_name == "save_issue" and "state" in args:
            raise RuntimeError("state write failed")
        return await rec(tool_name, args)

    client._call_tool = fail_state

    ok = writeback_planned(client, "X-1", "t1",
                           [{"title": "任务A", "task_id": "t1"}], "理由")
    assert ok is True, "状态写入失败不应导致回写失败"
