# Schema 检索复测

本地 CPU 实验对比全量 Schema、原混合检索、补充中文表描述的混合检索。两组混合检索使用同一份 SQLite 电商 Schema、同一组原题、同一套 Chroma 向量召回、jieba BM25、RRF 和 Top-12 重排流程。向量和重排分别使用 BGE-M3 与 BGE Reranker V2 M3 的 INT8 ONNX 权重。索引和推理均在本机执行。量化和服务端部署可能改变排序，这组结果的适用范围是本地 ONNX 实验。

必要表、关联键和必要字段从 68 题的参考 SQL 按作用域提取并逐题核对。8 道只做 `COUNT(*)` 的题不依赖列，字段召回以另外 60 道题计算。每题业务指标单独记录，覆盖支付记录数与支付订单数、折前与折后销售额、两种退货率粒度等差异。[业务指标标签](../data/schema_eval_metric_labels.json)

表和字段召回按题目等权计算。全量组返回 27 张表，使用候选表覆盖率。混合组返回按重排分数选出的 12 张表，使用 Recall@12。提示词 Token 由本地 DeepSeek-V3 tokenizer 对同一 SQL 生成用户提示词模板计数，语义解析参数保持为空。检索复测未调用生成模型，最终答案准确率和真实 API Token 未测。计时覆盖 Schema 查询，不含索引构建、应用启动或模型生成。

中文描述只影响实验中的表级向量、BM25 和重排文本。补充项根据开发对照的真实漏召回选择，内容应能从 Schema 字段和关联中核验。实验描述通过独立参数读取。业务指标提示沿用 `RAG_BUSINESS_METRICS` 开关。冷建和热加载使用同一份 BM25 持久化文档做重排，回归测试覆盖了这一点。[表描述](../data/schema_retrieval_descriptions.json)

只读 SQLite 核验发现，`payments` 有 2,000 笔成功支付记录，对应 1,551 笔去重订单，另有失败与退款记录。`returns` 有 200 条退货记录，对应 194 笔去重订单。词典用这两组差异区分记录数和订单数，区分每单退货记录数与订单退货率。[业务指标词典](../app/services/business_metrics.py)

## 68 题实测结果

| 策略 | 表召回 | 必要表全覆盖 | 字段召回 | 每题候选表 | 本地提示词 Token | 查询 P50 / P95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 全量 Schema | 100% | 68/68 | 100% | 27 | 4,853 | 0.10 / 0.20 ms |
| 原混合检索 | 96.91% | 61/68 | 96.74% | 12 | 2,328 | 3,878 / 6,152 ms |
| 混合检索加中文表描述 | 97.57% | 61/68 | 97.59% | 12 | 2,374 | 5,215 / 7,652 ms |

全量组的召回是 27 张候选表的覆盖率。两组混合检索的召回是 Recall@12。原混合检索比全量少使用约 52% 的 SQL 用户提示词 Token。两组混合检索的冷建索引耗时分别约 17.8 秒和 22.4 秒。运行中存在本机计算并发，查询耗时仅记录这次运行的观测值。[原始实验数据](../output/baseline/v2-local-schema-retrieval.json)

中文描述让平均表召回提升 0.66 个百分点，平均字段召回提升 0.85 个百分点，必要表全覆盖仍为 61/68。68 题共找回 6 次漏召回，同时新增 4 次漏召回。第 64 题从缺表变为完整覆盖，第 30 题从完整覆盖变为缺表。使用未变更的全量或原混合策略作为默认，补充中文描述仍是显式选择的实验项。

## 漏召回 Trace

下表显示同一题、同一表的 RRF 入围排名和重排入选排名。RRF 保留前 20，重排后保留前 12，`—` 代表该阶段未入选。

| 题号与任务 | 需要的表 | RRF 原 → 实验 | 重排原 → 实验 | 归因与结果 |
| --- | --- | ---: | ---: | --- |
| 17 各地区的订单总金额 | `customers` | 17 → 3 | — → 9 | 补齐客户表才能把订单关联到地区，实验中 `regions` 又在重排时被排除。 |
| 28 高消费客户买过的品类 | `order_details` | 9 → 4 | — → 4 | 原本已经通过 RRF，重排漏掉了连接订单与商品的明细表。补描述后找回明细，`categories` 仍缺。 |
| 63 高复购大区的平均客单价 | `regions` | — → 6 | — → 1 | 补描述后大区维表通过融合和重排入选，`customers` 又在重排时被排除。 |
| 64 品类内销售额 Top 3 商品的月均销量 | `orders` | — → 3 | — → 5 | 订单日期在主表，补描述后订单主表入选，所需三张表全覆盖。 |
| 65 高消费且从未退货的客户买过的品类 | `orders` / `order_details` | — / 2 → 2 / 5 | — / — → 2 / 6 | 找回消费排行所需的订单主表和连接商品的订单明细，`categories` 失去 RRF 入围。 |
| 30 各评级的平均订单金额 | `products` | 12 → — | 7 → — | 实验新增的漏召回。参考 SQL 通过商品关联评价和订单明细，原有四表全覆盖。 |

第 61 题的 `order_details` 在两组都进入 RRF、两组都被重排丢弃。第 68 题的 `categories` 在两组均未进入 RRF 前 20。复用持久化索引后重跑第 17、63、64 题，两组混合检索的候选表和各阶段排序均复现。完整 Trace 包含向量与 BM25 排名、所有必需列与缺失列。这里的失误发生于候选 Schema 阶段，SQL 语法、时间过滤、执行结果和回答口径未参与这次归因。[逐题 Trace](../output/baseline/v2-local-schema-retrieval.json)

## 独立留出题

复用上面两组混合检索的索引，对有参考 SQL 的 15 道留出题单独计分，包含 6 道追问、5 道业务指标和 4 道多跳题。留出集其余 5 道没有参考 SQL。检索直接接收题目原文，追问补全、上下文处理和子问题拆解属于完整工作流评测。实验使用原题阶段冻结的表描述。

| 策略 | 表召回 | 必要表全覆盖 | 字段召回 | 本地提示词 Token | 查询 P50 / P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 全量 Schema | 100% | 15/15 | 100% | 4,862 | 0.12 / 0.20 ms |
| 原混合检索 | 88.89% | 12/15 | 90.00% | 2,356 | 3,488 / 3,810 ms |
| 混合检索加中文表描述 | 91.11% | 13/15 | 91.43% | 2,385 | 4,923 / 5,608 ms |

实验组找回 H08 的 `orders`，使该题必要表全覆盖。H06 找回 `customers`，但 `regions` 仍缺。H05 持续漏掉 `categories`，实验组还漏掉 `products`。留出题也呈现一部分题改善、个别表退化的结果。[留出题逐题 Trace](../output/baseline/v2-local-schema-retrieval-holdout.json)

## 复现

从仓库根目录运行。按仓库首页安装已锁定依赖。实验使用锁文件已有的 Python 依赖 `onnxruntime`、`tokenizers` 和 `numpy`。以下命令将模型和索引放到临时目录，下载量约 1.2 GB，使用本地模型文件运行时无需配置 API 密钥。

```powershell
$schemaLab = Join-Path ([System.IO.Path]::GetTempPath()) 'text2sql-schema-rag'
foreach ($part in @('embedding', 'reranker', 'prompt')) {
    New-Item -ItemType Directory -Force -Path (Join-Path $schemaLab $part) | Out-Null
}
$schemaMirror = 'https://www.modelscope.cn/models'
$downloads = @(
    @('onnx-community/bge-m3-ONNX/resolve/master/onnx/model_quantized.onnx', 'embedding/model_quantized.onnx'),
    @('onnx-community/bge-m3-ONNX/resolve/master/tokenizer.json', 'embedding/tokenizer.json'),
    @('onnx-community/bge-reranker-v2-m3-ONNX/resolve/master/onnx/model_int8.onnx', 'reranker/model_int8.onnx'),
    @('onnx-community/bge-reranker-v2-m3-ONNX/resolve/master/tokenizer.json', 'reranker/tokenizer.json'),
    @('deepseek-ai/DeepSeek-V3/resolve/master/tokenizer.json', 'prompt/tokenizer.json')
)
foreach ($file in $downloads) {
    curl.exe -fSL --retry 1 --output (Join-Path $schemaLab $file[1]) "$schemaMirror/$($file[0])"
    if ($LASTEXITCODE -ne 0) { throw "下载失败 $($file[0])" }
}
& .\.venv\Scripts\python.exe -m scripts.eval_schema_retrieval `
  --embedding-onnx (Join-Path $schemaLab 'embedding/model_quantized.onnx') `
  --reranker-onnx (Join-Path $schemaLab 'reranker/model_int8.onnx') `
  --prompt-tokenizer (Join-Path $schemaLab 'prompt/tokenizer.json') `
  --index-dir (Join-Path $schemaLab 'index') `
  --descriptions data/schema_retrieval_descriptions.json `
  --output (Join-Path $schemaLab 'schema-retrieval.json')
```

输出记录模型、数据、Schema 和描述的摘要，以及每道题的向量、BM25、RRF 与重排名次。添加 `--dataset holdout` 可运行留出题，并将 `--output` 指向另一文件。添加 `--question-id 17 --question-id 63` 可指定要查看的原题。冷建索引可指定尚未使用的目录。已有匹配索引时复用其持久化文档。实验运行环境为 Windows、Python 3.11、Core i7-13650HX、ChromaDB 1.5.9 和 ONNX Runtime 1.32.0。两个模型分别使用 4 个计算线程，检索输入的截断长度为 256 tokens。[BGE-M3 ONNX](https://www.modelscope.cn/models/onnx-community/bge-m3-ONNX), [BGE Reranker ONNX](https://www.modelscope.cn/models/onnx-community/bge-reranker-v2-m3-ONNX), [DeepSeek-V3](https://www.modelscope.cn/models/deepseek-ai/DeepSeek-V3)
