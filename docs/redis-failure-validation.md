# Redis Streams 故障验证

2026-12-08 在 Windows / WSL2 Ubuntu 上使用 Redis 7.4.2、redis-py 7.4.1 和独立 Python Worker 进程运行。测试使用确定性 LangGraph 与真实 SQLite Checkpoint，不调用外部模型。每个故障用例启动单独的 Redis 实例。

| 故障或边界 | 实测结果 | 耗时 |
|---|---|---:|
| 一个活跃任务收到 3 条重复消息，同时提交另一个会话的任务 | 两个会话同时执行。原消息和重复消息在执行期间都留在 PEL，2/2 任务各执行一次，各持久化一条助手消息和一个成功事件。完成后 Stream 和 PEL 均清空 | 15.12 s |
| Redis ACL 拒绝 API 连接执行 XADD | SQLite 保留 PENDING 及入队失败事件，Worker 通过正常权限补发，1/1 任务首次执行成功 | 12.64 s |
| Worker 已完成第一个节点，执行后一个节点时强制退出 | 确认旧进程退出后重启，接手 PEL 消息并从 Checkpoint 恢复，1/1 成功。已完成节点只运行一次，最终消息只写入一次 | 8.89 s |
| Redis 重启，启用 AOF | 重启后确认 Stream 仍有 1 条原消息，1/1 任务处理成功 | 10.58 s |
| Redis 重启，关闭 AOF 并禁止 RDB 快照 | 重启后确认 Stream 为空，Worker 从 SQLite 发现待处理记录并重建消息，1/1 任务处理成功 | 16.98 s |
| 模型暂时错误及持续错误 | 1 个任务第 2 次执行成功。1 个任务达到 3 次上限后进入 FAILED，保存一次失败事件，两者均无滞留消息 | — |
| 旧运行库迁移和终态保留周期 | 旧会话消息和外键检查通过。验证 PENDING 互斥、请求幂等冲突以及过期任务对应事件、消息和 Checkpoint 的删除 | — |

耗时包含测试进程启动和状态轮询。Worker 退出与 Redis 重启两项从确认进程退出后开始计时。真实模型效果与 HTTP/SSE、Locust 测试见相应的评测和验收记录。

## 复现

在仓库根目录安装项目依赖并准备 Redis 7 或以上的服务端可执行文件。测试会自己分配端口，启动和关闭 Redis 服务。

```bash
PYTHON_DOTENV_DISABLED=1 python -m pytest -s -q tests/test_redis_worker.py
```

可使用 `TEXT2SQL_REDIS_TEST_SERVER` 指定服务端二进制文件。在 Windows 上可以使用下列 PowerShell 命令指向 WSL Ubuntu 内的 Redis 7 服务端。

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
$env:TEXT2SQL_REDIS_TEST_WSL_BINARY = '/path/to/redis-server'
.\.venv\Scripts\python.exe -m pytest -s -q tests/test_redis_worker.py
```

部署配置使用 AOF `appendfsync everysec`。主机故障可能丢失最近约一秒的 Redis 写入，待处理的 SQLite 任务仍会参与对账。Redis 消息按至少一次投递处理，崩溃时正在执行且尚未提交到 Checkpoint 的模型调用可能重做。Worker 在 SQLite 持久化终态或可重新调度的状态之后确认消息。单 Worker 的本地 SQLite 进程锁限制同一持久化目录上的并行启动。替换 Worker 之前应确认旧进程已退出。[Redis 持久化](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) · [XAUTOCLAIM](https://redis.io/docs/latest/commands/xautoclaim/)
