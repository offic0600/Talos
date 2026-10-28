"""Tests: doc-only skills must not show git push as required in context.md.

The talos-doc-demo skill has no git_branch deliverable and no git config
in its frontmatter. But declarations.py L373-377 sets a default git.branch
= "talos/{task_id}", and spawn.py L179 shows "push required: True" (the
default) whenever git.branch is set — even if there are no git_branch
deliverables. This misleads the worker into thinking git push is required.

Fix: only show git branch / push info in context.md when the skill
actually has git_branch deliverables.
"""
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from talos.executor.declarations import Declaration, load_declarations
from talos.executor.spawn import _build_context_md


def _make_task(task_id="t_test123"):
    task = MagicMock()
    task.id = task_id
    task.title = "Write docs"
    task.body = "---talos---\nplatform_id: XN3RJ-90475\n---\n\nWrite a doc"
    task.branch_name = None
    task.tenant = "XN3RJ"
    return task


def _make_decl_doc_only():
    """A declaration like talos-doc-demo: platform_attachment only, no git."""
    decl = Declaration()
    decl.artifacts = [MagicMock(path="/work/docs/spec.md", min_bytes=100)]
    decl.git.branch = ""  # will be set by default logic
    decl.git.require_push = True  # default
    decl.verification = MagicMock(required=False, source="none", timeout_s=900)
    decl.deliverables = [MagicMock(kind="platform_attachment", path="/work/docs/spec.md")]
    decl.credentials = [MagicMock(kind="platform")]
    decl.requires = ["platform_id"]
    decl.skills = ["talos-doc-demo"]
    return decl


def test_doc_only_context_no_git_push_mention():
    """context.md for a doc-only task must NOT mention git push as required."""
    task = _make_task()
    decl = _make_decl_doc_only()

    # Simulate the default branch logic from declarations.py L373-377
    if not decl.git.branch:
        decl.git.branch = f"talos/{task.id}"

    ctx = _build_context_md(task, decl)

    # The context must NOT say "push required: True" when there are no
    # git_branch deliverables
    assert "push required: True" not in ctx, \
        f"context.md incorrectly shows 'push required: True' for a doc-only task.\n" \
        f"Context excerpt:\n{ctx}"
