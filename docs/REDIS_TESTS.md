# Redis 任务验证

## HTTP 断线与回放

需要一个可从宿主机连接的 Redis 7 以上版本及专用测试数据库。测试使用独立的 SQLite 临时目录，启动真实 API 和 Worker 子进程。Graph 使用固定响应，耗时和故障实验不消耗模型额度。

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
$env:TEXT2SQL_HTTP_TEST_REDIS_URL = 'redis://127.0.0.1:6379/14'
uv run --no-sync pytest -q tests/test_redis_http.py
```

2026 年 12 月 8 日用 Redis 7.4.2 验证两组场景，均通过。

- 模拟首次入队失败，`POST /api/tasks` 返回 202。状态仍为 `PENDING`，相同会话及幂等键返回同一任务，变更请求内容时返回 409。
- 收到节点开始事件后主动关闭 HTTP 流，确认任务仍在执行。没有 SSE 订阅者时，任务变为 `SUCCEEDED`。两种游标方式取得的事件后缀相同，与断线前事件合并后与全量回放一致。其他浏览器凭证查询返回 404。旧版同步与流式入口在 Redis 模式下均可用。

另用 Edge 打开原 Web 页面，通过 Playwright 将首个 SSE 响应截在第一条事件后。页面以该事件 ID 重新订阅，补齐进度，展示最终回答，并恢复发送按钮。

[Worker 退出、Redis 重启、重复投递和清理实验](redis-failure-validation.md)

## Locust 提交与完成吞吐

2026 年 12 月 8 日在 Windows 上运行 Locust 2.48.0，Redis 7.4.2 运行于本机 WSL，客户端与 API 通过回环 HTTP 连接。使用 4 个 Locust 用户、2 个 Worker 执行槽，单节点固定等待 200 毫秒。配置运行时长为 15 秒，数据以实际采集到的完成量和 Locust 的测量口径为准。

| 测量项 | 观测数 | 失败数 | P50 | P95 | 每秒 |
| --- | ---: | ---: | ---: | ---: | ---: |
| HTTP `POST /api/tasks` | 28 | 0 | 150 毫秒 | 310 毫秒 | 3.15 |
| 提交到客户端看到 `SUCCEEDED` | 28 | 0 | 1200 毫秒 | 2200 毫秒 | 3.15 |

完成延迟包含排队、执行和每 100 毫秒状态轮询的等待。吞吐使用 `TASK` 行计算。

[Locust 观测数据](../output/baseline/redis-locust.json)

复现时，在 API 和模拟 Worker 的终端分别设置相同的测试配置。选用独立 Redis 数据库，运行时目录用于隔离本地会话。

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
$env:TEXT2SQL_TASK_MODE = 'redis'
$env:TEXT2SQL_REDIS_URL = 'redis://127.0.0.1:6379/13'
$env:TEXT2SQL_RUNTIME_DIR = './data/runtime-load'
$env:TEXT2SQL_WORKER_CONCURRENCY = '2'

# 终端一
uv run --no-sync python -m app.main
# 终端二
uv run --no-sync python -m tests.redis_http_worker --delay 0.20
```

在第三个终端运行：

```powershell
uv pip install -r tests/requirements-load.txt
uv run --no-sync locust -f scripts/locust_tasks.py --host http://127.0.0.1:8000 --headless -u 4 -r 4 -t 15s --stop-timeout 15 --csv ./output/redis-load
```
