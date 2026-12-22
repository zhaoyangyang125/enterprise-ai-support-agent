# Week 02｜一次超时，最后为什么还能成功？

**本周成果**　从「リクエスト履歴」打开一个 Trace，沿父子关系找到模型调用。离线测试让第一次调用超时、第二次成功，验证失败原因、重试序号和总量，[独立 QA 已通过](https://github.com/zhaoyangyang125/enterprise-ai-support-agent/pull/18#issuecomment-7879938542)。真实账单尚未核对。

**关键代码**　[中间件](../../app/api/request_tracing.py) 调用 [capture、stage 和 model_call](../../app/tracing.py) 建立请求上下文。[DashScope](../../app/services/dashscope_rag_providers.py) 每次尝试单独计时。[get_trace](../../app/api/traces.py) 汇总用量，[renderTraceDetail](../../app/static/app.js) 显示执行树。

**设计取舍**　在父阶段重复计入 Token 会高估成本。这里只汇总模型调用，某次调用缺少用量时保留未知。缺点是只要一次超时没有返回用量，就无法给出完整总数。

## 面试练习

1. 为什么 HTTP 200 还会出现失败？
   再試行で成功した場合でも、最初のタイムアウトを個別に記録します。最終結果と途中の失敗を分けることで、遅延の原因を追えます。
2. 如何防止并发请求串号？
   リクエストごとに ContextVar で親の ID を管理し、処理が終わると元に戻します。並行テストでは異なるリクエスト間で ID が混ざらないことを確認しました。
3. 没拿到 Token 怎么算？
   呼び出しがなければゼロです。呼び出したのに使用量が返らない場合は不明とし、料金を過小評価しないようにしています。
