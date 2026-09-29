"""Tests for E1: binding block parsing (---talos--- format).

The executor must parse the YAML binding block from task body,
falling back to the legacy `repo:` first-line format.
"""
from __future__ import annotations

from talos.executor.declarations import _extract_repo, parse_binding_block, extract_bindings


class TestBindingBlockParsing:
    """E1: parse ---talos--- binding block from task body."""

    def test_parse_full_binding_block(self):
        """Binding block with all fields parsed correctly."""
        body = (
            "---talos---\n"
            "platform_id: XN3RJ-75754\n"
            "platform_url: https://aidp-test.haier.net/haier/issue/XN3RJ-75754\n"
            "repo: https://hgit.haier.net/S05190/talos-pilot\n"
            "tenant: XN3RJ\n"
            "---\n"
            "\n"
            "## Task body\n"
            "Do the thing."
        )
        bindings = parse_binding_block(body)
        assert bindings["platform_id"] == "XN3RJ-75754"
        assert bindings["platform_url"] == "https://aidp-test.haier.net/haier/issue/XN3RJ-75754"
        assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
        assert bindings["tenant"] == "XN3RJ"

    def test_parse_binding_block_with_proposal_of(self):
        """Binding block with proposal_of field."""
        body = (
            "---talos---\n"
            "platform_id: XN3RJ-75754\n"
            "repo: https://hgit.haier.net/S05190/talos-pilot\n"
            "tenant: XN3RJ\n"
            "proposal_of: t_abc123\n"
            "---\n"
        )
        bindings = parse_binding_block(body)
        assert bindings["proposal_of"] == "t_abc123"

    def test_parse_binding_block_partial(self):
        """Binding block with only some fields."""
        body = (
            "---talos---\n"
            "repo: https://hgit.haier.net/S05190/talos-pilot\n"
            "---\n"
        )
        bindings = parse_binding_block(body)
        assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
        assert "tenant" not in bindings

    def test_no_binding_block_returns_empty(self):
        """No binding block → empty dict."""
        body = "Just a regular task body\nwith no binding block."
        bindings = parse_binding_block(body)
        assert bindings == {}

    def test_extract_repo_from_binding_block(self):
        """_extract_repo reads repo from binding block first."""
        class FakeTask:
            body = (
                "---talos---\n"
                "repo: https://hgit.haier.net/S05190/talos-pilot\n"
                "---\n"
            )
        repo = _extract_repo(FakeTask())
        assert repo == "https://hgit.haier.net/S05190/talos-pilot"

    def test_extract_repo_fallback_to_legacy(self):
        """_extract_repo falls back to legacy `repo:` line when no binding block."""
        class FakeTask:
            body = "repo: https://hgit.haier.net/S05190/talos-pilot\n\nDo stuff."
        repo = _extract_repo(FakeTask())
        assert repo == "https://hgit.haier.net/S05190/talos-pilot"

    def test_extract_repo_no_repo_anywhere(self):
        """No repo in binding block or legacy → empty string."""
        class FakeTask:
            body = "---talos---\ntenant: XN3RJ\n---\n\nNo repo here."
        repo = _extract_repo(FakeTask())
        assert repo == ""

    def test_extract_bindings_full(self):
        """extract_bindings returns all binding fields from task body."""
        class FakeTask:
            body = (
                "---talos---\n"
                "platform_id: XN3RJ-75754\n"
                "platform_url: https://aidp-test.haier.net/haier/issue/XN3RJ-75754\n"
                "repo: https://hgit.haier.net/S05190/talos-pilot\n"
                "tenant: XN3RJ\n"
                "---\n"
            )
            tenant = "XN3RJ"
        bindings = extract_bindings(FakeTask())
        assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
        assert bindings["platform_id"] == "XN3RJ-75754"
        assert bindings["platform_url"] == "https://aidp-test.haier.net/haier/issue/XN3RJ-75754"
        assert bindings["tenant"] == "XN3RJ"
