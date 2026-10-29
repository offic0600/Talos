"""Test that acceptance script build_binding_block() produces valid ---talos--- blocks.

Requirement: all tasks created by run_all.py must carry a ---talos--- binding block
with platform_id, platform_url, tenant; code tasks additionally include repo.
"""
import os
import sys
import pathlib

# Set fake env vars so _config.py doesn't sys.exit
os.environ.setdefault("TALOS_GITLAB_URL", "https://hgit.haier.net")
os.environ.setdefault("TALOS_PILOT_REPO", "https://hgit.haier.net/S05190/talos-pilot.git")
os.environ.setdefault("TALOS_PILOT_PROJECT_ID", "S05190%2Ftalos-pilot")
os.environ.setdefault("TALOS_ACC_RESULTS_FILE", "/tmp/talos_acc_results.jsonl")

# Add repo root to path
_repo_root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_repo_root))


def test_binding_block_has_required_fields():
    """Binding block must contain platform_id, platform_url, tenant."""
    from tests.acceptance.run_all import build_binding_block

    block = build_binding_block(
        platform_id="ACC-TEST-001",
        platform_url="https://example.com/issue/ACC-TEST-001",
        tenant="TEST",
    )
    assert block.startswith("---talos---\n")
    assert "---" in block
    assert "platform_id: ACC-TEST-001" in block
    assert "platform_url: https://example.com/issue/ACC-TEST-001" in block
    assert "tenant: TEST" in block
    assert "repo:" not in block  # no repo for non-code tasks


def test_binding_block_with_repo():
    """Code tasks must include repo in the binding block."""
    from tests.acceptance.run_all import build_binding_block

    block = build_binding_block(
        platform_id="ACC-TEST-002",
        platform_url="https://example.com/issue/ACC-TEST-002",
        tenant="TEST",
        repo="https://gitlab.example.com/group/project.git",
    )
    assert "platform_id: ACC-TEST-002" in block
    assert "platform_url: https://example.com/issue/ACC-TEST-002" in block
    assert "tenant: TEST" in block
    assert "repo: https://gitlab.example.com/group/project.git" in block


def test_binding_block_parses_correctly():
    """The binding block must be parseable by parse_binding_block()."""
    from tests.acceptance.run_all import build_binding_block
    from talos.executor.declarations import parse_binding_block

    block = build_binding_block(
        platform_id="ACC-TEST-003",
        platform_url="https://example.com/issue/ACC-TEST-003",
        tenant="XN3RJ",
        repo="https://hgit.haier.net/S05190/talos-pilot.git",
    )
    body = f"{block}\n\nTask body text here."
    parsed = parse_binding_block(body)
    assert parsed["platform_id"] == "ACC-TEST-003"
    assert parsed["platform_url"] == "https://example.com/issue/ACC-TEST-003"
    assert parsed["tenant"] == "XN3RJ"
    assert parsed["repo"] == "https://hgit.haier.net/S05190/talos-pilot.git"
