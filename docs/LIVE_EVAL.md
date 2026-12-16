# Text2SQL 真实模型与 Redis 验收记录

当前的 Magpie 实测使用 Pi 配置中的 `trae/DeepSeek-V4.1-Flash-max`。运行配置、结果和复跑命令见 [Pi 与 Magpie 模型评测](MAGPIE_EVAL.md)。

## 官方 DeepSeek 接口历史批次

以下历史批次通过 DeepSeek 官方 Chat Completions 接口调用 `deepseek-flash`。V1 与 V2 显式关闭 Thinking，使用同一份 SQLite 文件、68 道原题、Schema 和判分器。模型调用使用全量 Schema，本地向量召回另有独立实验。V1 的图来自 `f0f2ee2`。DeepSeek 模型别名和 Thinking 设置见官方说明。[DeepSeek 首次调用](https://api-docs.deepseek.com/) · [Thinking 设置](https://api-docs.deepseek.com/guides/thinking_mode/)

## 首轮同题对照

| 难度 | V1 结果匹配 | V2 `optimized` 结果匹配 |
| --- | ---: | ---: |
| 简单 | 29/29 | 29/29 |
| 中等 | 24/29 | 23/29 |
| 复杂 | 3/10 | 3/10 |

两版各有 7 道复杂题进入编排。V1 执行的 15/15 个子任务成功，V2 执行的 17/17 个子任务成功。上表统计最终结果是否匹配黄金 SQL。

| 简单题指标 | V1 | V2 `optimized` | 变化 |
| --- | ---: | ---: | ---: |
| 平均模型请求数 | 7.000 | 5.034 | ↓ 28.1% |
| 平均模型 Token | 15,297.5 | 8,207.8 | ↓ 46.3% |
| 平均耗时 | 12.018 秒 | 6.391 秒 | ↓ 46.8% |

真实模型简单题消融共 4 条路由，每条都跑原有 29 道简单题：

| V2 路由 | 结果匹配 | 平均调用 | 平均 Token | 平均耗时 |
| --- | ---: | ---: | ---: | ---: |
| `legacy_nodes` | 29/29 | 7.000 | 15,233.3 | 8.340 秒 |
| `no_reflection` | 29/29 | 6.000 | 10,506.8 | 7.360 秒 |
| `conditional_review` | 29/29 | 6.034 | 12,950.7 | 6.970 秒 |
| `optimized` | 29/29 | 5.034 | 8,207.8 | 6.391 秒 |

消融和首轮对照分批运行，网络与并发条件有波动。各轮的中位数、P95、任务状态及逐题 Trace 见本地原始报告。

## 真实差异与调整

- **第 43 题，按支付方式统计。** 初版对支付记录使用 `COUNT(*)`，并汇总所有状态的金额。核对 SQLite 后补充了订单粒度和成功付款规则。调整后的实际 SQL 使用 `COUNT(DISTINCT order_id)` 与 `status = '成功'`，该题回归已通过。
- **第 30 题，按评级统计平均订单金额。** 初版 V2 自动去重后改变了均值的统计粒度，V1 按原题采用评价记录和订单明细关联。调整后的组合路由仍有差异。这是中等题验收尚未通过的单例之一。
- **第 66 题，累计销售额与库存价值。** 初版真实 Trace 里，后继查询使用了前一查询的部分商品列表。现已让依赖结果标记截断，并在提示中允许通过前置 SQL 重建集合。该题的真实复测被服务端额度错误中断。
- **追问指代。** 修复了「该区域」「这两类商品」等开头未触发补全的问题。留出集 H03 的真实复测从把「这一地区」当作查询字面值，变为继承上一轮的「华东」，SQL 结果匹配参考答案。
- 新增 `simple_optimized` 默认路由，简单题使用已测策略，中等和复杂题恢复完整单查询审查。串行编排的子查询沿用原版的 Review 粒度。该配置的全量模型验收待服务恢复。

## 三轮回归状态

V1 三轮共 204 题成功返回模型结果，简单 87/87、中等 71/87、复杂 9/30。首版 V2 完整跑完一轮，留出集 15 道业务题匹配 9 道，另外 5 道权限题沿用真实 SQLite 的离线结果。

修订版 V2 的三轮计划中，54 道题得到完整模型结果，其中 51 道匹配，另有 150 道在模型调用中断。用相同的 54 道题取 V1 首轮结果，对应基线是 52/54。修订后的留出业务题有 12 道得到完整模型结果，8 道匹配。报告保存了中断前的模型及工具 Trace。

中断后直接向 DeepSeek 发最小的 JSON 请求，服务端返回 **HTTP 402 `insufficient_balance_error`**。当时的评测器把 150 道受影响的题记作 `MODEL_REQUEST_FAILED`。之后引入的 `bench_live.py` 将 HTTP 402 记录为 `MODEL_BALANCE_EXHAUSTED`，遇到凭据或额度错误会停止调度尚未开始的题。中断样本的模型质量、成本和耗时不计入可比较的结论。

用真实 Redis Worker 再现此故障。API 返回 202，后台实际调用 DeepSeek 一次，任务持久化为 FAILED，事件流只有一条失败终态。用三道题验证评测器时，第一道触发额度错误，后两道未发送。[Redis 失败终态证据](../output/baseline/live-redis-provider-failure.json)

## 原始数据与复跑

本地交付目录的 `output/live/` 保存历史运行的完整 JSON，含每题结果、节点和工具 Trace、用量、延迟与 Schema 覆盖。简表与版本见 [live-model-summary.json](../output/baseline/live-model-summary.json)。`26d2b89` 的历史结果来自当时的评测工具。以下命令使用当前工具、同一演示库和 V1 SHA 发起独立实测。

```powershell
uv run --no-sync python scripts/bench_live.py --variants v1 simple_optimized --v1-checkout ..\Text2SQL-v1 --jobs 16 --rounds 3 --scratch output\live\cache --output output\live\acceptance.json
uv run --no-sync python scripts/bench_live.py --variants simple_optimized --dataset holdout --jobs 8 --scratch output\live\holdout-cache --output output\live\holdout-acceptance.json
```

当前工具生成的 JSONL 可用相同命令和源代码续跑，保留已完成的题，并重试记录为 `MODEL_AUTH_FAILED`、`MODEL_BALANCE_EXHAUSTED` 或 `MODEL_UNAVAILABLE` 的题。历史 JSON 与当前 JSONL 属于不同格式，新一轮评测应使用新的输出路径。Redis 故障验证以真实 Redis 运行固定响应 Graph，只衡量恢复行为。
