"""GitLab 网页链接不得带 .git 后缀（实测 X9EZE-32054）。

Flow 交付回写里，分支链接曾生成
  https://hgit.haier.net/S05190/talos-pilot.git/-/tree/talos/t_b2da97a9
同一条评论里的流水线链接则是
  https://hgit.haier.net/S05190/talos-pilot/-/pipelines/431446
GitLab 网页路由不接受 .git，链接会 404。

行为契约：
  1. normalize_git_web_url 对带 .git、带末尾斜杠、两者都没有的三种输入
     得到同一个结果；空输入返回空串。
  2. 三处生成点（executor.constants.format_artifact_line、
     executor.finalize._format_comment、scheduler.writeback.writeback_delivered）
     都输出不带 .git 的链接。
"""
from __future__ import annotations

import json
from unittest.mock import patch

from talos.executor.adjudicate import Verdict
from talos.executor.constants import (
    format_artifact_line,
    normalize_git_web_url,
)
from talos.executor.finalize import _format_comment
from talos.scheduler.writeback import writeback_delivered

REPO = "https://hgit.haier.net/S05190/talos-pilot"
BRANCH = "talos/t_b2da97a9"
EXPECTED = f"分支: {REPO}/-/tree/{BRANCH}"


class TestNormalizeGitWebUrl:
    def test_with_git_suffix(self):
        assert normalize_git_web_url(f"{REPO}.git") == REPO

    def test_with_trailing_slash(self):
        assert normalize_git_web_url(f"{REPO}/") == REPO

    def test_with_git_suffix_and_trailing_slash(self):
        assert normalize_git_web_url(f"{REPO}.git/") == REPO

    def test_plain_url_unchanged(self):
        assert normalize_git_web_url(REPO) == REPO

    def test_surrounding_whitespace_stripped(self):
        assert normalize_git_web_url(f"  {REPO}.git  ") == REPO

    def test_empty_input(self):
        assert normalize_git_web_url("") == ""
        assert normalize_git_web_url("   ") == ""

    def test_all_input_forms_produce_same_link(self):
        links = {
            format_artifact_line(
                {"kind": "git_branch", "repo": repo, "branch": BRANCH}
            )
            for repo in (f"{REPO}.git", f"{REPO}/", REPO, f"{REPO}.git/")
        }
        assert links == {EXPECTED}


class TestFormatCommentNormalizesRepo:
    def test_pass_comment_branch_link_has_no_git_suffix(self):
        verdict = Verdict(
            status="pass",
            artifacts=[{"kind": "git_branch", "repo": f"{REPO}.git",
                        "branch": BRANCH}],
            summary="done",
        )
        comment = _format_comment(verdict, "t_x", 1)
        assert EXPECTED in comment
        assert ".git/-/tree/" not in comment


class _CommentRecorder:
    def __init__(self):
        self.comments: list[dict] = []
        self.issue = {"id": "issue_1", "identifier": "X-1", "labels": []}

    async def __call__(self, tool_name, args):
        class _Text:
            text = json.dumps(self.issue)
            type = "text"
            annotations = None
            meta = None

        class _Result:
            content = [_Text()]
            is_error = False
            structuredContent = None
            meta = None

        if tool_name == "get_issue":
            return _Result()
        if tool_name == "save_comment":
            self.comments.append(args)
        return _Result()


def _client(recorder):
    from talos.scheduler.flow import SchedulerFlowClient

    client = SchedulerFlowClient()
    client._id_cache = {"X-1": "issue_1"}
    client._call_tool = recorder
    return client


class TestWritebackDeliveredNormalizesRepo:
    def test_delivered_comment_branch_link_has_no_git_suffix(self, monkeypatch):
        recorder = _CommentRecorder()
        monkeypatch.setattr("talos.scheduler.writeback.has_writeback_marker",
                            lambda task_id, kind, key: False)
        monkeypatch.setattr("talos.scheduler.writeback._record_writeback",
                            lambda task_id, kind, key: None)
        monkeypatch.setattr("talos.scheduler.writeback._record_pending_writeback",
                            lambda task_id, kind, key, body: None)
        monkeypatch.setattr("talos.scheduler.writeback.FLOW_STATE_WRITE", False)

        ok = writeback_delivered(
            _client(recorder), "X-1", "t1",
            [{"kind": "git_branch", "repo": f"{REPO}.git", "branch": BRANCH}],
        )

        assert ok is True
        bodies = [c.get("body", "") for c in recorder.comments]
        assert any(EXPECTED in b for b in bodies), bodies
        assert all(".git/-/tree/" not in b for b in bodies), bodies
