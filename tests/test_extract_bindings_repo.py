"""Test extract_bindings correctly extracts repo from get_issue attachments.

Root cause: get_issue returns contentType=null for attachments, while
list_issues returns contentType="text/uri-list". When loop.py merges
get_issue data over list_issues data, the contentType is lost, and
extract_bindings fails to find the repo URL.

This test uses real Flow API response data (anonymized) to verify
extract_bindings works with both list_issues and get_issue formats.
"""
from talos.scheduler.envelope import extract_bindings


# Real list_issues attachment format (has contentType="text/uri-list")
LIST_ISSUES_ATTACHMENT = {
    "title": "仓库",
    "url": "https://hgit.haier.net/S05190/talos-pilot",
    "contentType": "text/uri-list",
}

# Real get_issue attachment format (contentType=null)
GET_ISSUE_ATTACHMENT = {
    "title": "仓库",
    "url": "https://hgit.haier.net/S05190/talos-pilot",
    "contentType": None,
}


def test_extract_bindings_repo_from_list_issues_format():
    """list_issues returns contentType=text/uri-list — repo should be extracted."""
    requirement = {
        "identifier": "XN3RJ-75754",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-75754",
        "attachments": [LIST_ISSUES_ATTACHMENT],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" in bindings, f"repo should be extracted from list_issues format: {bindings}"
    assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"


def test_extract_bindings_repo_from_get_issue_format():
    """get_issue returns contentType=null — repo should still be extracted."""
    requirement = {
        "identifier": "XN3RJ-75754",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-75754",
        "attachments": [GET_ISSUE_ATTACHMENT],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" in bindings, f"repo should be extracted from get_issue format: {bindings}"
    assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"


def test_extract_bindings_repo_and_platform_url_both_present():
    """After get_issue merge, bindings should have both repo and platform_url."""
    # This is the merged requirement (list_issues + get_issue overlay)
    requirement = {
        "identifier": "XN3RJ-75754",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-75754",
        "attachments": [GET_ISSUE_ATTACHMENT],  # get_issue overwrites list_issues
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" in bindings, f"repo missing: {bindings}"
    assert "platform_url" in bindings, f"platform_url missing: {bindings}"
    assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
    assert bindings["platform_url"] == "https://aidp-test.haier.net/haier/issue/XN3RJ-75754"


def test_extract_bindings_no_repo_when_no_warehouse_attachment():
    """No 仓库 attachment → no repo binding (智能体判缺绑定)."""
    requirement = {
        "identifier": "XN3RJ-99999",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-99999",
        "attachments": [],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" not in bindings


def test_extract_bindings_ambiguous_repos():
    """Two different repo URLs → ambiguous, don't set repo."""
    requirement = {
        "identifier": "XN3RJ-99999",
        "attachments": [
            {"title": "仓库", "url": "https://hgit.haier.net/S05190/repo-a", "contentType": None},
            {"title": "仓库", "url": "https://hgit.haier.net/S05190/repo-b", "contentType": None},
        ],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" not in bindings
