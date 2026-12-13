# Week 0｜Codex 开发与 Claude Code 独立 QA

仓库为 [enterprise-ai-support-agent](https://github.com/zhaoyangyang125/enterprise-ai-support-agent)。本流程采用人工发起、GitHub 留档的方式。推送不会自动启动另一个助手。由项目负责人分别在两个客户端发起任务，并决定是否合并。

## 工作入口

- 开发端在主克隆读取 [AGENTS.md](../AGENTS.md)。QA 端在同级独立克隆 enterprise-ai-support-agent-qa 读取 [CLAUDE.md](../CLAUDE.md)。两个目录各用自己的虚拟环境、临时数据库、文件存储和索引。
- 以 [16 周计划](16周开发计划.md) 和 [界面验收](求职作品集界面设计与演示计划.md) 为准。每周把 Issue 关联到[对应的 Milestone](https://github.com/zhaoyangyang125/enterprise-ai-support-agent/milestones)。未排期想法进入[产品构想](产品构想.md)。
- 用户授权的仓库操作才可执行。只记录需求、决策、差异、命令和脱敏证据，不上传密钥、原始业务数据、数据库、私有日志或聊天全文。

## 一次交付

1. 负责人确定 Issue 和验收范围。使用[功能](../.github/ISSUE_TEMPLATE/feature.md)或[缺陷](../.github/ISSUE_TEMPLATE/bug.md)模板，列出正常、异常和权限边界。Week 0 直接按初始化 PR 的清单验收。
2. Codex 从最新 main 创建独立分支，自测后按 [PR 模板](../.github/pull_request_template.md)提交证据，标注对应 Issue 和待测 head SHA。独立 QA 尚未完成时保持未勾选。
3. 负责人把 PR 链接交给 Claude。Claude 核对远端、工作树及当前 head SHA，检查差异后运行适用测试。下方 PowerShell 片段仅用于干净的 QA 克隆。PR 号由委托人提供。

~~~powershell
$pr = Read-Host 'PR number'
$pr = [int]$pr
if ($pr -lt 1) { throw 'Invalid PR number' }
$changes = git status --porcelain
if ($LASTEXITCODE -ne 0 -or $changes) { throw 'Check QA working tree' }
$sha = gh pr view $pr --json headRefOid --jq .headRefOid
if ($LASTEXITCODE -ne 0 -or $sha -notmatch '^[0-9a-f]{40}$') { throw 'Cannot verify PR' }
git fetch origin "refs/pull/$pr/head"
if ($LASTEXITCODE -ne 0 -or (git rev-parse FETCH_HEAD) -ne $sha) { throw 'PR changed' }
git switch --detach $sha
if ($LASTEXITCODE -ne 0 -or (git rev-parse HEAD) -ne $sha) { throw 'Wrong checkout' }
~~~

4. Claude 重新确认 PR 未更新。经用户明确授权后在 PR 发表评论，列出测试 SHA、环境、命令、通过项、未运行项及原因、缺陷复现步骤和预期/实际结果。结论用 PASS、CHANGES REQUESTED 或 BLOCKED。共用 GitHub 账号时以 **[Claude QA]** 和 **[Codex]** 区分评论，不用作者自批代替独立验证。
5. Codex 读取反馈，在原分支修复并记录新 SHA。Claude 对新版本复测，旧结论仅适用于旧 SHA。主控核对最新结果与必要检查，交负责人验收。合并后更新清单和对应周次的[学习卡](learning/)，按需补充 [ADR](adr/) 和[失败分析](failure-analysis/)。

## 测试和费用

纯文档变更检查差异、链接、周次和模板即可。代码变更先审查测试入口，再在隔离环境中按需运行 `python -m pytest -q`、`node --test tests/*.test.cjs` 或指定用例。不要在开发库或生产库运行 seed。默认关闭所有 live 测试。第 14 周再接入确定性 CI，本次没有启用云端自动代理。

PR 和 QA 不触发付费模型。真实评测按开发计划单独估算费用，在月度金额和预警值明确前不启动。余额不足、接近上限或无法核实用量时暂停并告知负责人，不自动充值。
