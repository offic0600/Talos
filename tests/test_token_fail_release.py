"""Test that GitLab token mint failure releases the concurrency slot immediately.

P2: When mint_gitlab_token fails, the spawn_fn must return None immediately
(blocking the task), not continue to spawn a container without credentials.
This prevents the concurrency slot from being held for ~3 minutes during
GitLab API retries.
"""
import sys
import pathlib
from unittest.mock import patch, MagicMock

_repo_root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_repo_root))


def test_spawn_returns_none_when_gitlab_token_fails():
    """If mint_gitlab_token returns None, spawn_fn must return None (not spawn)."""
    from talos.executor.spawn import make_spawn_fn
    from talos.executor.credentials import mint_gitlab_token

    # Create a mock task
    task = MagicMock()
    task.id = "t_test_token_fail"
    task.current_run_id = 9999
    task.skills = ["talos-code-demo"]
    task.body = "---talos---\nplatform_id: TEST\nrepo: https://gitlab.example.com/group/project.git\ntenant: TEST\n---\n\nTest task"
    task.tenant = "TEST"
    task.branch_name = None

    spawn_fn = make_spawn_fn()

    # Mock load_declarations to return a valid declaration with gitlab credentials
    mock_decl = MagicMock()
    mock_decl.credentials = [MagicMock(kind="gitlab")]
    mock_decl.requires = ["repo"]
    mock_decl.git.branch = "main"
    mock_decl.verification.required = False
    mock_decl.verification.timeout_s = 0

    # Patch all the external calls
    with patch("talos.executor.spawn.load_declarations", return_value=mock_decl), \
         patch("talos.executor.spawn.mint_credentials", return_value={}), \
         patch("talos.executor.spawn._build_context_md", return_value="context"), \
         patch("talos.executor.spawn._generate_container_config"), \
         patch("talos.executor.spawn._build_docker_command", return_value=["echo"]), \
         patch("talos.executor.spawn.start_sentinel") as mock_sentinel, \
         patch("talos.executor.spawn.log_event"):
        
        result = spawn_fn(task, "/tmp/test-workspace")

    # spawn_fn must return None (no sentinel started)
    assert result is None, \
        f"Expected None when token mint fails, got {result}"
    # start_sentinel must NOT be called
    mock_sentinel.assert_not_called(), \
        "start_sentinel should not be called when credentials are missing"


def test_spawn_blocks_task_when_gitlab_token_fails():
    """When gitlab token mint fails, the task should be blocked (not left running)."""
    from talos.executor.spawn import make_spawn_fn

    task = MagicMock()
    task.id = "t_test_token_fail2"
    task.current_run_id = 9998
    task.skills = ["talos-code-demo"]
    task.body = "---talos---\nplatform_id: TEST\nrepo: https://gitlab.example.com/group/project.git\ntenant: TEST\n---\n\nTest task"
    task.tenant = "TEST"
    task.branch_name = None

    spawn_fn = make_spawn_fn()

    mock_decl = MagicMock()
    mock_decl.credentials = [MagicMock(kind="gitlab")]
    mock_decl.requires = ["repo"]
    mock_decl.git.branch = "main"
    mock_decl.verification.required = False
    mock_decl.verification.timeout_s = 0

    blocked_tasks = []

    # Mock the kanban_db block_task call
    mock_conn = MagicMock()
    mock_conn.__enter__ = MagicMock(return_value=mock_conn)
    mock_conn.__exit__ = MagicMock(return_value=False)

    with patch("talos.executor.spawn.load_declarations", return_value=mock_decl), \
         patch("talos.executor.spawn.mint_credentials", return_value={}), \
         patch("talos.executor.spawn._build_context_md", return_value="context"), \
         patch("talos.executor.spawn._generate_container_config"), \
         patch("talos.executor.spawn._build_docker_command", return_value=["echo"]), \
         patch("talos.executor.spawn.start_sentinel") as mock_sentinel, \
         patch("talos.executor.spawn.log_event"), \
         patch("hermes_cli.kanban_db_connect.connect", return_value=mock_conn), \
         patch("hermes_cli.kanban_db.block_task", side_effect=lambda conn, tid, **kw: blocked_tasks.append(tid)) as mock_block, \
         patch("hermes_cli.kanban_db.add_comment"):
        
        result = spawn_fn(task, "/tmp/test-workspace")

    assert result is None
    mock_sentinel.assert_not_called()
    # Task should be blocked
    assert "t_test_token_fail2" in blocked_tasks, \
        f"Task should be blocked when token mint fails, blocked: {blocked_tasks}"
