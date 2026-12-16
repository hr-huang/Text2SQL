# Text2SQL 的 Pi Magpie 评测记录

2026-12-16，使用 Herdr 调度三位 Pi Agent，完成模型接入、工作流改进和独立复核。模型为 `trae/DeepSeek-V4.1-Flash-max`。V1 与 V2 使用同一演示 SQLite、同一 Schema、同一判分器及 68 道原题。评测使用全量 Schema，使用执行结果匹配判分，未启用模型裁判。

## 实测配置

- V1 源码为 `f0f2ee2`。冻结的重构前 V2 为 `b06490e`。`04707d7` 对应增加聚合和多跳提示的实验版，发布代码的实测对应 `1b41b43`。
- V1 与 V2 均发送 `thinking: {type: disabled}`。一个单独的 JSON 探针在同样请求字段下返回 HTTP 200 和 99 个 reasoning tokens。耗时涵盖实际 relay 行为，调用量采用服务返回的计数。
- 68 道原题、留出集和 SQLite 的哈希、逐轮及分难度汇总见 [机器可读汇总](../output/baseline/magpie-model-summary.json)。本地 `output/live/` 保存逐题 JSONL 和完成后的 JSON，含生成 SQL、节点、工具和用量证据。

## 对照与发布决定

| 批次 | 工作线程 | 已记录样本 | 与黄金 SQL 匹配 | 任务出错 |
| --- | ---: | ---: | ---: | ---: |
| 原题 V1，计划三轮 | 8 | 84/204 | 53 | 17 |
| 原题 V2 实验版，计划三轮 | 8 | 73/204 | 55 | 13 |
| 留出业务题 V1 | 3 | 9/15 | 0 | 8 |
| 留出业务题 V2 实验版 | 3 | 11/15 | 2 | 7 |

初始批次部分重叠运行。三轮原题没有跑完。原题有 73 个共同的题号和轮次，其中 51 个在两侧均未报任务错误，两侧各匹配 46 个。该子集受请求失败影响，无法证明整体准确率或耗时变化。初始 V1 工具将异常记为 `LEGACY_GRAPH_ERROR`，当时未保留底层状态。V2 出现 `MODEL_UNAVAILABLE` 后，停止高并发批次，并将并发降到每版 2 个线程复测。该批次的 7 对样本中，V1 有 6 条任务出错，V2 有 4 条模型不可用。

三题启动试跑中，冻结的重构前 V2 匹配 3/3，V1 匹配 1/3。第 30 题的 V1 用评论关联客户全部订单，V2 按商品及订单明细关联后汇总。第 66 题的 V1 使用仓库库存明细，V2 采用商品库存、成本和累计销售额计算。两题体现了同一模型的 SQL 口径波动。第 43 题的实验 V2 单轮用成功支付记录汇总金额并按订单去重，结果匹配参考。

大范围的提示词修改已回退。发布版只在依赖预览截断时优先保留能装入预算的前置 SQL，并保留截断状态和可用行数，供后续查询重建数据范围。完整预览仍可按原有行为直接传递匹配实体。第 30 和 66 题的实验结果与历史官方 DeepSeek 批次分别记录。

## 发布验证

- 发布版单线程真实模型抽测第 1、43、66 题，全部匹配参考结果，分别用时 15.39、17.48、67.00 秒。三题均走单查询路径。依赖预览截断改动由独立回归测试覆盖，多跳路径的真实模型收益仍待完整验证。
- 最终源码 `pytest` 61 项通过，含真实 Redis 7.4.2 的恢复和 SSE 测试。原题离线回放 204/204 通过，留出集离线验证 20/20 通过。MCP 工具实查返回 2,000 笔订单，前端语法和 Compose 配置校验通过。
- Windows x64 的 uv 0.12.18 下载曾中途断开。续传得到的 wheel 与固定 SHA-256 一致，提取后的 `uv.exe` 能解析锁文件。`setup.ps1` 在重试时保留已下载字节，并在安装前核对完整文件哈希。

## 复跑

在 Windows 的 PowerShell 启动已配置的 Magpie。V1 checkout 使用 `f0f2ee2`，并将当前演示 SQLite 复制到 V1 的 `data/ecommerce.db`。评测器会检查 V1/V2 的 SQLite、Schema 目录和原题哈希。把下面的 V1 路径换成实际目录即可运行。

```powershell
.\setup.ps1
.\.venv\Scripts\python.exe scripts\bench_live.py --pi-magpie --variants v1 simple_optimized --v1-checkout ..\Text2SQL-v1 --jobs 1 --rounds 3 --scratch output\live\magpie-cache --output output\live\magpie-original.json
.\.venv\Scripts\python.exe scripts\bench_live.py --pi-magpie --variants simple_optimized --dataset holdout --jobs 1 --scratch output\live\magpie-holdout-cache --output output\live\magpie-holdout.json
```

`--pi-magpie` 使用当前用户 Pi 配置中的环回 OpenAI 兼容接口，默认读取 `%USERPROFILE%\.pi\agent\models.json` 的 `magpie` 项。该评测进程跳过仓库 `.env`，配置的认证值只用于访问此本地接口。Windows 上的 relay 未对 WSL 的网络接口开放。使用相同的配置和代码重复命令时，JSONL 可续跑未完成及暂时不可用的题，已经判分的样本会复用。更换代码版本、数据集、模型或并发设置时使用独立输出路径。
