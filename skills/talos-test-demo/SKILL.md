---
name: talos-test-demo
description: "用于测试事项：运行仓库中的测试，产出测试报告并上传平台，验证以证据账本为准。"
resources:
  memory_mb: 1024
  cpus: 1.0
completion_contract:
  artifacts:
    - path: "${workspace}/out/test-report.md"
      min_bytes: 100
  git:
    require_push: false
  verification:
    required: true
    source: evidence
    timeout_s: 600
deliverables:
  - kind: platform_attachment
    path: "${workspace}/out/test-report.md"
requires:
  - repo
  - platform_id
credentials:
  - kind: platform
---

# talos-test-demo

这是「测试事项」应选择的正式测试技能。它运行仓库中的测试，产出测试报告，
把报告作为附件上传到平台事项，并由裁决器以证据账本核对是否真的跑过测试。

> 注意：`talos-evidence-test` 只是验收用的夹具，不是正式测试技能。

## 执行要求

1. **先读任务正文里的测试目标与测试命令。** 任务指定了测试命令时，以任务命令为准。

2. **任务未指定命令时，按仓库技术栈选择测试命令：**
   - Python 项目优先 `python -m pytest <路径> -q`。
   - 若 pytest 不可用（执行容器默认没有安装 pytest，在线安装会被安全扫描拦截），
     回退到标准库：`python -m unittest discover -s tests -v`。
   - 其他技术栈按仓库实际配置运行（如 `npm test`、`go test ./...`），不得跳过测试。

3. **必须真实执行测试命令。** 不得用 `true`、`echo`、伪造输出等方式制造「跑过」的假象；
   证据账本记录的是真实命令与退出码，模型写什么都改变不了账本。

4. **写测试报告到 `out/test-report.md`。** 报告必须包含：实际执行的命令、完整输出摘要、
   退出码。不得改写或隐瞒失败。

5. **退出码决定结果状态：**
   - 退出码为 0 → `status: done`。
   - 有测试失败 → `status: failed`，并在 `summary` 里写清失败用例，
     让执行器退回重试，不得把失败粉饰成通过。

6. **写 `/task/out/result.json`，格式与现有技能一致。**

```json
{
  "schema": 1,
  "status": "done",
  "summary": "运行了 <命令>，退出码 0，<通过用例数> 个用例通过",
  "artifacts": [
    {"kind": "file", "path": "/work/out/test-report.md"}
  ],
  "subtasks": [],
  "request_review": false,
  "comments": [],
  "self_check": {"verification_ran": true, "notes": "测试命令与退出码见 test-report.md"}
}
```

7. **把 `out/test-report.md` 作为附件上传到 `platform_id` 对应的事项。**
   使用 Flow MCP 的 `create_attachment` 工具：
   - `issue`：任务绑定块里的 `platform_id`（如 `XN3RJ-75756`）
   - `filename`：`test-report.md`
   - `title`：`test-report.md` —— 必须与 filename 完全一致
   - `contentType`：`text/markdown`
   - `base64Content`：文件内容的 base64 编码
   - `sha256`：文件字节的 SHA-256 十六进制摘要

## 规则

- 不操作看板——你没有看板工具。
- 不推送代码（测试事项不要求 git push）。
- 不读取真实凭据。
- 不得跳过测试，也不得伪造测试结果。
