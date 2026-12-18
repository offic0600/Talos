"""子任务继承父任务的需求绑定（实测 X9EZE-32054）。

执行单元把已完成的步骤写进 result.json 的 subtasks，执行器把它们建成
triage 事项。原实现只写 proposal_of，调度器读不到需求编号，每半分钟
记一条警告，三条提案永远不会被处理。

行为契约：
  1. 父任务绑定块有 platform_id/platform_url/repo/tenant 时，子任务正文
     的 ---talos--- 块包含这四个字段和 proposal_of（字段顺序固定）。
  2. 父任务没有绑定块时，只写 proposal_of，不抛错。
  3. 父任务读不到时，同样只写 proposal_of，不抛错。
"""
from __future__ import annotations

import pytest

from talos.executor.adjudicate import Verdict
from talos.executor.declarations import parse_binding_block
from talos.executor.finalize import _create_subtasks

PARENT_BINDINGS = {
    "platform_id": "X9EZE-32054",
    "platform_url": "https://aidp.example/haier/issue/X9EZE-32054",
    "repo": "https://hgit.haier.net/S05190/talos-pilot.git",
    "tenant": "S05190",
}

PARENT_BODY = (
    "---talos---\n"
    + "\n".join(f"{k}: {v}" for k, v in PARENT_BINDINGS.items())
    + "\n---\n\n实现需求内容"
)


def _make_verdict():
    return Verdict(
        status="pass",
        subtasks=[{"title": "后续步骤", "body": "待办说明"}],
    )


def _create_and_capture(conn, parent_id):
    captured = []

    def capture_create(conn, **kw):
        captured.append(kw)
        return f"t_child_{len(captured)}"

    from unittest.mock import patch

    with patch("hermes_cli.kanban_db.create_task", side_effect=capture_create), \
         patch("hermes_cli.kanban_db.link_tasks"):
        _create_subtasks(conn, parent_id, _make_verdict())
    return captured


class TestSubtaskInheritsParentBindings:
    def test_child_body_carries_parent_binding_block(self, conn, make_task):
        parent_id = make_task(
            id="t_pbind01", status="running", current_run_id=None,
            body=PARENT_BODY,
        )

        captured = _create_and_capture(conn, parent_id)
        assert len(captured) == 1

        bindings = parse_binding_block(captured[0]["body"])
        assert bindings["platform_id"] == PARENT_BINDINGS["platform_id"]
        assert bindings["platform_url"] == PARENT_BINDINGS["platform_url"]
        assert bindings["repo"] == PARENT_BINDINGS["repo"]
        assert bindings["tenant"] == PARENT_BINDINGS["tenant"]
        assert bindings["proposal_of"] == parent_id

    def test_binding_field_order_is_fixed(self, conn, make_task):
        parent_id = make_task(
            id="t_pbind02", status="running", current_run_id=None,
            body=PARENT_BODY,
        )

        captured = _create_and_capture(conn, parent_id)
        body = captured[0]["body"]
        block = body.split("---talos---", 1)[1].split("\n---", 1)[0]
        lines = [ln.split(":", 1)[0] for ln in block.strip().splitlines()]
        assert lines == ["platform_id", "platform_url", "repo", "tenant", "proposal_of"]

    def test_parent_without_binding_block_only_gets_proposal_of(self, conn, make_task):
        parent_id = make_task(
            id="t_pbind03", status="running", current_run_id=None,
            body="没有绑定块的父任务正文",
        )

        captured = _create_and_capture(conn, parent_id)
        assert len(captured) == 1

        bindings = parse_binding_block(captured[0]["body"])
        assert bindings == {"proposal_of": parent_id}

    def test_missing_parent_only_gets_proposal_of(self, conn):
        captured = _create_and_capture(conn, "t_missing_parent")

        assert len(captured) == 1
        bindings = parse_binding_block(captured[0]["body"])
        assert bindings == {"proposal_of": "t_missing_parent"}
