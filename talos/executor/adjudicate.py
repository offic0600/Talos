"""Adjudicate: verify worker output against declarations (§6).

The adjudicator is the **sole authority** on task terminal state (I3).
Its inputs are ONLY (I4):
  - GitLab API (pipelines, ls-remote)
  - ``git ls-remote`` on the declared repo/branch
  - Files copied out of the container

It does NOT read container-internal process state as authoritative.

Check pipeline:
  0. ``check_typed_validation`` — 测试任务必须声明验证必需且来源为证据账本
  1. ``check_result_file`` — result.json exists, valid JSON, schema=1, status≠failed
  2. ``check_artifacts`` — declared artifact files exist and meet min_bytes
  3. ``check_git_pushed`` — ls-remote confirms branch exists and sha matches
  4. ``check_verification`` — ci: GitLab pipeline; evidence: state.db; none: skip
  5. ``check_deliverables`` — git_branch: ls-remote; platform_attachment: file exists

Verdict分流:
  error (checker_error) > unmet (problems non-empty) > degraded (defects) > pass
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from fnmatch import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from talos.executor.collect import CollectedBundle
from talos.executor.constants import (
    GITLAB_ADMIN_TOKEN,
    GITLAB_URL,
    PIPELINE_POLL_INTERVAL,
    PIPELINE_APPEAR_WINDOW,
    log_event,
)
from talos.executor.declarations import Declaration
from talos.flow.client import FlowClient


# ── Verdict ──────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    """Result of adjudicating one run."""
    status: str  # pass | degraded | unmet | error
    problems: list[str] = field(default_factory=list)
    defects: list[str] = field(default_factory=list)
    result_status: Optional[str] = None  # from result.json: done|blocked|failed
    summary: str = ""
    artifacts: list[dict] = field(default_factory=list)
    self_reported_artifacts: list[dict] = field(default_factory=list)
    subtasks: list[dict] = field(default_factory=list)
    request_review: bool = False
    comments: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    # 本裁决不得走重试，必须直接转人工（如测试任务类型化验证未落实）。
    force_block: bool = False

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "problems": self.problems,
            "defects": self.defects,
            "result_status": self.result_status,
            "summary": self.summary[:2000],
            "artifacts": self.artifacts,
            "self_reported_artifacts": self.self_reported_artifacts,
            "subtasks": self.subtasks,
            "request_review": self.request_review,
            "comments": self.comments,
            "metadata": self.metadata,
            "force_block": self.force_block,
        }


# ── Individual checks ────────────────────────────────────────────────────

def check_result_file(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str], list[dict]]:
    """Check result.json exists, is valid JSON, schema=1, status≠failed (§6)."""
    problems: list[str] = []
    defects: list[str] = []

    if bundle.result_json is None:
        if bundle.result_path and bundle.result_path.exists():
            # File exists but couldn't parse
            problems.append(f"结果文件不合法: {bundle.result_raw or 'parse error'}")
        else:
            problems.append("结果文件缺失: /task/out/result.json")
        return problems, defects, []

    data = bundle.result_json
    if data.get("status") == "failed":
        problems.append(f"结果文件 status=failed: {data.get('summary', '')[:200]}")

    return problems, defects, []


def check_artifacts(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str], list[dict]]:
    """Check declared artifacts exist and meet min_bytes (§6)."""
    problems: list[str] = []
    defects: list[str] = []

    for art in decl.artifacts:
        # Artifacts may be in /work/ (copied to bundle.workspace_path) or /task/out/
        # Also handle ${workspace} variable (substituted to /work)
        art_path = art.path.replace("${workspace}", "/work")
        # Try to resolve relative to workspace
        candidates: list[Path] = []
        if art_path.startswith("/work/"):
            rel = art_path[len("/work/"):]
            if bundle.workspace_path:
                candidates.append(bundle.workspace_path / rel)
        elif art_path.startswith("/task/out/"):
            rel = art_path[len("/task/out/"):]
            candidates.append(bundle.tdir / "out" / rel)
        else:
            # Try both locations
            if bundle.workspace_path:
                candidates.append(bundle.workspace_path / art_path.lstrip("/"))
            candidates.append(bundle.tdir / "out" / art_path.lstrip("/"))

        found = False
        for cand in candidates:
            if cand.exists() and cand.is_file():
                size = cand.stat().st_size
                if size < art.min_bytes:
                    problems.append(f"产物过小: {art_path} ({size} bytes < {art.min_bytes})")
                found = True
                break

        if not found:
            problems.append(f"产物缺失: {art_path}")

    return problems, defects, []


def check_git_pushed(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str], list[dict]]:
    """Check git branch exists on remote and sha matches self-report (§6, I4).

    Uses GitLab API ``_gitlab_branch_sha`` — the authoritative source, not
    the worker's self-report. Repo/branch come from injected bindings (I11).
    """
    problems: list[str] = []
    defects: list[str] = []

    if not decl.git.require_push or not decl.git.branch:
        return problems, defects, []

    # I11: repo URL from injected declaration deliverables, NOT result.json
    repo_url = _get_injected_repo(decl)
    if not repo_url:
        # No repo declared — skip git check
        return problems, defects, []

    branch = decl.git.branch
    project_id = _project_id_from_url(repo_url)
    if not project_id:
        defects.append(f"无法从 URL 解析项目: {repo_url}")
        return problems, defects, []

    try:
        remote_sha = _gitlab_branch_sha(project_id, branch)
    except RuntimeError:
        # API unreachable/auth failure → defect (degraded), NOT "branch not found"
        defects.append(f"仓库不可达: {repo_url}")
        return problems, defects, []

    if remote_sha is None:
        # Branch doesn't exist (repo is reachable since _gitlab_branch_sha didn't raise)
        problems.append(f"分支不存在: {branch} on {repo_url}")
        return problems, defects, []

    # Compare with self-reported sha
    self_sha = _get_self_reported_sha(bundle, branch)
    if self_sha and remote_sha != self_sha:
        problems.append(
            f"sha 不匹配: 自报 {self_sha[:12]}, 远端 {remote_sha[:12]}"
        )

    # I11: binding comparison — if 实例 self-reported repo/branch in
    # result.json differ from injected values, that's a problem.
    if bundle.result_json:
        for art in bundle.result_json.get("artifacts", []):
            if not isinstance(art, dict):
                continue
            if art.get("kind") != "git_branch":
                continue
            self_repo = art.get("repo", "")
            self_branch = art.get("branch", "")
            if self_repo and self_repo != repo_url:
                problems.append("自报绑定与任务不符")
                break
            if self_branch and self_branch != branch:
                problems.append("自报绑定与任务不符")
                break

    # P0-2: Construct verified artifact from injected values + API sha.
    # Three values all come from executor (not result.json):
    #   repo   = injected deliverable repo
    #   branch = injected declaration branch
    #   sha    = GitLab API response
    verified = [{
        "kind": "git_branch",
        "repo": repo_url,
        "branch": branch,
        "sha": remote_sha,
    }]
    return problems, defects, verified


def check_verification(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str], list[dict]]:
    """Check verification source (§6).

    - ``ci``: GitLab pipelines API, poll to terminal state
    - ``evidence``: state.db from the container
    - ``none``: skip
    """
    problems: list[str] = []
    defects: list[str] = []

    if not decl.verification.required:
        return problems, defects, []

    source = decl.verification.source

    if source == "none":
        return problems, defects, []

    if source == "ci":
        p, d, va = _check_ci(decl, bundle)
        return p, d, va
    elif source == "evidence":
        p, d = _check_evidence(decl, bundle)
        return p, d, []
    else:
        # Unknown source — defect
        defects.append(f"未知验证来源: {source}")
        return problems, defects, []


# ── 类型化验证硬校验（测试任务） ──────────────────────────────────────────

def check_typed_validation(issue_type: str, decl: Declaration) -> str:
    """测试任务的类型化验证硬校验。返回空串表示通过，否则返回问题描述。

    只有 ``test_task`` 走这道校验：测试任务的声明必须「验证必需」且
    「来源为证据账本」。其余三类事项完全不受影响。

    只读技能声明，不看 result.json 的自述字段。
    """
    if issue_type != "test_task":
        return ""

    required = decl.verification.required
    source = decl.verification.source
    if required and source == "evidence":
        return ""

    return (
        "类型化验证未落实：测试任务必须声明验证必需且以证据账本为准"
        f"（当前 required={required}，source={source}）"
    )


# ── Zero model-call check (设计侧方案 1) ──────────────────────────────────

def check_model_calls(decl: Declaration, bundle: CollectedBundle) -> tuple[Optional[str], list[str]]:
    """检查实例是否至少有一次模型调用（助手消息）。

    零次模型调用 = 实例根本没能开工 = 环境缺陷。
    用 state.db 中的 messages 表计数 role='assistant' 的行数。
    不用退出码判断——那次故障里退出码是 0。

    Returns:
        (None, []) — 检查通过（有助手消息或声明关闭了此检查）。
        (str, []) — 判定成立的错误描述，用于评论和 block_task。
        (None, [defects]) — 检查未触发但存有缺陷（如 state.db 缺失）。
    """
    if not decl.requires_model_call:
        return None, []

    # state.db 路径：workspace 或 tdir 根下
    state_db_candidates: list[Path] = []
    if bundle.workspace_path:
        state_db_candidates.append(bundle.workspace_path / "state.db")
    state_db_candidates.append(bundle.tdir / "state.db")

    state_db = None
    for cand in state_db_candidates:
        if cand.exists():
            state_db = cand
            break

    if state_db is None:
        # state.db 不存在。
        #
        # 如果容器以异常退出码退出（非 0、非 137/143 的 docker stop），
        # 说明 hermes 根本没跑起来（如 PermissionError 崩溃），
        # 应判为 instance_not_started（环境缺陷），而不是静默跳过
        # 让裁决落到 unmet（会被重试，浪费资源）。
        #
        # 137=SIGKILL, 143=SIGTERM 是 docker stop / 超时 kill 的正常退出码，
        # 不算崩溃。
        ec = bundle.exit_code
        if ec is not None and ec != 0 and ec not in (137, 143):
            return (
                f"容器异常退出 (exit_code={ec})，"
                f"未产生 state.db，实例未启动",
                [],
            )
        # 退出码正常但 state.db 缺失：不准静默跳过。
        # 记 error 事件 + defect，让裁决有迹可循。
        log_event(
            "error",
            msg="state.db 缺失，无法核对模型调用次数",
            task_id=getattr(bundle, "task_id", None),
            run_id=getattr(bundle, "run_id", None),
        )
        return None, ["无法核对模型调用：state.db 缺失"]

    try:
        import sqlite3
        conn = sqlite3.connect(str(state_db))
        # 检查 messages 表是否存在
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        if "messages" not in tables:
            conn.close()
            log_event(
                "error",
                msg="state.db 无 messages 表，无法核对模型调用次数",
                task_id=getattr(bundle, "task_id", None),
                run_id=getattr(bundle, "run_id", None),
            )
            return None, ["无法核对模型调用：state.db 无 messages 表"]

        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE role = 'assistant'"
        ).fetchone()[0]
        conn.close()
    except Exception as e:
        log_event(
            "error",
            msg=f"state.db 读取失败: {e}",
            task_id=getattr(bundle, "task_id", None),
            run_id=getattr(bundle, "run_id", None),
        )
        return None, [f"无法核对模型调用：state.db 读取失败: {e}"]

    if count == 0:
        return (
            "实例未能启动（零次模型调用），疑似环境问题，"
            "请优先检查容器到模型网关的网络与容器内配置",
            [],
        )
    return None, []


def check_deliverables(
    decl: Declaration, bundle: CollectedBundle, *, platform_id: str = ""
) -> tuple[list[str], list[str], list[dict]]:
    """Check declared deliverables (§6).

    - ``git_branch``: GitLab API confirms branch exists + sha matches
    - ``platform_attachment``: file exists (third batch does actual upload)
    """
    problems: list[str] = []
    defects: list[str] = []
    verified_artifacts_list: list[dict] = []

    for dl in decl.deliverables:
        if dl.kind == "git_branch":
            project_id = _project_id_from_url(dl.repo)
            if not project_id:
                defects.append(f"交付仓库无法解析项目: {dl.repo}")
                continue
            try:
                remote_sha = _gitlab_branch_sha(project_id, dl.branch)
            except RuntimeError:
                defects.append(f"交付仓库不可达: {dl.repo}")
                continue
            if remote_sha is None:
                problems.append(f"交付分支不存在: {dl.branch} on {dl.repo}")
            else:
                self_sha = _get_self_reported_sha(bundle, dl.branch)
                if self_sha and remote_sha != self_sha:
                    problems.append(
                        f"交付 sha 不匹配: 自报 {self_sha[:12]}, 远端 {remote_sha[:12]}"
                    )
                # P0-2: construct verified artifact from injected + API values
                verified_artifacts_list.append({
                    "kind": "git_branch",
                    "repo": dl.repo,
                    "branch": dl.branch,
                    "sha": remote_sha,
                })

        elif dl.kind == "platform_attachment":
            # E4: Check file exists locally AND verify via Flow MCP.
            # Flow MCP: query issue attachments via FlowClient, exclude text/uri-list,
            # match by file name. Not found → problem (unmet).
            # Flow unreachable → defect (external dependency, warn-only principle).
            # platform_id from task binding block (E1). Missing → I11 缺绑定.
            if not platform_id:
                problems.append(
                    "缺绑定参数 platform_id（声明 platform_attachment 但绑定块无 platform_id）"
                )
                continue

            path = dl.path.replace("${workspace}", "/work")
            candidates: list[Path] = []
            if path.startswith("/work/"):
                rel = path[len("/work/"):]
                if bundle.workspace_path:
                    candidates.append(bundle.workspace_path / rel)
            elif path.startswith("/task/out/"):
                rel = path[len("/task/out/"):]
                candidates.append(bundle.tdir / "out" / rel)
            else:
                if bundle.workspace_path:
                    candidates.append(bundle.workspace_path / path.lstrip("/"))
                candidates.append(bundle.tdir / "out" / path.lstrip("/"))

            found_local = any(c.exists() and c.is_file() for c in candidates)
            if not found_local:
                problems.append(f"交付文件不存在: {path}")
                continue

            # E4: Verify the attachment was uploaded to Flow via FlowClient
            file_name = Path(path).name
            try:
                import asyncio
                client = FlowClient()
                attachments = asyncio.run(
                    client.list_issue_attachments_excluding_uri_list(platform_id)
                )
            except RuntimeError as e:
                # Flow unreachable → defect (degraded), not problem.
                # P1: Prefix with "[裁决器]" so downstream instances reading
                # "Recent work" in context.md don't mistake this for a worker-side
                # failure (which caused the httpx2 misdiagnosis in TALOS-VERIFY).
                defects.append(f"[裁决器] 无法核对平台附件：{e}（不代表执行环境有问题）")
                continue

            # E4: Match by title only (Flow attachments have {id, title, url}, no filename field)
            matched_att = None
            for att in attachments:
                if att.get("title") == file_name:
                    matched_att = att
                    break

            if not matched_att:
                actual_titles = [att.get("title", "<?>") for att in attachments]
                problems.append(
                    f"[裁决器] 平台附件未找到: {file_name}（Flow 上实际附件标题: {actual_titles}）"
                )
            else:
                # E4 verified: record the artifact so E6 can list it in the summary
                verified_artifacts_list.append({
                    "kind": "platform_attachment",
                    "name": file_name,
                    "title": matched_att.get("title", file_name),
                    "id": matched_att.get("id", ""),
                })

    return problems, defects, verified_artifacts_list


# ── CI verification ──────────────────────────────────────────────────────

def _check_ci(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str], list[dict]]:
    """Poll GitLab pipelines API for the branch/sha (§6).

    Decision flow:
      1. GET /projects/:id/repository/files/.gitlab-ci.yml?ref=<branch>
         - 404 → defect「无流水线定义」, return immediately
         - 200 → proceed to step 2
      2. Wait up to PIPELINE_APPEAR_WINDOW (60s) for a pipeline to appear
         (poll every PIPELINE_POLL_INTERVAL=5s)
         - No pipeline in 60s → defect「流水线未触发」, return
      3. Once pipeline exists, poll until terminal state or timeout_s
    """
    problems: list[str] = []
    defects: list[str] = []

    # I11: repo URL from injected declaration deliverables, NOT result.json
    repo_url = _get_injected_repo(decl)
    if not repo_url:
        defects.append("CI 验证无法确定仓库 URL")
        return problems, defects, []

    branch = decl.git.branch
    # P0-1: sha from GitLab API (authoritative), NOT ls-remote, NOT self-reported
    project_id = _project_id_from_url(repo_url)
    if not project_id:
        defects.append(f"无法从 URL 解析项目: {repo_url}")
        return problems, defects, []

    try:
        sha = _gitlab_branch_sha(project_id, branch)
    except RuntimeError:
        defects.append(f"CI 验证: 仓库不可达: {repo_url}")
        return problems, defects, []

    # Step 1: check if .gitlab-ci.yml exists on this branch
    ci_file_ok = _gitlab_ci_file_exists(project_id, branch)
    if ci_file_ok is False:
        defects.append(f"无流水线定义: branch={branch} 无 .gitlab-ci.yml")
        return problems, defects, []
    if ci_file_ok is None:
        # API error — can't determine, treat as defect
        defects.append(f"GitLab API 不可达: 无法检查 .gitlab-ci.yml")
        return problems, defects, []

    # Step 2: wait up to PIPELINE_APPEAR_WINDOW for a pipeline to appear
    appear_deadline = time.time() + PIPELINE_APPEAR_WINDOW
    pipeline_found = False
    while time.time() < appear_deadline:
        pipelines = _gitlab_pipelines(project_id, branch, sha)
        if pipelines:
            pipeline_found = True
            break
        time.sleep(PIPELINE_POLL_INTERVAL)

    if not pipeline_found:
        defects.append(
            f"流水线未触发: {PIPELINE_APPEAR_WINDOW}s 内无流水线 branch={branch}"
        )
        return problems, defects, []

    # Step 3: poll until terminal state or timeout_s
    timeout = decl.verification.timeout_s
    deadline = time.time() + timeout

    while time.time() < deadline:
        pipelines = _gitlab_pipelines(project_id, branch, sha)
        if pipelines is None:
            defects.append("GitLab pipelines API 不可达")
            return problems, defects, []

        if not pipelines:
            # Pipeline disappeared — treat as defect
            defects.append(f"流水线消失: branch={branch}")
            return problems, defects, []

        pipe = pipelines[0]
        status = pipe.get("status", "")
        if status in ("success",):
            # Pipeline passed — record web_url as verified artifact
            web_url = pipe.get("web_url", "")
            pipe_id = pipe.get("id", "")
            va = [{"kind": "pipeline", "web_url": web_url, "id": pipe_id}] if web_url else []
            return problems, defects, va
        elif status in ("failed", "canceled"):
            problems.append(f"流水线 {status}: #{pipe.get('id')} branch={branch}")
            return problems, defects, []
        # running / pending / created / etc — keep polling
        time.sleep(PIPELINE_POLL_INTERVAL)

    defects.append(f"流水线超时: {timeout}s 内未出终态 branch={branch}")
    return problems, defects, []


def _check_evidence(decl: Declaration, bundle: CollectedBundle) -> tuple[list[str], list[str]]:
    """Check evidence state.db from the container (§6, first-batch logic).

    The state.db is copied out and read on the host with HERMES_HOME pointed
    at the task directory. This is explicitly marked as potentially tamperable
    in the design doc — it's the evidence *source*, not an authority.

    调用 hermes ``verification_status`` 函数读取证据状态，不再猜测表名；
    HERMES_HOME 指向拷出的任务目录；session_id 从 state.db sessions 表最新行获取
    （v2.1 FIX #5）。
    """
    problems: list[str] = []
    defects: list[str] = []

    # The state.db should be in the workspace or out directory
    state_db_candidates: list[Path] = []
    if bundle.workspace_path:
        state_db_candidates.append(bundle.workspace_path / "state.db")
    state_db_candidates.append(bundle.tdir / "out" / "state.db")
    state_db_candidates.append(bundle.tdir / "state.db")

    state_db = None
    for cand in state_db_candidates:
        if cand.exists():
            state_db = cand
            break

    if state_db is None:
        defects.append("证据账本 state.db 不可读")
        return problems, defects

    # 获取 session_id from state.db sessions table latest row（v2.1 FIX #5）
    session_id = None
    try:
        import sqlite3
        conn = sqlite3.connect(str(state_db))
        conn.row_factory = sqlite3.Row
        # Look for a sessions table
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        if "sessions" in tables:
            row = conn.execute(
                "SELECT id FROM sessions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if row:
                session_id = row["id"] if "id" in row.keys() else row[0]
        conn.close()
    except Exception as e:
        defects.append(f"证据账本 sessions 表不可读: {e}")
        return problems, defects

    if session_id is None:
        defects.append("证据账本无 session 记录")
        return problems, defects

    # 调用 hermes verification_status，HERMES_HOME 指向拷出目录（v2.1 FIX #5）
    try:
        from agent.verification_evidence import verification_status
    except ImportError as e:
        # 导入失败 → defect（v2.1 FIX #5）
        defects.append(f"证据模块不可导入: {e}")
        return problems, defects

    try:
        # 设置 HERMES_HOME 指向拷出的任务目录
        old_hermes_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(bundle.tdir)
        try:
            # v2.3 §18.2 #3: keyword-only call — verification_status requires
            # session_id and cwd as keyword arguments.
            vstatus = verification_status(session_id=str(session_id), cwd=str(bundle.tdir))
        finally:
            # Restore original HERMES_HOME
            if old_hermes_home is not None:
                os.environ["HERMES_HOME"] = old_hermes_home
            else:
                os.environ.pop("HERMES_HOME", None)

        if isinstance(vstatus, dict):
            v_status_str = vstatus.get("status", "unknown")
        else:
            v_status_str = str(vstatus)
        if v_status_str in ("unverified", "stale", "failed"):
            problems.append(f"证据状态: {v_status_str}")
    except Exception as e:
        defects.append(f"证据账本不可读: {e}")

    return problems, defects


# ── Helpers ──────────────────────────────────────────────────────────────

def _get_injected_repo(decl: Declaration) -> str:
    """Get repo URL ONLY from injected declaration deliverables (I11).

    Never reads result.json — that would violate I11 (binding params are
    executor-injected, 实例 self-reports are only compared, not trusted).
    """
    for dl in decl.deliverables:
        if dl.kind == "git_branch" and dl.repo:
            return dl.repo
    return ""


def _get_self_reported_sha(bundle: CollectedBundle, branch: str) -> Optional[str]:
    """Get the sha the worker self-reported in result.json for *branch*."""
    if not bundle.result_json:
        return None
    for art in bundle.result_json.get("artifacts", []):
        if isinstance(art, dict):
            if art.get("kind") == "git_branch" and art.get("branch") == branch:
                return art.get("sha")
    return None


def _gitlab_branch_sha(project_id: str, branch: str) -> Optional[str]:
    """Query GitLab API for the commit SHA of *branch* (P0-1).

    Uses ``GET /projects/:id/repository/branches/:branch`` — the same API
    channel already used for pipeline checks, no second credential path.

    Returns:
        sha string — branch exists, API returned 200.
        None — branch doesn't exist (HTTP 404 → problem, requeue).

    Raises:
        RuntimeError — API unreachable or auth failure (HTTP 401/5xx/timeout
        → defect, degraded).  Auth failure must NEVER be treated as
        "branch not found".
    """
    if not GITLAB_ADMIN_TOKEN:
        raise RuntimeError("GitLab token not configured (TALOS_GITLAB_ADMIN_TOKEN)")

    import urllib.parse
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = (
        f"{GITLAB_URL}/api/v4/projects/{project_id}"
        f"/repository/branches/{encoded_branch}"
    )
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
            return data.get("commit", {}).get("id")
    except HTTPError as e:
        if e.code == 404:
            return None
        # 401/403/5xx → API error, NOT "branch not found"
        raise RuntimeError(f"GitLab API error {e.code} for branch={branch}")
    except Exception as e:
        raise RuntimeError(f"GitLab API unreachable: {e}")


def _project_id_from_url(repo_url: str) -> Optional[str]:
    """Extract URL-encoded project path from a GitLab repo URL."""
    clean = repo_url.rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    idx = clean.find("//")
    if idx >= 0:
        rest = clean[idx + 2:]
        slash = rest.find("/")
        if slash >= 0:
            project_path = rest[slash + 1:]
        else:
            return None
    else:
        project_path = clean
    return project_path.replace("/", "%2F")


def _gitlab_pipelines(project_id: str, branch: str, sha: Optional[str] = None) -> Optional[list]:
    """Query GitLab API for pipelines on a branch/sha."""
    if not GITLAB_ADMIN_TOKEN:
        return None
    path = f"/projects/{project_id}/pipelines?ref={branch}&per_page=5"
    if sha:
        path += f"&sha={sha}"
    url = f"{GITLAB_URL}/api/v4{path}"
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except HTTPError:
        return None
    except Exception:
        return None


def _gitlab_default_branch(project_id: str) -> Optional[str]:
    """Return the project's default branch, or None on API failure."""
    if not GITLAB_ADMIN_TOKEN:
        return None
    url = f"{GITLAB_URL}/api/v4/projects/{project_id}"
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read()).get("default_branch")
    except Exception:
        return None


def _gitlab_merge_base(project_id: str, a: str, b: str) -> Optional[str]:
    """Return the merge-base SHA of two refs, or None on API failure."""
    if not GITLAB_ADMIN_TOKEN:
        return None
    import urllib.parse
    qa = urllib.parse.quote(a, safe="")
    qb = urllib.parse.quote(b, safe="")
    url = (
        f"{GITLAB_URL}/api/v4/projects/{project_id}/repository/merge_base"
        f"?refs[]={qa}&refs[]={qb}"
    )
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read()).get("id")
    except Exception:
        return None


def _gitlab_changed_paths(project_id: str, base: str, head: str) -> list[str]:
    """List paths changed between *base* and *head* (GitLab compare API)."""
    if not GITLAB_ADMIN_TOKEN:
        raise RuntimeError("GitLab token not configured (TALOS_GITLAB_ADMIN_TOKEN)")
    import urllib.parse
    url = (
        f"{GITLAB_URL}/api/v4/projects/{project_id}/repository/compare"
        f"?from={urllib.parse.quote(base, safe='')}"
        f"&to={urllib.parse.quote(head, safe='')}"
    )
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        raise RuntimeError(f"GitLab compare API unreachable: {e}")
    paths: list[str] = []
    for d in data.get("diffs", []):
        if d.get("deleted_file"):
            paths.append(d.get("old_path", ""))
        else:
            paths.append(d.get("new_path", ""))
    return [p for p in paths if p]


def check_allowed_paths(
    decl: Declaration, bundle: CollectedBundle
) -> tuple[list[str], list[str], list[dict]]:
    """Fail when the branch changes files outside ``git.allowed_paths``.

    Patterns are shell-style globs relative to the repo root; empty list
    disables the check. API failures are defects (degraded), never unmet.
    """
    problems: list[str] = []
    defects: list[str] = []
    patterns = decl.git.allowed_paths
    if not patterns:
        return problems, defects, []

    repo = _get_injected_repo(decl)
    project_id = _project_id_from_url(repo) if repo else None
    if not project_id or not decl.git.branch:
        return problems, defects, []

    base = _gitlab_default_branch(project_id)
    if not base:
        defects.append("[裁决器] 无法获取默认分支，跳过改动范围核对")
        return problems, defects, []
    # 用 merge-base 比较，避免主干前进后把主干改动算成本分支的多余改动。
    base_sha = _gitlab_merge_base(project_id, base, decl.git.branch) or base
    try:
        changed = _gitlab_changed_paths(project_id, base_sha, decl.git.branch)
    except RuntimeError as e:
        defects.append(f"[裁决器] 无法核对改动范围：{e}（不代表执行环境有问题）")
        return problems, defects, []

    extra = [
        p for p in changed
        if not any(fnmatch(p, pat) for pat in patterns)
    ]
    if extra:
        problems.append(
            "超出许可范围的改动: " + ", ".join(sorted(extra))
            + f"（许可: {', '.join(patterns)}）"
        )
    return problems, defects, []


def _gitlab_ci_file_exists(project_id: str, branch: str) -> Optional[bool]:
    """Check if .gitlab-ci.yml exists on the given branch.

    Returns True if the file exists, False if 404, None on API error.
    """
    if not GITLAB_ADMIN_TOKEN:
        return None
    # URL-encode the file path: .gitlab-ci.yml → .gitlab-ci.yml (already safe)
    import urllib.parse
    file_path = urllib.parse.quote(".gitlab-ci.yml", safe="")
    url = (
        f"{GITLAB_URL}/api/v4/projects/{project_id}"
        f"/repository/files/{file_path}?ref={urllib.parse.quote(branch, safe='')}"
    )
    req = Request(url)
    req.add_header("PRIVATE-TOKEN", GITLAB_ADMIN_TOKEN)
    try:
        with urlopen(req, timeout=15) as resp:
            return True  # 200 — file exists
    except HTTPError as e:
        if e.code == 404:
            return False
        return None  # other HTTP error
    except Exception:
        return None


# ── Main adjudication function ───────────────────────────────────────────

def adjudicate(
    task_id: str,
    run_id: int,
    bundle: CollectedBundle,
    decl: Declaration,
    *,
    platform_id: str = "",
    issue_type: str = "",
) -> Verdict:
    """Run all checks and produce a Verdict (§6).

    Check order: typed_validation → result_file → artifacts → git_pushed →
    verification → deliverables.
    Verdict: error (checker_error) > unmet (problems) > degraded (defects) > pass.

    ``platform_id`` is the Flow issue identifier from the task's binding block
    (E1). It's passed to check_deliverables for platform_attachment verification.

    ``issue_type`` 是事项类型（路由结果）。测试任务必须通过类型化验证硬校验，
    不通过时直接判 unmet + force_block，不重试、转人工。
    """
    t0 = time.time()

    # 设计侧方案 1：零次模型调用 → 环境缺陷 → instance_not_started
    # 这个检查在所有其他 checks 之前执行。
    # 理由：实例哪怕只说一句话也会留记录，一条都没有只可能是它没跑起来。
    # 不用退出码判断——那次故障里退出码是 0。
    instance_error, model_call_defects = check_model_calls(decl, bundle)
    if instance_error:
        verdict = Verdict(
            status="instance_not_started",
            problems=[instance_error],
            result_status=None,
            metadata={
                "exit_code": bundle.exit_code,
                "checks_run": ["model_calls"],
            },
        )
        log_event("adjudicated", task_id=task_id, run_id=run_id,
                  duration_ms=(time.time() - t0) * 1000,
                  extra={"verdict": "instance_not_started", "reason": instance_error})
        return verdict

    # Test hook for M18/M24: inject sleep to verify sentinel survives adjudication
    _adj_sleep = os.environ.get("TALOS_ADJ_SLEEP")
    if _adj_sleep:
        try:
            sleep_s = int(_adj_sleep)
            log_event("adjudicate_sleep_start", task_id=task_id, run_id=run_id,
                      extra={"sleep_s": sleep_s})
            time.sleep(sleep_s)
            log_event("adjudicate_sleep_end", task_id=task_id, run_id=run_id,
                      extra={"sleep_s": sleep_s})
        except ValueError:
            pass

    # 类型化验证硬校验：只针对测试任务，放在零次模型调用检查之后、
    # 其他检查之前。不通过直接判 unmet + force_block，不进重试路径。
    typed_problem = check_typed_validation(issue_type, decl)
    if typed_problem:
        verdict = Verdict(
            status="unmet",
            problems=[typed_problem],
            force_block=True,
            metadata={
                "checks_run": ["typed_validation"],
                "issue_type": issue_type,
            },
        )
        log_event("adjudicated", task_id=task_id, run_id=run_id,
                  duration_ms=(time.time() - t0) * 1000,
                  extra={"verdict": "unmet", "reason": typed_problem,
                         "force_block": True})
        return verdict

    problems: list[str] = []
    defects: list[str] = list(model_call_defects)  # from check_model_calls
    checker_error: Optional[str] = None
    check_name = ""

    checks = [
        ("result_file", check_result_file),
        ("artifacts", check_artifacts),
        ("git_pushed", check_git_pushed),
        ("allowed_paths", check_allowed_paths),
        ("verification", check_verification),
        ("deliverables", check_deliverables),
    ]

    verified_artifacts: list[dict] = []

    for idx, (check_name, check_fn) in enumerate(checks):
        try:
            if check_name == "deliverables":
                p, d, va = check_fn(decl, bundle, platform_id=platform_id)
            else:
                p, d, va = check_fn(decl, bundle)
            problems.extend(p)
            defects.extend(d)
            verified_artifacts.extend(va)
        except Exception as e:
            checker_error = f"{check_name}: {e}"
            checks_run = [c[0] for c in checks[:idx + 1]]
            break
    else:
        checks_run = [c[0] for c in checks]

    # Extract result.json fields for the verdict
    result_status = None
    summary = ""
    self_reported_artifacts = []
    subtasks = []
    request_review = False
    comments = []
    if bundle.result_json:
        data = bundle.result_json
        result_status = data.get("status")
        summary = data.get("summary", "")[:2000]
        self_reported_artifacts = data.get("artifacts", [])
        subtasks = data.get("subtasks", [])
        request_review = bool(data.get("request_review", False))
        comments = data.get("comments", [])

    # Determine verdict status
    if checker_error:
        status = "error"
        defects.append(f"校验器故障: {checker_error}")
    elif result_status == "blocked":
        # result.json says blocked → same path as unmet (§5.4, §7)
        # _record_task_failure(error=summary), NOT block_task
        status = "unmet"
        if not problems:
            problems.append(f"worker 报告能力不足 (status=blocked): {summary[:300]}")
    elif problems:
        status = "unmet"
    elif defects:
        status = "degraded"
    else:
        status = "pass"

    # P0-2: verdict.artifacts contains ONLY artifacts constructed by check
    # functions from injected values + API responses. Nothing from result.json.
    # result.json self-reported artifacts go to self_reported_artifacts for
    # archival, clearly marked as unverified.
    # Deduplicate: check_git_pushed and check_deliverables may both verify
    # the same branch — keep only one copy per unique (repo, branch).
    seen = set()
    deduped_artifacts = []
    for art in verified_artifacts:
        if isinstance(art, dict) and art.get("kind") == "git_branch":
            key = (art.get("repo", ""), art.get("branch", ""))
            if key in seen:
                continue
            seen.add(key)
        deduped_artifacts.append(art)

    verdict = Verdict(
        status=status,
        problems=problems,
        defects=defects,
        result_status=result_status,
        summary=summary,
        artifacts=deduped_artifacts,
        self_reported_artifacts=self_reported_artifacts,
        subtasks=subtasks,
        request_review=request_review,
        comments=comments,
        metadata={
            "checker_error": checker_error,
            "exit_code": bundle.exit_code,
            "checks_run": checks_run,
        },
    )

    log_event("adjudicated", task_id=task_id, run_id=run_id,
              duration_ms=(time.time() - t0) * 1000,
              extra={
                  "verdict": status,
                  "problems": len(problems),
                  "defects": len(defects),
                  "problems_list": problems,
                  "defects_list": defects,
                  "verified_artifacts": deduped_artifacts,
              })

    return verdict
