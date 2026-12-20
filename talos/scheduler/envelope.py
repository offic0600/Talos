"""Input envelope assembly (提示词 v1 §2, 设计 §4).

Builds the JSON sent to the LLM: requirement snapshot + bindings + roster +
existing tasks. The scheduler loop calls this before invoking the model.
"""
from __future__ import annotations

from typing import Any, Optional

from talos.scheduler.constants import SCHEDULER_AUTHOR


def build_envelope(
    *,
    event: str,
    requirement: dict[str, Any],
    bindings: dict[str, str],
    roster: list[dict],
    existing_tasks: list[dict],
    blocked: Optional[dict] = None,
    proposal: Optional[dict] = None,
    delivery: Optional[dict] = None,
    rejection: Optional[dict] = None,
) -> dict[str, Any]:
    """Build the input envelope for the LLM (提示词 v1 §2).

    The envelope is a plain dict that will be serialized to JSON and sent
    as the user message. Design §4 increments:
    - bindings keys: repo, tenant, platform_id, platform_url (fixed)
    - attachments: exclude text/uri-list (that's external links)
    - roster: from SKILL.md frontmatter, requires minus {branch, workdir, upstream}
      also minus {platform_id, platform_url, tenant} (shell provides those)
    """
    envelope: dict[str, Any] = {
        "schema": 1,
        "event": event,
        "requirement": {
            "platform_id": requirement.get("identifier", ""),
            "title": requirement.get("title", ""),
            "description": requirement.get("description", ""),
            "acceptance": requirement.get("acceptance"),
            "attachments": _filter_attachments(requirement.get("attachments", [])),
            "comments": requirement.get("comments", []),
            "priority": requirement.get("priority"),
            "due": requirement.get("dueDate") or requirement.get("due"),
            "created_at": requirement.get("createdAt", ""),
            "project": requirement.get("project", {}).get("identifier", "")
                       if isinstance(requirement.get("project"), dict)
                       else str(requirement.get("project", "")),
            "tenant": bindings.get("tenant", ""),
            "bindings": bindings,
        },
        "roster": roster,
        "existing_tasks": existing_tasks,
    }

    if blocked:
        envelope["blocked"] = blocked
    if proposal:
        envelope["proposal"] = proposal
    if delivery:
        envelope["delivery"] = delivery
    if rejection:
        envelope["rejection"] = rejection

    return envelope


def _filter_attachments(attachments: list[dict]) -> list[dict]:
    """Exclude text/uri-list attachments (those are external links, design §4).

    Also truncate text excerpts to 4000 chars.
    """
    result = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        if att.get("contentType") == "text/uri-list":
            continue
        # Truncate excerpt
        filtered = dict(att)
        if "excerpt" in filtered and isinstance(filtered["excerpt"], str):
            filtered["excerpt"] = filtered["excerpt"][:4000]
        result.append(filtered)
    return result


def compute_fingerprint(requirement: dict[str, Any]) -> str:
    """Compute content fingerprint of a requirement (v1.4 §3.3 R17).

    Takes title, description, and attachments (title/url/contentType, sorted
    by url) to produce canonical JSON, then returns sha256 hex digest.

    Comments, labels, status, updatedAt do NOT participate — so the scheduler's
    own writeback (which刷新 updatedAt) cannot trigger a replan.
    """
    import hashlib
    import json as _json

    title = requirement.get("title", "")
    description = requirement.get("description", "")

    # Extract attachment fields, sorted by url
    attachments = requirement.get("attachments", [])
    att_list = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        att_list.append({
            "title": att.get("title", ""),
            "url": att.get("url", ""),
            "contentType": att.get("contentType", ""),
        })
    att_list.sort(key=lambda a: a["url"])

    canonical = _json.dumps({
        "title": title,
        "description": description,
        "attachments": att_list,
    }, ensure_ascii=False, sort_keys=True)

    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def extract_bindings(requirement: dict[str, Any], team: str) -> dict[str, str]:
    """Extract binding values from a Flow issue (设计 §3.2).

    - repo: from attachments where contentType=text/uri-list AND title=「仓库」
    - tenant: from team parameter
    - platform_id: from identifier
    - platform_url: from url field
    """
    bindings: dict[str, str] = {}

    # repo ← attachments with contentType=text/uri-list, title=「仓库」
    # list_issues returns contentType="text/uri-list"; get_issue returns contentType=null.
    # Attachments must come from list_issues (design v1.4 §3.2/R19).
    repo_urls: set[str] = set()
    for att in requirement.get("attachments", []):
        if not isinstance(att, dict):
            continue
        if att.get("contentType") == "text/uri-list" and att.get("title") == "仓库":
            url = att.get("url", "")
            if url:
                repo_urls.add(url)

    # Deduplicate: same url multiple times → one; different urls → no repo
    if len(repo_urls) == 1:
        bindings["repo"] = repo_urls.pop()
    # len == 0 → no repo (智能体判缺绑定)
    # len > 1 → ambiguous, don't set repo

    # tenant
    bindings["tenant"] = team

    # platform_id
    bindings["platform_id"] = requirement.get("identifier", "")

    # platform_url
    platform_url = requirement.get("url", "")
    if platform_url:
        bindings["platform_url"] = platform_url

    return bindings
