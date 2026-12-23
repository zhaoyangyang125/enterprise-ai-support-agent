# 人工标注格式与校验

标注回答三个问题：一道题该不该答，答对必须包含哪些事实，每个事实的依据在原文哪里。标注只用于离线评测，不得进入提示词、API、Trace 或页面。

## 校验

~~~powershell
python -m scripts.validate_annotations docs/evaluation/enterprise_annotations.jsonl
python -m scripts.validate_annotations 标注.jsonl --questions 题集.csv --corpus 原始文件目录
~~~

第一条命令使用仓库内 `samples/` 的虚构文件和评测代码中的 24 题。第二条用于其他题集，CSV 需含 `id`、`question`、`should_answer`（yes 或 no）。全程离线，不调用模型。

退出码 0 表示合格，非零表示不合格或参数有误。输出只有题号、字段、原因和统计，不含答案或原文。

校验直接读取原始 PDF 和 Excel，不经过本系统的解析、切分和检索。

## 文件格式

UTF-8 的 JSONL。第一行是文件头，之后每行一题，未定义的字段会报错。

| 文件头字段 | 含义 |
|---|---|
| `format_version` | 格式版本，目前为 1 |
| `dataset`、`corpus_version` | 题集名称和语料版本 |
| `documents` | 每个原始文件的文档编号、版本编号、文件名和 SHA-256 |

| 题目字段 | 应答题 | 拒答题 |
|---|---|---|
| `id`、`question` | 必须与题集一致 | 同左 |
| `expectation` | `answer` | `refuse` |
| `reference_answer` | 必填，标准答案 | 留空 |
| `facts` | 必填，答对所必需的事实 | 留空 |
| `evidence` | 必填，关键句及位置 | 留空 |
| `refusal` | 留空 | 必填，`condition` 为 `not_in_corpus`（资料中没有）或 `no_permission`（无权查看），另写 `reason` |
| `note` | 选填，给复核人的说明 | 同左 |
| `annotator`、`review` | 必填 | 必填 |

### 必要事实与关键句

- 只列问题真正要求的事实。标准答案可以更完整，多出的内容不影响判分。
- 每条关键句用 `supports` 指明支持哪些事实，每个事实至少要有一条。
- 同一事实的多条关键句互为替代，命中任意一条即可。需要两句话才能成立的内容，应拆成两个事实。
- PDF 只写 `page`（从 1 开始的物理页）。Excel 写 `sheet` 和单个 `cell`，合并单元格写左上角。
- 关键句要引用完整的句子。程序只确认文字出自原文，发现不了被截掉的否定词或条件，例如原文是「不要打开阀门」，只引用「打开阀门」也能通过。复核人须对照整句。
- 单个单元格（如 `0x180`）可能在别处重复出现，统计命中时必须连同位置比较。
- 图片中的文字标为 `"kind": "image"`。程序只确认该位置有图片，文字须由复核人对照图片确认，统计中单列为 `image_quotes_for_human_check`。

### 规范化规则

比较前仅对全半角变体做 NFKC 转换（保留 ① 与 1、℃ 与 °C 的区别）并去掉全部空白，用来抵消全半角差异和 PDF 换行。大小写、标点和其他文字差异都算不一致。规范化后不足 8 个字的关键句，只有与整个单元格一致时才接受。

单元格读取保存的值，数字和日期不套用 Excel 显示格式。

## 复核

| `review.status` | 含义 | 其他字段 |
|---|---|---|
| `pending` | 待复核，只是初稿 | 复核人、日期和哈希必须为空 |
| `approved` | 通过，才算人工标注 | 必填 |
| `changes_requested` | 需要修改 | 必填 |

复核人不能是起草者。`reviewed_on` 为 YYYY-MM-DD，不能晚于次日。`content_sha256` 由 `app.evaluation.annotations.content_sha256` 计算，包含文件头、题目的全部内容和复核结论。复核后只要改动题目、答案、语料或结论，校验就会失败，必须重新复核。它用来发现误改，不能防止有人重新计算哈希，也无法证明复核人真的看过，这些由流程保证。

企业样本 24 题由 AI 起草，目前全部待复核，不能计入正式统计。

## 受限语料

PRIUS 手册和保安基准的原文、标准答案及关键句只保存在仓库外，用 `--corpus` 指定本地目录校验，不提交标注文件。目前支持 PDF 和 XLSX。
