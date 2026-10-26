"""Test extract_bindings correctly identifies repo from list_issues attachments.

R19 (v1.4 §3.2): External links = attachments where title=「仓库」 AND
contentType=text/uri-list. Attachments come from list_issues (not get_issue,
which returns contentType=null). get_issue is only used to fetch the url field.

Uses real Flow API response data (anonymized) as test material.
"""
from talos.scheduler.envelope import extract_bindings


# Real list_issues attachment format (has contentType="text/uri-list")
LIST_ISSUES_ATTACHMENT = {
    "title": "仓库",
    "url": "https://hgit.haier.net/S05190/talos-pilot",
    "contentType": "text/uri-list",
}

# Real get_issue attachment format (contentType=null) — must NOT be used for repo
GET_ISSUE_ATTACHMENT = {
    "title": "仓库",
    "url": "https://hgit.haier.net/S05190/talos-pilot",
    "contentType": None,
}

# A PDF file attachment titled "仓库" — must NOT be treated as a repo URL
PDF_ATTACHMENT_NAMED_WAREHOUSE = {
    "title": "仓库",
    "url": "https://example.com/files/warehouse-spec.pdf",
    "contentType": "application/pdf",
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


def test_extract_bindings_repo_and_platform_url_both_present():
    """After R19 fix, bindings should have both repo (from list_issues) and platform_url (from get_issue url)."""
    # This is what the requirement looks like after R19 fix in loop.py:
    # list_issues attachments preserved, only 'url' added from get_issue
    requirement = {
        "identifier": "XN3RJ-75754",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-75754",  # from get_issue
        "attachments": [LIST_ISSUES_ATTACHMENT],  # from list_issues (preserved)
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" in bindings, f"repo missing: {bindings}"
    assert "platform_url" in bindings, f"platform_url missing: {bindings}"
    assert bindings["repo"] == "https://hgit.haier.net/S05190/talos-pilot"
    assert bindings["platform_url"] == "https://aidp-test.haier.net/haier/issue/XN3RJ-75754"


def test_extract_bindings_get_issue_format_no_repo():
    """get_issue returns contentType=null — repo should NOT be extracted (R19)."""
    requirement = {
        "identifier": "XN3RJ-75754",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-75754",
        "attachments": [GET_ISSUE_ATTACHMENT],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" not in bindings, \
        f"get_issue attachments (contentType=null) must not yield repo: {bindings}"


def test_extract_bindings_pdf_attachment_not_repo():
    """A file attachment titled '仓库' with contentType=application/pdf is NOT a repo URL.

    On 9e0df07 (which matched on title only), this would incorrectly be treated as repo.
    After R19 fix (requires contentType=text/uri-list), it must not.
    """
    requirement = {
        "identifier": "XN3RJ-99999",
        "url": "https://aidp-test.haier.net/haier/issue/XN3RJ-99999",
        "attachments": [PDF_ATTACHMENT_NAMED_WAREHOUSE],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" not in bindings, \
        f"PDF attachment must not be treated as repo URL: {bindings}"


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
            {"title": "仓库", "url": "https://hgit.haier.net/S05190/repo-a", "contentType": "text/uri-list"},
            {"title": "仓库", "url": "https://hgit.haier.net/S05190/repo-b", "contentType": "text/uri-list"},
        ],
    }
    bindings = extract_bindings(requirement, "XN3RJ")
    assert "repo" not in bindings
