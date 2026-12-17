"""同一阻塞事件只处理一次：回写完成后不再逐轮调用模型。"""

from __future__ import annotations

import sys
from pathlib import Path

TALOS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TALOS_ROOT))

from talos.scheduler import board, loop


TASK = {
    "id": "t_blocked",
    "title": "被阻塞的任务",
    "body": "---talos---\nplatform_id: X9EZE-99999\n---\n",
}


def _run(monkeypatch, already_written: bool) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(loop, "get_latest_block_event_id", lambda tid: 42)
    monkeypatch.setattr(board, "has_writeback_marker", lambda *a: already_written)
    monkeypatch.setattr(
        loop, "call_model",
        lambda *a, **k: (calls.append(1) or {"_model_unavailable": True}),
    )
    loop.handle_blocked(client=None, task=TASK, roster=[])
    return calls


def test_skips_model_call_after_writeback(monkeypatch):
    assert _run(monkeypatch, already_written=True) == []


def test_calls_model_for_unwritten_event(monkeypatch):
    assert _run(monkeypatch, already_written=False) == [1]
