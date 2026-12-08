# Text2SQL V2 架构

```mermaid
flowchart TD
    B[原有 Web 前端] --> API[FastAPI HTTP 与 SSE]
    API <-->|状态与事件| RT[(SQLite 会话、任务与事件)]
    API -->|Redis 模式提交任务 ID| Q[(Redis Streams)]
    Q -->|消费组| W[单 Worker]
    W <-->|认领与补发| RT
    W --> T[任务执行器]
    API -->|直连模式| T
    T -->|进度与结果| RT
    T --> G[LangGraph]
    G <--> CP[(SQLite Checkpoint)]
    G --> C[追问补全与意图分类]
    C --> R[ChromaDB 与混合 Schema 检索]
    R --> S[生成 SQL]
    S --> V[确定性校验]
    V -->|复杂关联或业务指标| RV[Review 后复验]
    V -->|通过| EX[执行]
    RV -->|通过| EX
    V -->|可修复| RE[一次受限的 ReAct 修复]
    EX -->|可修复| RE
    RE --> MCP[本地 stdio MCP]
    MCP --> D[统一 SQLite 只读边界]
    EX --> D
    D --> DB[(电商业务数据库)]
    EX --> A[汇总回答]
    RE -->|复用已执行结果| A
```

复杂问题沿用串行编排。拆解后先验证步骤 ID、依赖是否存在以及是否成环。失败依赖会向后传播，每个子查询使用相同的 SQL 校验、Review、只读执行及修复策略。前序查询的结果按预算传递，并保留截断标记。

## 会话和恢复

| 标识 | 生命周期 |
| --- | --- |
| `session_id` | 一次对话，按浏览器凭证和数据源隔离，同一会话只有一个活动任务 |
| `task_id` | 一次查询或追问，作为 LangGraph 的 `thread_id` |
| `trace_id` | 对应一次任务，用于串联模型、工具、节点耗时和错误类型 |

`runtime.db` 持久化 `sessions`、`messages`、`tasks` 和 `task_events`。`checkpoints.db` 由 LangGraph SQLite saver 管理。单个执行进程持有运行目录的排他锁。直连模式由 API 持锁，重启后将遗留的运行任务标为 `INTERRUPTED`，浏览器可请求恢复。Redis 模式由 Worker 持锁，重启后主动恢复未完成任务。

恢复时继续使用原 `task_id`。存在 Checkpoint 时，从已持久化状态续跑。进程在节点内部退出时，该节点可能重新执行。复杂编排作为一个 Graph 节点持久化，因此恢复粒度是整个编排节点。已持久化终态会直接返回。成功回复及终态事件在同一事务内写入，数据库约束保证每个任务只有一条成功回复。

前端以 `POST /api/tasks` 提交任务，通过 `GET /api/tasks/{task_id}/events` 订阅流程，通过 `GET /api/tasks/{task_id}` 获取结果。当前连接恢复时发送最近一个已读事件序号。页面刷新后重新回放，重建可视化进度。服务端支持 `Last-Event-ID` 或 `after`。`POST /api/tasks/{task_id}/resume` 可恢复仍处于 `INTERRUPTED` 的直连任务。各接口使用同一浏览器凭证。旧版文本和流式入口依然可用。

## Redis 投递和恢复

API 先提交 SQLite 中的 `PENDING` 记录，再尝试向 Redis 写入任务 ID。Worker 用消费组读取，条件更新 SQLite 状态完成认领。任务终态和应答先写入 SQLite，再 ACK 对应的队列记录。补发时 Worker 检查 SQLite 记录和 Redis 消息是否仍存在，使用退避重试。若 Worker 被杀死，替代实例获取排他锁后从 SQLite 恢复运行中的任务，并接手消费组的未确认消息。运行中遇到 Redis 短暂故障时，已认领任务仍可写入 SQLite。

Compose 使用 `appendfsync everysec`，意外退出时可能丢失约一秒的尚未刷盘写入。Worker 可从 SQLite 重建投递。若进程退出发生在节点内且该节点的 Checkpoint 尚未提交，该节点及其模型请求可能重跑。Redis 消费按至少一次投递设计，最终应答写入由 SQLite 事务和唯一约束保护。

## SQL 执行和上下文

SQLGlot 限制语句结构与顶层行数。SQLite 连接使用 `mode=ro`、`query_only`、authorizer 和进度超时。固定服务端 Schema 是表和字段权限来源。允许 SELECT、常用 JOIN、聚合、CTE、窗口函数和集合运算；访问未授权表字段会被 SQLite 拒绝。对无显式小 LIMIT 的查询，达到行数硬上限时保守标记截断。模型提示只包含有界结果预览。

历史预算使用 UTF-8 字节作保守估算。模型计费 Token 来自模型响应 Usage，Embedding 与 Rerank 通过独立工具事件记录。Trace 默认持久化节点、候选 Schema 名称、耗时、错误码和计数，任务结果和业务上下文保存在运行目录。

## MCP

```powershell
uv run --no-sync python -m app.mcp.server
uv run --no-sync python scripts/mcp_demo.py
```

第一条用于外部 MCP host 直接启动 stdio 服务。第二条会自己启动子进程，完成初始化、列工具和真实 SQLite 查询。应用中由 `app/mcp/client.py` 在修复时启动该服务，工具连接在当前修复结束后关闭。

| 工具 | 参数 | 用途 |
| --- | --- | --- |
| `get_schema` | `datasource_id`、可选 `table_names` | 拿到授权表的字段、类型、关系和 Schema 版本 |
| `execute_readonly_sql` | `datasource_id`、`sql`、可选 `max_rows` | 返回有界行、截断标记和结构化错误 |
