"""Test: E5 — container config injects mcp_servers.flow for platform-credentialed tasks.

Verifies that _generate_container_config injects the Flow MCP server section
when the task declaration includes credentials: platform, and omits it otherwise.
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

TALOS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TALOS_ROOT))

HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC", str(Path.home() / ".hermes" / "hermes-agent")))
sys.path.insert(0, str(HERMES_SRC))

from talos.executor.spawn import _generate_container_config
from talos.executor.declarations import Declaration, CredentialSpec


@pytest.fixture
def env_vars(monkeypatch):
    """Set required env vars for config rendering."""
    monkeypatch.setenv("TALOS_MODEL", "test-model")
    monkeypatch.setenv("TALOS_MODEL_PROVIDER", "custom:test")
    monkeypatch.setenv("TALOS_MODEL_PROVIDER_NAME", "test-provider")
    monkeypatch.setenv("TALOS_MODEL_BASE_URL", "https://api.test.com/v1")
    monkeypatch.setenv("TALOS_MODEL_KEY_ENV", "TEST_API_KEY")


def test_config_includes_flow_mcp_for_platform_credentials(tmp_path, env_vars):
    """E5: tasks with credentials: platform get mcp_servers.flow in config."""
    task = MagicMock()
    decl = Declaration(
        skills=["talos-doc-demo"],
        credentials=[CredentialSpec(kind="platform")],
    )

    config_path = _generate_container_config(tmp_path, task, decl)
    content = config_path.read_text()

    assert "mcp_servers:" in content, f"mcp_servers section missing from config:\n{content}"
    assert "flow:" in content, f"flow server missing from mcp_servers:\n{content}"
    assert "auth: oauth" in content, f"auth: oauth missing:\n{content}"
    assert "aidp-test.haier.net/mcp" in content, f"Flow URL missing:\n{content}"


def test_config_omits_flow_mcp_without_platform_credentials(tmp_path, env_vars):
    """E5: tasks without credentials: platform do NOT get mcp_servers.flow."""
    task = MagicMock()
    decl = Declaration(
        skills=["talos-code-demo"],
        credentials=[CredentialSpec(kind="gitlab")],
    )

    config_path = _generate_container_config(tmp_path, task, decl)
    content = config_path.read_text()

    assert "mcp_servers:" not in content, f"mcp_servers should not be in config:\n{content}"
    assert "flow:" not in content, f"flow should not be in config:\n{content}"


def test_config_omits_flow_mcp_when_no_credentials(tmp_path, env_vars):
    """E5: tasks with no credentials at all do NOT get mcp_servers.flow."""
    task = MagicMock()
    decl = Declaration(skills=["talos-code-demo"], credentials=[])

    config_path = _generate_container_config(tmp_path, task, decl)
    content = config_path.read_text()

    assert "mcp_servers:" not in content, f"mcp_servers should not be in config:\n{content}"


def test_config_flow_url_from_env_var(tmp_path, env_vars, monkeypatch):
    """E5: Flow MCP URL can be overridden via TALOS_FLOW_MCP_URL."""
    monkeypatch.setenv("TALOS_FLOW_MCP_URL", "https://custom-mcp.example.com/mcp")
    task = MagicMock()
    decl = Declaration(
        skills=["talos-doc-demo"],
        credentials=[CredentialSpec(kind="platform")],
    )

    config_path = _generate_container_config(tmp_path, task, decl)
    content = config_path.read_text()

    assert "custom-mcp.example.com/mcp" in content, f"Custom URL missing:\n{content}"
