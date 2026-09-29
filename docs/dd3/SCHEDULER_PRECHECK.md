# 调度器 v1 实施前必验（设计 §13）

> 只读取证，2026-09-29。hermes venv: `/Users/zhaoc/.hermes/hermes-agent/venv/`，MCP SDK 版本 unknown（`mcp.__version__` 未暴露），协议版本 `2025-11-25`。

## 1. MCP 客户端库能否以 HermesTokenStorage 做 OAuth、自动刷新；flow 访问令牌有效期

**结论：✅ 可以。**

- hermes venv 里 `mcp.client.streamable_http.streamable_http_client` 和 `mcp.client.session.ClientSession` 均可导入。
- `HermesTokenStorage`（`tools/mcp_oauth.py:411`）实现 `get_tokens()` / `set_tokens()`，`HermesProviderMixin`（`tools/mcp_oauth_provider.py:75`）继承 MCP SDK 的 `OAuthClientProvider`（`httpx2.Auth`），实现 `async_auth_flow` + `_refresh_token` 自动刷新。
- OAuth provider 通过 `MCPOAuthManager.get_or_build_provider()`（`tools/mcp_oauth_manager.py`）构建，传入 `httpx2.AsyncClient(auth=provider)` 作为 `streamable_http_client` 的 `http_client`。
- 实测：token `expires_in=0`（已过期）时调 `list_teams`，自动 refresh 成功，返回正确结果；refresh 后 `expires_in=3589`s。
- **token 有效期：约 1 小时（3589s）**，有 `refresh_token`，scope=`read write openid email`。

## 2. 容器内 hermes 读 ro 挂载的 OAuth 缓存能否调用 flow 工具；有效期短于任务最长运行时间时如何处理

**结论：✅ 可以调用。有效期短于任务运行时间时，refresh 在内存中完成，不影响本次任务。**

- 现状（`credentials.py:copy_platform_tokens`）：`~/.hermes/mcp-tokens/` → `<tdir>/creds/mcp-tokens/`。
- 挂载（`spawn.py:_build_mounts`）：`<tdir>/creds/mcp-tokens` → `/tmp/hermes-worker-home/mcp-tokens:ro`。
- ro 挂载不影响读取 token 文件。
- token 过期时 MCP 客户端库自动 refresh：POST 到 token_endpoint（网络请求），refreshed token 在内存中可用。
- refresh 后写回 storage 文件会因 ro 挂载失败，但不影响本次调用（token 已在内存中）。容器是一次性的，不需要持久化 refreshed token。
- **有效期短于任务最长运行时间的处理**：adj_timeout 最长 = 60 + 900 + 60 = 1020s（约 17 分钟），短于 token 有效期（1 小时）。即使 max_runtime_seconds=3600s，只要容器有网络访问 token_endpoint，refresh 就能在内存中完成。E5 将挂载改为 rw（允许 refresh 写回）作为增强。

## 3. 上传的文件附件在 list_issues 返回的 attachments 里的结构（与 text/uri-list 的区分字段）

**结论：✅ 区分字段是 `contentType`。`text/uri-list` = 外部链接，其他 = 文件附件。**

实测 `list_issues(project=...)` 返回的 attachments 结构（以 XN3RJ-75757 为例）：

```json
{
  "id": "link_1790648031075687367",
  "issueId": "issue_75757",
  "title": "仓库",
  "url": "https://hgit.haier.net/S05190/talos-pilot",
  "contentType": "text/uri-list",
  "size": 0,
  "createdAt": "2026-09-29T02:13:51.075687367Z",
  "creator": {"id": "usr_...", "name": "01065417", "displayName": "赵晨", "email": "...", "active": true, "emailVerified": true}
}
```

- **区分字段**：`contentType`。`"text/uri-list"` = 外部链接（设计 §4 要排除的），其他值 = 文件附件。
- 外部链接：`size=0`，`url` 有值。
- 文件附件（尚未上传过，结构推断）：`contentType` 为 MIME 类型（如 `text/markdown`），`size > 0`。

附件上传工具链（3 步）：
1. `prepare_attachment_upload(issue, filename, contentType, size)` → 返回 `assetUrl` + PUT URL
2. 直接 PUT 文件内容到上传 URL
3. `create_attachment_from_upload(issue, assetUrl, title)` → 关联到需求

另有 `create_attachment`（deprecated, base64 内联，≤20MiB）和 `delete_attachment`。

## 4. 内核 `hermes kanban context` 的"父任务交付物"段取的是父任务哪个字段

**结论：✅ 优先取 `task_runs.summary`，回退取 `tasks.result`。E6 应把已验证制品清单追加到 `complete_task` 的 `summary` 参数。**

源码：`hermes_cli/kanban_db.py:4118-4155`，函数 `_ctx_parent_results`：

```python
# L4122-4124: 查 task_links 找父任务
parent_rows = conn.execute(
    "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id", (task_id,),
).fetchall()

# L4128: 父任务必须 status="done"
if not pt or pt.status != "done": continue

# L4130-4132: 取父任务最近一次 outcome="completed" 的 run
runs = [r for r in list_runs(conn, pid) if r.outcome == "completed"]
runs.sort(key=lambda r: r.started_at, reverse=True)
run = runs[0] if runs else None

# L4146-4149: 优先 run.summary, 回退 task.result
if run is not None and run.summary and run.summary.strip():
    lines.append(_ctx_cap(run.summary))
elif pt.result:
    lines.append(_ctx_cap(pt.result))

# L4152: 还输出 run.metadata
meta_line = _ctx_metadata_line(run.metadata) if run is not None else None
```

E6 实施路径：`finalize.py` 中 `kb.complete_task(conn, task_id, summary=verdict.summary[:2000], metadata=verdict.as_dict(), ...)`，将已验证制品清单（`verdict.artifacts`）追加到 summary 中。

## 5. list_issues 能否按状态类型（unstarted）过滤

**结论：✅ 可以。`state` 参数接受状态类型、状态名、或状态 ID。**

`list_issues` 工具 schema 中 `state` 参数描述：`"State type, name, or ID"`。

实测：
- `list_issues(team="XN3RJ", state="unstarted")` → 返回 6 条，全部 `state.type=unstarted` ✅
- `list_issues(team="XN3RJ", state="待开始")` → 返回 6 条，全部 `state.name=待开始` ✅

调度器主循环（§3.1）可用 `state="unstarted"` 过滤待处理需求。

---

## 五项结论汇总

| # | 验什么 | 结论 | 证据 |
|---|--------|------|------|
| 1 | MCP 客户端库 + HermesTokenStorage OAuth 自动刷新 | ✅ 可以 | 实测 token 过期后自动 refresh 成功 |
| 2 | 容器内 ro 挂载的 OAuth 缓存可用 | ✅ 可以 | ro 不影响读；refresh 在内存中完成 |
| 3 | attachments 结构与区分字段 | ✅ `contentType` 区分 | 实测 `text/uri-list` = 外部链接 |
| 4 | 父任务交付物取哪个字段 | ✅ 优先 `run.summary`，回退 `task.result` | `kanban_db.py:4146-4149` |
| 5 | list_issues 按状态类型过滤 | ✅ 可以 | 实测 `state="unstarted"` 返回正确结果 |

**无与设计假设不符项。**
