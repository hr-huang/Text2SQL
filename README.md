# Enterprise Text2SQL V2

用中文提问，通过 LangGraph 检索 SQLite 电商库的 Schema、生成并验证 SQL，再解释查询结果。原有 Web 前端支持连续追问、逐节点进度和任务恢复。演示库包含 27 张表、200 个商品和 2,000 笔订单。

## Windows 启动

在本目录的 PowerShell 运行：

```powershell
.\setup.ps1
uv run --no-sync python -m app.main
```

`setup.ps1` 会复用已可用的 uv。缺少 uv 时，会下载固定版本的 Windows 可执行文件，校验 SHA-256 后放入项目的 `.tools`，再从 `uv.lock` 创建 Python 环境。首次运行还会初始化电商数据，并复制一份 `.env.example` 到 `.env`。脚本末尾会打印下一条启动命令。可以通过 `.\setup.ps1 -LocalUv` 强制使用项目内的 uv。

启动后访问 [电商问答页面](http://127.0.0.1:8000/demo) 或 [API 文档](http://127.0.0.1:8000/docs)。在 `.env` 填写模型预设对应的 Key 和兼容接口地址后，可以提问：

- 2025 年华东地区一共有多少笔订单？
- 那按订单状态分别是多少？
- 折后销售额最高的 5 个商品是哪些？
- 它们的销售件数呢？

选择「新对话」开启独立会话。网络恢复后，当前页面自动续读未收到的流程事件。刷新原标签页也可接续查看任务。

## Linux 或 macOS

安装 uv 后运行：

```bash
uv sync --locked
cp -n .env.example .env
test -f data/ecommerce.db || uv run --no-sync python scripts/init_ecommerce_db.py
uv run --no-sync python -m app.main
```

## Redis 模式

`docker compose up --build` 会启动单机 API、Worker 和 Redis，并生成缺失的演示数据库。API 端口默认只绑定宿主机的 127.0.0.1。SQLite 状态和 Redis AOF 各自使用持久卷。停止后再次启动会复用卷。

本机已有 Redis 7 或更新版本时，可在 `.env` 将 `TEXT2SQL_TASK_MODE` 设为 `redis` 并设置 `TEXT2SQL_REDIS_URL`，然后在两个终端从项目根目录启动：

```powershell
# 终端一
uv run --no-sync python -m app.main
# 终端二
uv run --no-sync python -m app.runtime.worker
```

两个进程使用同一个 `TEXT2SQL_RUNTIME_DIR` 和 Redis 数据库。每套实例应使用独立的 Redis 数据库。替换 Worker 前先确认旧进程已退出。普通的 Python 或单镜像启动默认使用 SQLite 直连模式。

| 接口 | 用途 |
| --- | --- |
| `POST /api/tasks` | 提交问题并立即取得 HTTP 202、任务 ID 和会话 ID。可传原会话 ID 与幂等键 |
| `GET /api/tasks/{task_id}` | 查看 SQLite 中的状态、结果或错误 |
| `GET /api/tasks/{task_id}/events` | SSE 推送节点事件，用 `Last-Event-ID` 或 `after` 回放该序号之后的记录 |
| `POST /api/text2sql`、`POST /api/text2sql/stream` | 兼容现有同步调用和旧版流式事件格式 |

调用方需在后续请求保留提交时收到的会话 Cookie。Redis 暂时无法接单时，API 仍返回 202，任务状态保持 `PENDING`，并通过 `dispatch_error` 提示等待补发。SSE 订阅与 Worker 执行独立。

## 执行链路

1. 根据服务端会话读取最近已完成的问题、指标、时间范围和结果标识。仅在指代或追问需要时调用模型补全。
2. 保留 ChromaDB、BM25、RRF 和 Rerank。缺少 SiliconFlow 配置时使用全量 Schema。索引目录按数据源、Schema 版本和检索模型隔离。
3. SQL 先通过 SQLGlot 和 SQLite 自身的字段及权限检查。常规简单查询直接执行。复杂关联、业务指标和高级 SQL 结构可触发 Review；改写后的 SQL 再次通过校验。
4. 主链路直接使用只读服务。修复 Agent 使用本地 MCP stdio 的 `get_schema` 和 `execute_readonly_sql`。修复后的查询若执行成功，Graph 直接用已返回的结果回答。
5. 一个任务最多执行三次修复，并有工具、模型请求和总耗时上限。查询最多返回 500 行，同时受响应体大小限制。接口通过 `truncated` 标明触及边界的结果。

[架构与会话恢复](docs/ARCHITECTURE.md)

## 配置

| 配置 | 默认行为 |
| --- | --- |
| `LLM_PRESET` | 使用 `deepseek_v4_flash`，读取对应的 `_KEY`、`_URL` 和 `_MODEL` |
| `SILICONFLOW_API_KEY` | 空值时走全量 Schema |
| `RAG_MODE` | `configured` 允许混合检索，`full` 强制全量 |
| `RAG_BUSINESS_METRICS` | 默认关闭指标提示，可开启用于消融评测 |
| `TEXT2SQL_ROUTE_VARIANT` | `simple_optimized` 优化简单题，保留中等和复杂题的完整 Review |
| `TEXT2SQL_RUNTIME_DIR` | `data/runtime` 保存运行状态和 Checkpoint |
| `TEXT2SQL_TASK_MODE` | `direct`，Compose 使用 `redis` |
| `TEXT2SQL_REDIS_URL` | `redis://127.0.0.1:6379/0`，Compose 走独立 Redis 服务 |
| `TEXT2SQL_WORKER_CONCURRENCY` | 单 Worker 并行执行最多 2 个会话 |
| `TEXT2SQL_WORKER_MAX_ATTEMPTS` | Redis 模式可恢复错误最多执行 3 次 |
| `TEXT2SQL_TASK_RETENTION_SECONDS` | Redis 模式下，已结束任务的详情、事件及 Checkpoint 默认保留 7 天 |
| `TEXT2SQL_TASK_TIMEOUT` | 首次执行起算，单任务默认 300 秒。恢复时沿用原预算 |
| `TEXT2SQL_CONTEXT_TOKENS` | 4,096 的保守历史上下文估算预算 |

使用自己的 SQLite 数据库时，先运行 `uv run --no-sync python scripts/build_schema_catalog.py data/mydb.db mydb`，检查生成目录中允许查询的表和列，然后在 `app/services/datasources.py` 的 `DATASOURCES` 配置固定数据文件与 Schema 路径。为了保持演示数据源兼容，原 `ecommerce_db` 支持服务端 `TEXT2SQL_DB_PATH` 和 `TEXT2SQL_CATALOG_PATH` 覆盖。

服务面向本机可信演示环境。浏览器使用服务端发放的会话凭证隔离对话。共享部署前需要真实鉴权和独立的数据权限设计。

## 测试和评测

```powershell
uv run --no-sync pytest -q
uv run --no-sync python scripts/run_evaluation.py --offline --rounds 3
uv run --no-sync python scripts/check_holdout.py
uv run --no-sync python scripts/mcp_demo.py
```

原 68 道题和历史对比文件均保留。另有 20 道留出用例，覆盖追问、业务口径、多跳查询和只读边界。线下回放量的是黄金 SQL、字段标签和防护的回归。真实模型准确率、延迟和 Token 效果需要配置模型后实测。

[离线对照与复现](docs/EVAL.md) · [真实模型评测](docs/LIVE_EVAL.md) · [Schema 检索](docs/SCHEMA_RETRIEVAL.md) · [Redis 与压测结果](docs/REDIS_TESTS.md)

[Redis 断线与 Locust 测试](docs/REDIS_TESTS.md)

## License

[MIT](LICENSE)
