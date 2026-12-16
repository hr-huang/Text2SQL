# Text2SQL V2

**用中文查询电商数据，查看生成的 SQL、查询结果和执行进度。** 项目基于 Python、FastAPI 和 LangGraph，使用 SQLite 演示库。单机可直接运行，也支持通过 Redis Streams 将查询交给后台 Worker。

[快速启动](#快速启动) · [架构与恢复机制](docs/ARCHITECTURE.md) · [测试与评测](#测试与评测)

## 体验示例

演示库有 **27 张表、200 个商品和 2,000 笔订单**。打开 Web 页面，在同一会话连续提问：

1. 折后销售额最高的 5 个商品是哪些？
2. 它们各卖了多少件？

第二问会用到上一轮确定的商品范围。页面展示执行进度、生成的 SQL 和结果。刷新页面后，可以重新看到当前任务及其进度。

## 工程设计

```mermaid
flowchart LR
    UI["Web / API"] --> Context["会话上下文与查询路由"]
    Context --> SQL["Schema 检索与 SQL 生成"]
    SQL --> Guard["SQL 校验与执行"]
    Guard --> DB[("SQLite 只读查询")]
    DB --> Result["答案、SQL 与执行进度"]
```

- **查询规划**。常规查询走短路径。复杂问题可以拆成多个有依赖的子查询，传递前置 SQL 和受预算约束的结果预览。Schema 支持 ChromaDB 与 BM25 混合检索，缺少向量模型配置时读取全量 Schema。[Schema 检索实验](docs/SCHEMA_RETRIEVAL.md)
- **只读执行**。SQLGlot 校验 SQL 结构，SQLite 在只读连接中限制表、字段、运行时间和返回行数。遇到可修复错误时，Agent 通过本地 MCP 工具查看授权 Schema 并执行修复后的 SQL。[SQL 边界与 MCP](docs/ARCHITECTURE.md#sql-执行和上下文)
- **任务恢复**。SQLite 保存会话、任务、事件与 LangGraph Checkpoint。Redis 模式下，Streams 负责投递，Worker 先持久化结果再确认消息。Worker 中断后可从已保存的状态恢复，未完成的节点可能重跑。浏览器通过 SSE 续接或回放事件。[故障验证与恢复](docs/REDIS_TESTS.md)

## 测试与评测

| 验证项 | 结果 |
| --- | --- |
| 自动化测试 | **61 项通过**，覆盖 SQL 执行边界、多轮对话、SSE、MCP 和 Redis 7.4.2 故障恢复 |
| 原题离线回放 | **204/204**，68 道原题的参考 SQL 各执行 3 轮 |
| 留出集离线验证 | **20/20**，含业务参考 SQL 和权限拒绝用例 |
| 发布版真实模型抽测 | Magpie DeepSeek **3/3** 匹配参考结果，三道均为单查询。完整对照受模型请求失败影响，整体准确率仍待验证 |

[离线评测与复现](docs/EVAL.md) · [Magpie 真实模型结果](docs/MAGPIE_EVAL.md) · [历史模型对照](docs/LIVE_EVAL.md)

## 快速启动

```bash
git clone https://github.com/hr-huang/Text2SQL.git
cd Text2SQL
```

### Windows

在 PowerShell 运行：

```powershell
.\setup.ps1
```

脚本会在缺少可用 uv 时自动下载并校验 uv，根据锁文件安装依赖，并初始化缺失的演示库和 `.env`。

在 `.env` 选择 `LLM_PRESET`，填写对应的模型地址、模型 ID 和 API Key。默认预设读取 `DEEPSEEK_V4_FLASH_URL`、`DEEPSEEK_V4_FLASH_MODEL` 和 `DEEPSEEK_V4_FLASH_KEY`。配置后启动：

```powershell
.\.venv\Scripts\python.exe -m app.main
```

### Linux 或 macOS

安装 uv 0.12.18 或更新版本后，在仓库目录运行：

```bash
uv sync --locked
test -f .env || cp .env.example .env
test -f data/ecommerce.db || uv run --no-sync python scripts/init_ecommerce_db.py
```

填写同样的模型配置，再运行 `uv run --no-sync python -m app.main`。

服务默认使用 SQLite 直连模式。启动后可打开 [Web 演示](http://127.0.0.1:8000/demo) 或 [Swagger API](http://127.0.0.1:8000/docs)。

### 后台任务模式

使用 Docker Compose v2，填写 `.env` 后运行 `docker compose up --build`，在本机启动 API、Worker 和 Redis。新任务通过 `POST /api/tasks` 提交，通过 `GET /api/tasks/{task_id}/events` 订阅进度。项目按本机演示场景配置，公开部署需要接入身份验证和数据授权。[接口与运行模式](docs/ARCHITECTURE.md)

### 无需模型密钥的验证

初始化演示库后，在 Windows 的 PowerShell 中执行以下命令。Linux 或 macOS 可用 `uv run --no-sync python` 调用相同的脚本。

```powershell
.\.venv\Scripts\python.exe scripts/run_evaluation.py --offline --rounds 3
.\.venv\Scripts\python.exe scripts/check_holdout.py
.\.venv\Scripts\python.exe scripts/mcp_demo.py
```
