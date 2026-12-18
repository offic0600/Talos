"""任务说明必须写清 subtasks 的含义（实测 X9EZE-32054）。

原说明只列出 subtasks 字段，没有任何语义约束，执行单元把已经完成的
三个步骤也填了进去。现在必须明确：只填未完成、建议后续执行的工作。
"""
from __future__ import annotations

from unittest.mock import MagicMock

from talos.executor.declarations import Declaration
from talos.executor.spawn import _build_context_md

REQUIREMENT = (
    "subtasks 只填本次没有完成、建议后续执行的工作；"
    "已经完成或本次已交付的步骤不要写进来；没有这样的工作就留空数组。"
)


def _task():
    task = MagicMock()
    task.id = "t_instr01"
    task.title = "示例任务"
    task.body = ""
    task.branch_name = None
    task.tenant = ""
    return task


def test_context_md_states_subtasks_meaning():
    ctx = _build_context_md(_task(), Declaration())

    assert REQUIREMENT in ctx


def test_subtasks_requirement_follows_result_json_block():
    ctx = _build_context_md(_task(), Declaration())

    json_close = ctx.rindex("```")
    assert ctx.index(REQUIREMENT) > json_close, "要求应写在 result.json 代码块之后"
