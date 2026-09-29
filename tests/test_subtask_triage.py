"""Tests for E2: subtask creation as triage with proposal_of binding.

E2 changes:
- Subtasks created with triage=True (not ready)
- Skills NOT passed through (instance-suggested components go to triage)
- Binding block written with proposal_of=<parent_task_id>
- Body ends with "实例建议组件：…" line
- MAX_SUBTASKS (10) limit preserved
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from talos.executor.finalize import _create_subtasks
from talos.executor.adjudicate import Verdict


class TestSubtaskTriageCreation:
    """E2: subtasks created as triage, no skills, proposal_of in binding block."""

    def test_subtask_created_as_triage(self):
        """Subtask should be created with triage=True."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            subtasks=[{"title": "Write tests", "body": "Test the feature"}],
        )
        with patch("hermes_cli.kanban_db.create_task", return_value="t_child1") as mock_create, \
             patch("hermes_cli.kanban_db.link_tasks"):
            _create_subtasks(conn, "t_parent01", verdict)
            assert mock_create.call_args.kwargs.get("triage") is True

    def test_subtask_no_skills_passed(self):
        """Skills should NOT be passed through to create_task."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            subtasks=[{"title": "Write tests", "body": "Test", "skills": ["talos-code-demo"]}],
        )
        with patch("hermes_cli.kanban_db.create_task", return_value="t_child1") as mock_create, \
             patch("hermes_cli.kanban_db.link_tasks"):
            _create_subtasks(conn, "t_parent01", verdict)
            skills = mock_create.call_args.kwargs.get("skills")
            assert not skills, "skills should not be passed through"

    def test_subtask_body_has_proposal_of_binding(self):
        """Body should contain ---talos--- binding block with proposal_of."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            subtasks=[{"title": "Write tests", "body": "Test the feature"}],
        )
        with patch("hermes_cli.kanban_db.create_task", return_value="t_child1") as mock_create, \
             patch("hermes_cli.kanban_db.link_tasks"):
            _create_subtasks(conn, "t_parent01", verdict)
            body = mock_create.call_args.kwargs.get("body", "")
            assert "---talos---" in body
            assert "proposal_of: t_parent01" in body

    def test_subtask_body_has_suggestion_line(self):
        """Body should end with '实例建议组件：' line."""
        conn = MagicMock()
        verdict = Verdict(
            status="pass",
            subtasks=[{"title": "Write tests", "body": "Test", "skills": ["talos-code-demo"]}],
        )
        with patch("hermes_cli.kanban_db.create_task", return_value="t_child1") as mock_create, \
             patch("hermes_cli.kanban_db.link_tasks"):
            _create_subtasks(conn, "t_parent01", verdict)
            body = mock_create.call_args.kwargs.get("body", "")
            assert "实例建议组件：" in body

    def test_max_subtasks_limit_preserved(self):
        """MAX_SUBTASKS (10) limit still enforced."""
        conn = MagicMock()
        many = [{"title": f"Task {i}", "body": f"Body {i}"} for i in range(15)]
        verdict = Verdict(status="pass", subtasks=many)
        with patch("hermes_cli.kanban_db.create_task", side_effect=lambda *a, **kw: f"t_c{kw.get('title','')}") as mock_create, \
             patch("hermes_cli.kanban_db.link_tasks"):
            _create_subtasks(conn, "t_parent01", verdict)
            assert mock_create.call_count == 10
