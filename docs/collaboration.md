# Codex 与 Claude 开发及独立验收流程

仓库为 [enterprise-ai-support-agent](https://github.com/zhaoyangyang125/enterprise-ai-support-agent)。本流程采用人工发起、GitHub 留档的方式。推送不会自动启动另一个助手。Codex 统一负责项目管理、技术设计、任务分配和最终验收。Claude 按 Codex 分配执行开发和测试。负责人决定是否合并。

Claude 执行开发任务时只在同级独立开发克隆 `enterprise-ai-support-agent-claude-dev` 工作，禁止在主克隆或 QA 克隆开发。开工核对远端、指定分支、基线 SHA 和干净工作树，异常时停止并报告。按任务限定文件和验收条件自测，将本次文件（含新增文件）暂存，用 `git diff --cached --binary --output=../handoff.patch` 导出补丁（已有同名文件时另取新名）。检查脱敏后通过双方可访问的私有共享目录或任务附件交付补丁、基线 SHA、测试命令和结果。Codex 在干净分支核对基线，执行 `git apply --check handoff.patch`，应用、审查、复测后提交和推送。

独立验证默认由未参与实现的负责人承担，也认可负责人指定的全新隔离 QA 会话（含 Claude）。该会话只使用 QA 克隆和授权测试资料，不继承开发对话或访问开发克隆。参与实现或集成者不能签署同一变更的独立结论。缺少独立验证时标记待验收，禁止合并。最新 SHA 获独立 PASS 且必需 CI 全部通过后才可交负责人决定合并。开发者不得访问留出样本或盲测答案，既有 QA 语料不得用于调参。

## 工作入口

- 开发端在主克隆读取 [AGENTS.md](../AGENTS.md)。Claude 开发端在 `enterprise-ai-support-agent-claude-dev` 读取 [CLAUDE.md](../CLAUDE.md)。QA 端在同级独立克隆 enterprise-ai-support-agent-qa 读取 [CLAUDE.md](../CLAUDE.md)。各克隆各用自己的虚拟环境、临时数据库、文件存储和索引。
- 以 [16 周计划](16周开发计划.md) 和 [界面验收](求职作品集界面设计与演示计划.md) 为准。每周把 Issue 关联到[对应的 Milestone](https://github.com/zhaoyangyang125/enterprise-ai-support-agent/milestones)。未排期想法进入[产品构想](产品构想.md)。
- 用户授权的仓库操作才可执行。只记录需求、决策、差异、命令和脱敏证据，不上传密钥、原始业务数据、数据库、私有日志或聊天全文。

## 一次交付

1. Codex 按负责人授权确定 Issue 和验收范围。使用[功能](../.github/ISSUE_TEMPLATE/feature.md)或[缺陷](../.github/ISSUE_TEMPLATE/bug.md)模板，列出正常、异常和权限边界。Week 0 直接按初始化 PR 的清单验收。
2. Codex 从最新 main 创建并推送功能分支，将分支名和基线 SHA 分配给开发者。Codex 集成自测后按 [PR 模板](../.github/pull_request_template.md)提交证据，标注对应 Issue 和待测 head SHA。独立 QA 尚未完成时保持未勾选。
3. Codex 把 PR 链接交给独立验证者。验证者核对远端、工作树及当前 head SHA，检查差异后运行适用测试。下方 PowerShell 片段仅用于干净的 QA 克隆。PR 号由委托人提供。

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

4. 验证者重新确认 PR 未更新。分配复核任务不授权评论。仅经负责人明确授权后在 PR 发表评论，列出测试 SHA、环境、命令、通过项、未运行项及原因、缺陷复现步骤和预期/实际结果。结论用 PASS、CHANGES REQUESTED 或 BLOCKED。共用 GitHub 账号时以 **[Claude QA]** 和 **[Codex]** 区分评论，不用作者自批代替独立验证。
5. Codex 读取反馈，在原分支修复并记录新 SHA。独立验证者对新版本复测，旧结论仅适用于旧 SHA。主控核对最新结果与必要检查，完成最终验收后交负责人决定合并。合并后更新清单和对应周次的[学习卡](learning/)，按需补充 [ADR](adr/) 和[失败分析](failure-analysis/)。

## 测试和费用

纯文档变更检查差异、链接、周次和模板即可。代码变更先审查测试入口，再在隔离环境中按需运行 `python -m pytest -q`、`node --test tests/*.test.cjs` 或指定用例。不要在开发库或生产库运行 seed。第 1 周建立基础 CI，第 14 周增加质量门槛。Week 0 只约定流程，不启用自动代理。

### 隔离原则

- 在无真实服务凭证的隔离进程中运行 QA。不要复制开发端 .env、数据库或索引。常规离线 QA 与 CI 均显式设置 `RUN_GOOGLE_OCR_LIVE=0` 和 `RUN_GEMINI_VISION_LIVE=0`，现有两个测试只在对应值为 1 时启用。仓库没有通用 LIVE_TESTS 开关。
- CI 不注入模型、OCR 或云服务密钥，测试阶段禁用外部推理请求，使用临时目录与固定响应。启动前只检查凭证是否存在，不打印值；发现继承凭证或不能确认隔离时暂停相应测试。
- 第 4、5、6、12 周的评测逻辑用获准的脱敏开发集回放验证。记录来源版本和哈希，去除敏感字段，禁止将盲测题、答案或完整运行轨迹写入 fixture。

### 语料边界

1. 第 6 周结束前先发布工单字段约定（id、正文、引用编号列表、来源定位）和虚构示例。第 7 周由负责人指定的未参与开发的隔离 QA 制作者将引用视作无向边，按连通分量整体分组，近重复工单并入同一组。校验跨集引用为零后再冻结拆分。由该制作者在开发者无权访问的独立环境制作保留样本并直接移交负责人保管，负责人将最终题目、答案、证据及判分清单保存在开发端无权访问的独立位置。QA 克隆本身不提供权限隔离。公开仓库仅保留匿名 ID、分组计数、版本和整包 SHA-256，不提交可推导答案的生成种子。
2. 第 12 周先固定代码 SHA、配置、模型和评分规则。负责人核对哈希并在隔离环境启封，授权执行者按预算运行四组。只回传审核过的汇总与脱敏失败分析；泄露或用于调参的样本退出盲测并重新划分。
3. 独立 QA 回归另用原创多页 PDF、多工作表 Excel、嵌套表格、页眉页脚、图片、扫描件、中日文混排和多层引用工单。仅借鉴手册结构。生成器、参数、哈希与样本存放在 QA 工作树外的专用目录，保证克隆干净。使用临时库和索引；离线回放只验证流程，真实 OCR 与模型质量另行验收。这批数据不参与调参或最终评分。

PR 自动检查仅离线运行。负责人已授权 Claude 在独立评测中按统一预算调用模型 API，预算内无需逐次申请。真实评测按开发计划单独估算费用，在月度金额和预警值明确前不启动。余额不足、接近上限或无法核实用量时暂停并告知负责人，不自动充值。 第 1 周由负责人记录月上限、币种与预警值，未确认按 USD 0。Milestone 以日本当地周日为计划日期，GitHub 的 UTC 日期字段不作小时级截止时间。
