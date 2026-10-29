# AGENTS.md

本文件对在此仓库中工作的 AI Agent（包括 Hermes Agent、Claude Code、Codex 等）设定硬性约束。

## 硬性禁止

1. **禁止直接写看板数据库。** 禁止对 `~/.hermes/kanban/kanban.db` 执行任何写操作——包括但不限于 `UPDATE`、`INSERT`、`DELETE`、`DROP`，以及直接修改该文件（如 `sqlite3` 命令行写操作、Python `sqlite3` 模块写操作、文件覆写）。看板数据的读写只能通过内核的公开函数（如 `add_comment`、`create_task`、`complete_task` 等）进行。

2. **恢复看板数据必须先报批。** 需要恢复看板数据时，必须先写出精确的 SQL 语句和受影响清单（任务 id、当前状态、目标状态、受影响行数预估），等 ZhaoC 批准后才能执行。批准后的执行也只允许通过内核公开函数完成，不允许直接执行 SQL 写语句。

3. **禁止在测试中使用真实凭据。** 测试代码不得读取、引用或以任何方式访问 `~/.hermes/mcp-tokens/` 目录下的真实凭据文件。测试必须使用 mock 或临时生成的假凭据。
