# 001｜相邻阶段的显示顺序不稳定

- 环境为 Windows、Python 3.12、临时 SQLite，基于 3b3e22f 的 Week 02 开发版。首次失败发生在加入记录序号之前，临时库的 Trace ID 未保留。
- 复现命令为 `python -m pytest tests/api/test_trace_detail.py -k retry_tree`。测试用离线路由模拟一次超时和一次成功重试。
- 预期根节点、认证、工具、生成和两次尝试按进入顺序返回。首次执行在 test_retry_tree_totals_and_access 的父 ID 断言失败，同批其余四项通过。
- 仅按 started_at 排序无法保证同一时刻记录的先后。现在写入时把请求内序号放入 attributes.position，读取时按该序号排列。未发现跨请求关联。
- 修复后同组 5 项通过。旧记录没有序号，仍按开始时间显示。首次失败未保留时间戳快照，无法确认当次是否恰好同刻。
