# Text2SQL 评测记录

V1 基线来自 `f0f2ee2d9fc16890a59cd81249e87804e192afd2`。2026 年 12 月 8 日的离线评测使用 Windows x64、Python 3.11.16 和 SQLite 3.53.1。V1 与 V2 共享由原版种子脚本生成的电商数据、Schema 和 68 道题。复现时使用本检出目录的 `data/ecommerce.db`，并核对报告中的 SHA-256。

## 已实测

| 验证 | 结果 | 原始文件 |
| --- | --- | --- |
| V1 黄金 SQL 回放 | 68 题 × 3 轮，204/204 | [V1 SQL 回放](../output/baseline/v1-sql-replay.json) |
| V2 黄金 SQL 回放 | 68 题 × 3 轮，204/204 | [V2 SQL 回放](../output/baseline/v2-sql-replay.json) |
| V2 独立留出 | 15 条黄金查询和 5 条校验用例均通过 | [留出结果](../output/baseline/v2-offline-holdout.json) |
| Checkpoint | 在第二个节点开始后杀掉子进程。恢复时首节点保持一次执行，成功回复只有一条 | [恢复测试](../tests/test_runtime.py) |
| MCP | 列出两个工具并查询到 2,000 笔订单。覆盖非法参数、未知库、写 SQL、超时和关闭 | [MCP 测试](../tests/test_mcp_integration.py) |
| Schema 索引 | 真实 ChromaDB 和固定向量验证建索引、热复用和版本隔离 | [索引测试](../tests/test_schema_retrieval.py) |

离线 mean、P50、P95 衡量单条黄金 SQL 的 SQLite 回放延迟。历史模型数据在 [原版 comparison.json](../output/comparison.json)。

## 可复现缺陷

| 输入 | V1 | V2 |
| --- | --- | --- |
| 查询 SQLite 内部目录 | 执行成功，返回 48 行元数据 | 返回 `FORBIDDEN_SQL`，结果为空 |
| 订单查询显式 `LIMIT 800` | 返回 800 行 | 返回 500 行并标记截断 |
| 两个子查询互相依赖 | 返回未解决顺序 `[1, 2]` | 执行前返回 `DEPENDENCY_FAILED` |
| 固定问「一共有多少笔订单？」 | 模型夹具调用 7 次 | 模型夹具调用 5 次，SQLite 返回 2,000 |

同一道简单题的 V2 消融为 `legacy_nodes=7`、`no_reflection=6`、`conditional_review=6`、`optimized=5`，全程用同一数据库和固定模型响应。[V1 控制实验](../output/baseline/v1-offline-controls.json) · [V2 组合路径](../output/baseline/v2-optimized-controls.json)

## 数据与判分

- 68 道原题保留原内容和难度。必要表和字段由黄金 SQL 的语法树提取。留出集包含 15 道业务题和 5 道权限校验题，表和字段由人工标注。追问题包含上一轮用户问题。
- 简单和中等题按完整结果和排序约定比对。复杂题分别报告编排路径、子任务成功和最终可执行结果。使用固定 judge 时需人工复核争议样本。
- 模型调用、工具事件、Schema 召回和 SQL 执行分项记录。通过 `--include-rows` 可为本地人工复核显式保存完整结果行。
- 业务词典由数据库实际字段定义销量、折前/折后销售额和订单级退货率。原题存在多个销售额口径，判分沿用各题原有黄金 SQL。

## 复现命令

```powershell
uv run --no-sync pytest -q
uv run --no-sync python scripts/run_evaluation.py --offline --rounds 3
uv run --no-sync python scripts/run_evaluation.py --offline --dataset holdout
uv run --no-sync python scripts/replay_controls.py --variant optimized
uv run --no-sync python scripts/mcp_demo.py
```

配置项目模型后可用同一评测器跑真实对照：

```powershell
uv run --no-sync python scripts/run_evaluation.py --tag v2-optimized --route-variant optimized --rounds 3 --cache cold
uv run --no-sync python scripts/run_evaluation.py --tag v2-warm --rounds 3 --cache warm
uv run --no-sync python scripts/run_evaluation.py --tag v2-full-schema --schema-mode full --rounds 3
uv run --no-sync python scripts/run_evaluation.py --tag v2-holdout --dataset holdout --rounds 3
uv run --no-sync python scripts/analyze_bad_cases.py deepseek_v4_flash
```

V1 在固定 SHA 上独立检出，然后复制同一数据库。可用 `--v1-python` 指定安装了 [V1 锁定依赖](../output/baseline/v1-resolved-requirements.txt) 的 Python。V1 Worker 和 V2 使用相同判分代码。

```powershell
git clone --no-hardlinks . ..\Text2SQL-v1
git -C ..\Text2SQL-v1 switch --detach f0f2ee2d9fc16890a59cd81249e87804e192afd2
Copy-Item data\ecommerce.db ..\Text2SQL-v1\data\ecommerce.db
uv run --no-sync python scripts/run_evaluation.py --v1-checkout ..\Text2SQL-v1 --tag v1 --rounds 3 --cache cold
```

消融时另外测试 `legacy_nodes`、`no_reflection` 和 `conditional_review`。同一模型、数据、黄金 SQL 和 Schema 配置分别运行冷、热两组。按需设置 `RAG_BUSINESS_METRICS=1` 比较业务词典的效果。

## 真实评测与 Redis

真实 DeepSeek 首轮对照、简单题消融、独立留出集和中断原因见 [真实模型评测](LIVE_EVAL.md)。Redis Streams 的断线回放、异常恢复和提交吞吐见 [Redis 验收](REDIS_TESTS.md)。
