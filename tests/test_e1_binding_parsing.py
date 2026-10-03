"""二-2: 执行器从绑定块读出全部键（platform_id、platform_url、tenant、repo）。

设计 E1: 执行器从绑定块读出全部键，交给 I11 必填检查。
旧代码只取 repo、branch、tenant → platform_id 缺失 → 被 I11 挡住（红）。
新代码读出 platform_id → I11 检查通过（绿）。
"""
import pytest
from unittest.mock import MagicMock, patch


class TestExecutorBindingParsing:
    """执行器从绑定块读出 platform_id 等全部键。"""

    def test_platform_id_from_binding_block(self, monkeypatch):
        """绑定块里有 platform_id、组件要求 platform_id 时不被挡住。"""
        from talos.executor import spawn

        # Build a fake task with body containing binding block
        task = MagicMock()
        task.id = "t_test123"
        task.body = "---talos---\nplatform_id: XN3RJ-99999\nrepo: https://hgit.haier.net/S05190/talos-pilot\ntenant: XN3RJ\n---\n\ntest body"
        task.branch_name = None
        task.tenant = "XN3RJ"
        task.skills = '["talos-code-demo"]'
        task.assignee = "default"
        task.idempotency_key = "XN3RJ-99999#1"
        task.max_retries = 2
        task.current_run_id = 1
        task.worker_pid = None
        task.claim_lock = None
        task.workspace_kind = "scratch"
        task.workspace_path = None

        # Mock the skill declaration to require platform_id
        decl = MagicMock()
        decl.requires = ["platform_id"]
        decl.git.branch = "main"
        decl.credentials = []
        decl.deliverables = []
        decl.max_runtime_seconds = 300

        # Extract bindings using the function we want to test
        # We need to test the bindings dict construction in spawn_task
        # Old code: bindings = {"repo": ..., "branch": ..., "tenant": ...}
        # New code: bindings should include platform_id from body

        # Call the internal binding extraction
        # We test the helper function directly if it exists, or test spawn_task
        # For now, test the bindings dict construction logic

        # Simulate what spawn_task does
        repo_url = spawn._extract_repo(task)

        # Old code would do:
        old_bindings = {
            "repo": repo_url,
            "branch": decl.git.branch or "",
            "tenant": getattr(task, "tenant", None) or "",
        }
        old_missing = [name for name in decl.requires if not old_bindings.get(name)]
        assert "platform_id" in old_missing, \
            "旧代码应缺失 platform_id"

        # New code should extract from binding block
        # We test _extract_bindings (the new function to be added)
        new_bindings = spawn._extract_bindings(task.body)
        new_missing = [name for name in decl.requires if not new_bindings.get(name)]
        assert len(new_missing) == 0, \
            f"新代码不应缺失任何绑定参数，缺失: {new_missing}"
        assert new_bindings.get("platform_id") == "XN3RJ-99999", \
            f"platform_id 应为 XN3RJ-99999，实际 {new_bindings.get('platform_id')}"
