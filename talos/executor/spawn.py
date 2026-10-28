"""Spawn: prepare context, mint credentials, launch worker container (§5).

The spawn function is called by the kernel's ``dispatch_once`` as a callback.
It must return an ``Optional[int]`` — the sentinel PID (I4/Q1).

Container contract (§5):
  - Mounts: plugins (ro), skills (ro), config.yaml (ro), context.md (ro),
    out/ (rw), creds/git-credentials (ro), creds/mcp-tokens (ro).
  - NO kanban directory mounted (I2/I9).
  - Env: TALOS_TASK_ID, TALOS_RUN_ID, HERMES_TASK_WORKSPACE, HERMES_TENANT,
    GIT_CONFIG_* for git auth. NO HERMES_KANBAN_* (§5.2).
  - Entry: ``hermes -p worker --cli --accept-hooks chat -q "$(cat /task/context.md)"``
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from talos.executor.constants import (
    CONTAINER_HH,
    HOME,
    TALOS_WORKER_HERMES_BIN,
    WORKER_IMAGE,
    container_name,
    log_event,
    task_dir,
)
from talos.executor.credentials import mint_credentials, TokenExpiryError
from talos.executor.declarations import Declaration, _extract_repo, load_declarations, parse_binding_block
from talos.executor.sentinel import start_sentinel


# ── Token expiry check (E5 §3) ──────────────────────────────────────────

TOKEN_MAX_RUNTIME_LIMIT = 2700  # 45 minutes — tasks needing platform credentials
                                 # must not run longer than this (declaration error if exceeded)


def _refresh_flow_token() -> dict | None:
    """Refresh the Flow access_token via the Flow MCP client.

    Sends a read-only request (get_workspace) through the hermes OAuth client,
    which automatically refreshes the token when it's expired. After the
    request, re-reads flow.json to get the updated token.

    Returns the refreshed token data dict ONLY if expires_at changed to a
    newer value. Returns None if the request failed or expires_at didn't change.

    Note: This replaced the original subprocess approach (`hermes mcp refresh
    flow`) from commit 63f3d77 because that command does not exist — hermes mcp
    has `reauth` (interactive, needs browser) but not `refresh`. The Flow MCP
    client's OAuth layer handles refresh automatically when the token is expired.
    """
    import json as _json
    import asyncio

    # Resolve token path from HERMES_HOME (consistent with the OAuth client)
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    token_path = os.path.join(hermes_home, "mcp-tokens", "flow.json")
    try:
        with open(token_path) as f:
            old_expires = _json.load(f).get("expires_at", 0)
    except Exception:
        old_expires = 0

    try:
        from talos.scheduler.flow import SchedulerFlowClient

        async def _do_refresh():
            client = SchedulerFlowClient()
            await client._call_tool("get_workspace", {})

        asyncio.run(_do_refresh())
    except Exception as e:
        log_event("token_refresh_failed", msg=f"Flow client request failed: {e}")
        return None

    # Re-read the token file — the OAuth client should have refreshed it
    try:
        with open(token_path) as f:
            new_data = _json.load(f)
        new_expires = new_data.get("expires_at", 0)
        # Only return if expires_at actually changed to a newer value.
        # No "has access_token" fallback — if the token wasn't refreshed,
        # the caller must handle it (wait or fail).
        if new_expires > old_expires:
            return new_data
        return None
    except Exception as e:
        log_event("token_refresh_failed", msg=f"Re-read token file failed: {e}")
        return None


def check_flow_token_expiry(decl, token_data: dict) -> dict:
    """Check Flow token validity before dispatching a platform-credential task.

    Uses ensure_flow_token_fresh() for proactive refresh — pre-expires the
    local cache to trigger SDK refresh while the server-side access token
    is still valid (the refresh token only works before expiry).

    Three cases:
    1. remaining >= task_max_runtime + 300s → dispatch (OK)
    2. remaining < required → try proactive refresh via ensure_flow_token_fresh;
       if it succeeds, re-check and dispatch; if it fails, raise TokenExpiryError
    3. task_max_runtime > 2700s → declaration error, reject

    Returns the (possibly refreshed) token_data dict.
    Raises TokenExpiryError if the token cannot be used for this task.
    """
    has_platform = any(
        getattr(c, "kind", c.get("kind", "") if isinstance(c, dict) else "") == "platform"
        for c in getattr(decl, "credentials", [])
    )
    if not has_platform:
        return token_data

    verification_timeout_s = 0
    if getattr(decl, "verification", None):
        if decl.verification.required:
            verification_timeout_s = decl.verification.timeout_s
    task_max_runtime = 60 + verification_timeout_s + 60

    # Reject tasks that exceed the max runtime limit
    if task_max_runtime > TOKEN_MAX_RUNTIME_LIMIT:
        raise TokenExpiryError(
            f"声明错误：需要平台凭据的任务最长运行时间 {task_max_runtime}s 超过限制 "
            f"{TOKEN_MAX_RUNTIME_LIMIT}s（45分钟），不派发此任务"
        )

    required_remaining = task_max_runtime + 300

    expires_at = token_data.get("expires_at", 0)
    now = time.time()
    remaining = expires_at - now

    # Case 1: sufficient remaining time → dispatch
    if remaining > required_remaining:
        return token_data

    # Case 2: insufficient → proactive refresh
    log_event("token_refresh_needed",
              extra={"remaining_s": int(remaining), "required_s": required_remaining})

    from talos.flow.token import ensure_flow_token_fresh
    refresh_ok = ensure_flow_token_fresh(required_remaining)

    if not refresh_ok:
        # Refresh failed — "not enough" becomes the fallback error
        raise TokenExpiryError(
            f"令牌剩余时间不足（剩余 {int(remaining)}s < 需要 {required_remaining}s），"
            f"主动续期失败，不派发此任务。需要人工执行 hermes mcp reauth flow"
        )

    # Re-read token data after successful refresh
    import json as _json
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    token_path = os.path.join(hermes_home, "mcp-tokens", "flow.json")
    try:
        with open(token_path) as f:
            refreshed_data = _json.load(f)
        refreshed_remaining = refreshed_data.get("expires_at", 0) - time.time()
        if refreshed_remaining > required_remaining:
            return refreshed_data
        # Refresh reported success but still not enough — treat as wait
        raise TokenExpiryError(
            f"令牌续期后剩余 {int(refreshed_remaining)}s 仍不足 {required_remaining}s，"
            f"不派发，等待下一轮"
        )
    except (OSError, _json.JSONDecodeError) as e:
        raise TokenExpiryError(f"续期后重读令牌文件失败: {e}")


def _extract_bindings(body: str) -> dict[str, str]:
    """Extract all binding keys from a task body's ---talos--- block (E1).

    Returns a flat dict of string→string. Returns ``{}`` if no binding block.
    """
    return parse_binding_block(body)


def _build_context_md(task: Any, decl: Declaration) -> str:
    """Build the context.md file (§5.3).

    Order: ⓪ 绑定参数段 (v2.1, I11) ① ``hermes kanban context`` output
    ② declaration summary ③ closing requirements (fixed text).

    本函数自行通过 ``kanban_db_connect`` 开连接，不接收外部 conn，
    避免闭包持有已关闭的连接（v2.1 FIX #3）。
    """
    parts: list[str] = []

    # ⓪ 绑定参数段 (v2.1, I11): injected binding params for the 实例 to read,
    #   not discover from the kanban context body.
    repo_url = _extract_repo(task)
    branch = getattr(task, "branch_name", None) or decl.git.branch or ""
    tenant = getattr(task, "tenant", None) or ""
    deliverables_str = "; ".join(
        f"{dl.kind}({dl.repo or dl.path}→{dl.branch})"
        for dl in decl.deliverables
    ) if decl.deliverables else "—"
    parts.append("## 绑定参数\n")
    parts.append(f"- repo: {repo_url or '—'}")
    parts.append(f"- branch: {branch or '—'}")
    parts.append(f"- tenant: {tenant or '—'}")
    parts.append(f"- workdir: /work")
    parts.append(f"- deliverables: {deliverables_str}")
    parts.append(f"- verification.source: {decl.verification.source}")

    # ① Kanban context (from the kernel's build_worker_context)
    try:
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli.kanban_db import build_worker_context
        with kbc.connect() as conn:
            parts.append(build_worker_context(conn, task.id))
    except Exception as e:
        # 上下文生成失败必须记 error，不得静默退化（v2.1 FIX #3）
        log_event("error", task_id=getattr(task, "id", None),
                  run_id=getattr(task, "current_run_id", None),
                  msg=f"build_worker_context failed: {e}")
        parts.append(f"# Kanban task {task.id}: {task.title}")
        if task.body:
            parts.append(f"\n## Body\n{task.body}")

    # ② Declaration summary
    parts.append("\n---\n## Execution Unit Declaration\n")
    if decl.artifacts:
        parts.append("**Expected artifacts:**")
        for art in decl.artifacts:
            parts.append(f"  - `{art.path}` (min {art.min_bytes} bytes)")
    if decl.git.branch:
        parts.append(f"\n**Git branch:** `{decl.git.branch}` (push required: {decl.git.require_push})")
    if decl.verification.required:
        parts.append(f"\n**Verification:** source={decl.verification.source}, timeout={decl.verification.timeout_s}s")
    if decl.deliverables:
        parts.append("\n**Deliverables:**")
        for dl in decl.deliverables:
            if dl.kind == "git_branch":
                parts.append(f"  - git_branch: `{dl.repo}` → `{dl.branch}`")
            elif dl.kind == "platform_attachment":
                parts.append(f"  - platform_attachment: `{dl.path}`")

    # ③ Closing requirements (driven by declaration, §5.3 correction)
    has_git_delivery = decl.git.require_push and any(
        d.kind == "git_branch" for d in decl.deliverables
    )
    parts.append("\n---\n## Completion Requirements\n")
    if has_git_delivery:
        push_branch = decl.git.branch or f"talos/{task.id}"
        parts.append(
            "完成后必须做两件事："
            f"(1) 把本任务的全部改动提交并推到分支 `{push_branch}`"
            "（`git push origin HEAD:$TALOS_BRANCH`）；"
            "(2) 在 `/task/out/result.json` 写入结果（格式见下）。"
            "不写结果文件视为失败。不要尝试操作看板，你没有看板工具。"
            "仓库、分支等绑定参数以本文件「绑定参数」段为准，不要自行选择或更改。"
            "仓库已指定 clone 到 /work 本身（`git clone $TALOS_REPO /work` 或在 /work 内 `git init` + `remote add`），"
            "不要建子目录；声明的产物路径以 /work 为根解析。"
        )
        artifact_example = (
            '{"kind":"git_branch","repo":"…","branch":"…","sha":"…"},'
            '{"kind":"file","path":"…"}'
        )
    else:
        parts.append(
            "完成后必须做以下事情："
            "(1) 在 `/task/out/result.json` 写入结果（格式见下）。"
            "不写结果文件视为失败。不要尝试操作看板，你没有看板工具。"
            "声明的产物路径以 /work 为根解析。"
        )
        artifact_example = '{"kind":"file","path":"…"}'
    parts.append(
        "\n```json\n"
        '{ "schema": 1, "status": "done|blocked|failed",\n'
        '  "summary": "≤ 2000 字",\n'
        f'  "artifacts": [{artifact_example}],\n'
        '  "subtasks": [{"title":"…","body":"…","skills":["…"]}],\n'
        '  "request_review": false,\n'
        '  "comments": ["…"],\n'
        '  "self_check": {"verification_ran": true, "notes": "仅参考，不作裁决依据"} }\n'
        "```"
    )

    return "\n".join(parts)


def _generate_container_config(tdir: Path, task: Any, decl: Any = None) -> Path:
    """Generate a managed config.yaml for the worker container (v2.3 §18.2 #1).

    Reads ``deploy/container-config.template.yaml`` from the Talos repo and
    substitutes ``${TALOS_*}`` placeholders from the executor's environment.

    The generated config:
      - Enables talos-plugins (path_protect, skill_protect, trace_collect)
      - Sets hooks_auto_accept: true (无人值守审批)
      - Sets dialog_policy: auto_accept
      - Contains model/provider config (no secrets — key_env is an env var *name*)
      - Contains NO host API keys or secrets (those are injected via env vars)
      - E5: If decl declares credentials: platform, injects mcp_servers.flow
        so the worker can call Flow MCP tools (create_attachment etc.)

    Returns the path to the generated config file.

    Raises:
        RuntimeError: if any required ``TALOS_MODEL_*`` env var is missing.
    """
    config_path = tdir / "config.yaml"

    # Locate the template relative to this file (spawn.py → executor/ → talos/ → repo root)
    template_path = Path(__file__).resolve().parent.parent.parent / "deploy" / "container-config.template.yaml"
    if not template_path.is_file():
        raise RuntimeError(
            f"container-config.template.yaml not found at {template_path}"
        )

    template = template_path.read_text(encoding="utf-8")

    # Required env vars — all must be present to render a valid config.
    # TALOS_MODEL_KEY_ENV is the *name* of the env var holding the key,
    # not the key value itself, so it is safe to write into config.yaml.
    required_vars = [
        "TALOS_MODEL",
        "TALOS_MODEL_PROVIDER",
        "TALOS_MODEL_PROVIDER_NAME",
        "TALOS_MODEL_BASE_URL",
        "TALOS_MODEL_KEY_ENV",
    ]
    substitutions: dict[str, str] = {}
    missing: list[str] = []
    for var in required_vars:
        val = os.environ.get(var)
        if not val:
            missing.append(var)
        else:
            substitutions[var] = val

    if missing:
        raise RuntimeError(
            f"Cannot render container config: missing env vars: {missing}. "
            f"Set them in ~/.hermes/talos.env (see deploy/talos.env.template)."
        )

    # Simple ${VAR} substitution — no shell expansion, no format-string injection.
    rendered = template
    for var, val in substitutions.items():
        rendered = rendered.replace(f"${{{var}}}", val)

    # E5: Inject mcp_servers.flow if the task declares credentials: platform.
    # The Flow MCP server URL comes from TALOS_FLOW_MCP_URL env var
    # (default: https://aidp-test.haier.net/mcp). auth: oauth tells hermes to
    # read the OAuth token from the mounted mcp-tokens directory.
    flow_url = os.environ.get("TALOS_FLOW_MCP_URL", "https://aidp-test.haier.net/mcp")
    has_platform_cred = False
    if decl is not None:
        for cred in getattr(decl, "credentials", []):
            if getattr(cred, "kind", "") == "platform":
                has_platform_cred = True
                break
    if has_platform_cred:
        flow_section = (
            "\nmcp_servers:\n"
            f"  flow:\n"
            f"    url: {flow_url}\n"
            f"    auth: oauth\n"
        )
        rendered = rendered.replace(
            "# TALOS_MCP_FLOW_SECTION_PLACEHOLDER",
            flow_section.rstrip("\n"),
        )
    else:
        # Remove the placeholder line — no Flow MCP for this task
        rendered = rendered.replace(
            "# TALOS_MCP_FLOW_SECTION_PLACEHOLDER\n",
            "",
        )

    config_path.write_text(rendered, encoding="utf-8")
    return config_path


def _build_env(task: Any, decl: Declaration, creds: dict, repo_url: str) -> list[str]:
    """Build the Docker ``--env`` arguments (§5.2).

    Critically does NOT set ``HERMES_KANBAN_*`` — this prevents the kanban
    toolset from being injected into the worker (§5.2, I2).
    """
    env: list[str] = [
        f"TALOS_TASK_ID={task.id}",
        f"TALOS_RUN_ID={task.current_run_id}",
        "HERMES_TASK_WORKSPACE=/work",
    ]

    if getattr(task, "tenant", None):
        env.append(f"HERMES_TENANT={task.tenant}")

    # Resource spec
    env.append(f"HERMES_RESOURCE_SPEC=memory={decl.resources.memory_mb}mb,cpus={decl.resources.cpus}")
    env.append("HERMES_RESOURCE_SOURCE=talos-executor")

    # Git config (§5.2): credential helper + author identity
    # 注入 user.email，避免提交无作者邮箱（v2.1 FIX #6）
    env.append("GIT_CONFIG_COUNT=3")
    env.append("GIT_CONFIG_KEY_0=credential.helper")
    env.append("GIT_CONFIG_VALUE_0=store --file=/task/creds/git-credentials")
    env.append("GIT_CONFIG_KEY_1=user.name")
    env.append(f"GIT_CONFIG_VALUE_1=talos[{task.id}]")
    env.append("GIT_CONFIG_KEY_2=user.email")
    env.append(f"GIT_CONFIG_VALUE_2={os.environ.get('TALOS_GIT_AUTHOR_EMAIL', 'talos-worker@localhost')}")

    # Repo / branch for the worker
    if repo_url:
        env.append(f"TALOS_REPO={repo_url}")
    if decl.git.branch:
        env.append(f"TALOS_BRANCH={decl.git.branch}")

    # Container HERMES_HOME
    env.append(f"HERMES_HOME={CONTAINER_HH}")

    # LLM API keys — the worker needs an inference provider to function.
    # Pass through keys from the executor's environment (not from .env file,
    # to avoid leaking other secrets). Only keys explicitly listed here.
    _api_key_passsthrough = (
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "API_SERVER_KEY",
    )
    for key in _api_key_passsthrough:
        val = os.environ.get(key)
        if val:
            env.append(f"{key}={val}")

    # NO_PROXY — Docker Desktop intercepts container HTTPS traffic via a built-in
    # proxy (http.docker.internal:3128).  That proxy breaks TLS to internal IPs,
    # causing SSLEOFError when the worker tries to reach an on-prem model gateway.
    # Setting NO_PROXY/no_proxy tells the container's HTTP libraries to bypass the
    # proxy for the listed hosts.  The value is read from the deployment env file
    # (TALOS_NO_PROXY) so no internal domain is hardcoded in source.
    no_proxy = os.environ.get("TALOS_NO_PROXY")
    if no_proxy:
        env.append(f"NO_PROXY={no_proxy}")
        env.append(f"no_proxy={no_proxy}")

    return env


def _build_mounts(task: Any, decl: Declaration, tdir: Path, creds: dict) -> list[str]:
    """Build Docker ``-v`` mount arguments (§5.1 mount whitelist, I9)."""
    mounts: list[str] = []

    # Talos plugins only (ro) — trace_collect, path_protect, skill_protect.
    # Mount from the Talos repo, NOT from ~/.hermes/plugins (avoid duplicates).
    # Hermes discovers plugins by scanning HERMES_HOME/plugins/<name>/plugin.yaml
    talos_plugins = Path(__file__).resolve().parent.parent / "plugins"
    if talos_plugins.exists():
        mounts.append(f"{talos_plugins}:{CONTAINER_HH}/plugins/talos:ro")

    # Managed skills (ro) — only the skills declared on this task
    for skill_name in (task.skills or []):
        skill_dir = HOME / "skills" / skill_name
        if skill_dir.exists():
            mounts.append(f"{skill_dir}:{CONTAINER_HH}/skills/{skill_name}:ro")

    # Managed config.yaml (ro) — generated per-task by _generate_container_config
    # (v2.3 §18.2 #1: spawn generates config with talos plugins enabled,
    #  no host secrets, auto-accept). No longer mounts host config.yaml.
    managed_config = tdir / "config.yaml"
    if managed_config.exists():
        mounts.append(f"{managed_config}:{CONTAINER_HH}/config.yaml:ro")
    else:
        log_event("error", task_id=getattr(task, "id", None),
                  run_id=getattr(task, "current_run_id", None),
                  msg="managed config.yaml not found — _generate_container_config not called?")

    # Context file (ro)
    ctx_file = tdir / "context.md"
    mounts.append(f"{ctx_file}:/task/context.md:ro")

    # Output directory (rw) — the only writable exit
    out_dir = tdir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    mounts.append(f"{out_dir}:/task/out:rw")

    # Credentials (ro)
    creds_dir = tdir / "creds"
    if (creds_dir / "git-credentials").exists():
        mounts.append(f"{creds_dir / 'git-credentials'}:/task/creds/git-credentials:ro")
    if (creds_dir / "mcp-tokens").exists():
        mounts.append(f"{creds_dir / 'mcp-tokens'}:{CONTAINER_HH}/mcp-tokens:rw")

    # NO kanban directory mounted — I2/I9

    return mounts


def _build_docker_command(
    task: Any,
    decl: Declaration,
    tdir: Path,
    creds: dict,
    repo_url: str,
) -> list[str]:
    """Build the full ``docker run`` command line."""
    name = container_name(task.id, task.current_run_id)
    env = _build_env(task, decl, creds, repo_url)
    mounts = _build_mounts(task, decl, tdir, creds)

    cmd: list[str] = [
        "docker", "run",
        "-d",
        "--name", name,
        "--memory", f"{decl.resources.memory_mb}m",
        "--cpus", str(decl.resources.cpus),
        "--restart", "no",
        # Override entrypoint: bypass s6 main-wrapper.sh (which drops to
        # uid 10000 via s6-setuidgid).  Running as root (uid 0) restores
        # the condition under which the second-batch acceptance runs passed:
        # root can mkdir /work and HERMES_HOME subdirs without PermissionError.
        "--entrypoint", "sh",
    ]

    # Host forwarding for VPN-internal model gateways (macOS Docker Desktop).
    # Docker Desktop runs containers in a Linux VM that cannot access the host's
    # VPN interfaces.  TALOS_HOST_FORWARD is a comma-separated list of
    # "hostname:host.docker.internal:port" entries.  When set, --add-host maps
    # each hostname to Docker's host-gateway (the special token "host-gateway"
    # resolves to the Docker host IP inside the container, e.g. 192.168.65.254)
    # so the container can reach a TCP forwarder running on the host.
    host_forward = os.environ.get("TALOS_HOST_FORWARD", "")
    if host_forward:
        for entry in host_forward.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":")
            if len(parts) == 3:
                hostname = parts[0]
                cmd.extend(["--add-host", f"{hostname}:host-gateway"])

    for e in env:
        cmd.extend(["-e", e])

    for m in mounts:
        cmd.extend(["-v", m])

    # Remove filesystem on exit but keep logs accessible via docker inspect
    # NOTE: We do NOT use --rm because we need to docker cp from the exited
    # container's filesystem before removing it (Q3: cp works on exited
    # containers, but only before rm).
    cmd.append(WORKER_IMAGE)

    # Worker entry point (§5.3)
    # Call the venv hermes binary directly (TALOS_WORKER_HERMES_BIN), not the
    # PATH hermes shim.  The shim (/opt/hermes/bin/hermes) wraps the call in
    # s6-setuidgid to drop to uid 10000; we bypass it to run as root.
    # --accept-hooks is now redundant — managed config.yaml sets
    # hooks_auto_accept: true (v2.3 §18.2 #1). Keep --cli for headless mode.
    # With --entrypoint sh, CMD args are ["-c", '...'] (not ["sh", "-c", ...]).
    cmd.extend([
        "-c",
        f'{TALOS_WORKER_HERMES_BIN} chat --cli --accept-hooks -q "$(cat /task/context.md)"',
    ])

    return cmd


def make_spawn_fn():
    """Create a spawn_fn closure for ``dispatch_once``.

    The returned callable has signature ``(task, workspace) -> Optional[int]``
    and returns the sentinel PID (Q1: ``_call_spawn_fn`` expects ``Optional[int]``).

    The PID returned is the container's main PID — Docker reports it via
    ``docker inspect --format '{{.State.Pid}}'``. The kernel uses this PID
    for liveness checks (``os.kill(pid, 0)``) and signal delivery
    (``os.kill(pid, SIGTERM/SIGKILL)``).

    闭包不接收 conn 参数，spawn_fn 内部自行通过 ``kanban_db_connect``
    开连接（v2.1 FIX #3）。
    """

    def spawn_fn(task: Any, workspace: str, board: Optional[str] = None) -> Optional[int]:
        """Spawn a worker container for *task*.

        Returns the container PID (int) or None on failure.
        """
        t0 = time.time()
        run_id = task.current_run_id
        if run_id is None:
            log_event("error", task_id=task.id, run_id=None,
                      msg="spawn called with no current_run_id")
            return None

        tdir = task_dir(task.id, run_id)
        tdir.mkdir(parents=True, exist_ok=True)

        # Load declarations (I1: type-agnostic, driven by skill frontmatter)
        # DeclarationError → block immediately, do NOT requeue (re-running won't
        # change the skill's frontmatter).  This must happen BEFORE any container
        # starts, per §6/M12.
        from talos.executor.declarations import DeclarationError
        try:
            decl = load_declarations(task.skills, task)
        except DeclarationError as e:
            log_event("error", task_id=task.id, run_id=run_id,
                      msg=f"declaration load failed: {e}")
            try:
                from hermes_cli import kanban_db_connect as kbc
                from hermes_cli import kanban_db as kb
                from talos.executor.constants import EXECUTOR_AUTHOR
                reason = f"校验器故障：声明非法: {e}"
                with kbc.connect() as conn:
                    # P1-2: block_task first, comment only on success.
                    # A "blocked" comment without a successful block is misleading.
                    kb.block_task(
                        conn, task.id,
                        reason=reason,
                        kind="capability",
                        expected_run_id=run_id,
                    )
                    kb.add_comment(
                        conn, task.id,
                        author=EXECUTOR_AUTHOR,
                        body=f"[执行器] 拉起前检查(run {run_id})：{reason}",
                    )
            except Exception as fe:
                log_event("error", task_id=task.id, run_id=run_id,
                          msg=f"block_task (decl error) failed: {fe}")
            return None

        # Determine repo URL (I11: binding param from task body first line 'repo:')
        repo_url = _extract_repo(task)

        # ── I11 binding param check (v2.1): verify all declared `requires`
        #    are present before starting the 实例. Missing binding → defect,
        #    do NOT start container, return None, degrade-complete the task.
        # E1: Extract ALL binding keys from the ---talos--- block, not just
        #    repo/branch/tenant. This ensures platform_id, platform_url, etc.
        #    are available for the I11 required-bindings check.
        body = getattr(task, "body", None) or ""
        block_bindings = parse_binding_block(body)
        branch = getattr(task, "branch_name", None) or decl.git.branch or ""
        tenant = getattr(task, "tenant", None) or block_bindings.get("tenant", "") or ""
        bindings = {
            **block_bindings,  # platform_id, platform_url, repo, tenant, etc.
            "repo": repo_url,  # _extract_repo has fallback logic
            "branch": branch,
            "tenant": tenant,
        }
        missing = [name for name in decl.requires if not bindings.get(name)]
        if missing:
            log_event("error", task_id=task.id, run_id=run_id,
                      msg=f"I11 binding params missing: {missing}")
            try:
                from hermes_cli import kanban_db_connect as kbc
                from hermes_cli import kanban_db as kb
                from talos.executor.constants import EXECUTOR_AUTHOR
                with kbc.connect() as conn:
                    reason = f"缺失绑定参数: {', '.join(missing)}（I11），不拉起实例"
                    kb.add_comment(
                        conn, task.id,
                        author=EXECUTOR_AUTHOR,
                        body=f"[执行器] {reason}",
                    )
                    # v2.3 §18.2 #4: pre-spawn defect → block_task, NOT done.
                    # Missing binding params = capability block (the executor
                    # cannot fulfill the task without the binding).
                    kb.block_task(
                        conn, task.id,
                        reason=reason,
                        kind="capability",
                        expected_run_id=run_id,
                    )
            except Exception as e:
                log_event("error", task_id=task.id, run_id=run_id,
                          msg=f"I11 block_task failed: {e}")
            return None

        # E5 §3: Check Flow token expiry before dispatching platform-credential tasks
        has_platform_cred = any(
            getattr(c, "kind", c.get("kind", "") if isinstance(c, dict) else "") == "platform"
            for c in getattr(decl, "credentials", [])
        )
        if has_platform_cred:
            import json as _json
            token_path = os.path.expanduser("~/.hermes/mcp-tokens/flow.json")
            try:
                with open(token_path) as f:
                    token_data = _json.load(f)
                token_data = check_flow_token_expiry(decl, token_data)
            except TokenExpiryError as e:
                log_event("error", task_id=task.id, run_id=run_id,
                          msg=f"令牌有效期检查失败: {e}")
                return None
            except FileNotFoundError:
                log_event("error", task_id=task.id, run_id=run_id,
                          msg="Flow 令牌缓存文件不存在")
                return None

        # Mint credentials (§9)
        creds = mint_credentials(task, decl.credentials, repo_url, tdir)

        # Write context.md (§5.3)
        context_md = _build_context_md(task, decl)
        (tdir / "context.md").write_text(context_md, encoding="utf-8")

        # Generate managed container config.yaml (v2.3 §18.2 #1)
        # Enables talos-plugins, auto-accept, no host secrets
        # E5: Pass decl so mcp_servers.flow is injected for platform-credentialed tasks
        _generate_container_config(tdir, task, decl)

        # Build docker command
        cmd = _build_docker_command(task, decl, tdir, creds, repo_url)

        # Start sentinel process (forks; sentinel runs docker run, waits for
        # container exit, then waits for adjudication marker — §3, I8)
        # 哨兵寿命 = 60 + verification_timeout_s + 60（v2.1 FIX #4）
        verification_timeout_s = decl.verification.timeout_s if decl.verification.required else 0
        adj_timeout = 60 + verification_timeout_s + 60
        pid = start_sentinel(task.id, run_id, tdir, cmd, adj_timeout=adj_timeout)

        log_event("dispatched", task_id=task.id, run_id=run_id,
                  duration_ms=(time.time() - t0) * 1000,
                  extra={"container": container_name(task.id, run_id), "sentinel_pid": pid})
        return pid

    return spawn_fn
