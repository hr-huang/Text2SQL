"""评测脚本：运行评测集，计算执行准确率

输出结构：output/<model_preset>/
  ├── summary.json              # 汇总指标
  ├── questions/
  │   ├── 001.json              # 每题详情（完整 SQL + 结果对比）
  │   └── ...
  └── sql/
      ├── 001.sql               # 每题生成的 SQL（纯文本）
      └── ...

output/comparison.json           # 多模型对比（跑多个模型时自动生成）
"""
import json
import os
from collections import Counter
from contextlib import nullcontext
from statistics import mean, median, quantiles
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 允许从任意目录直接执行：python scripts/run_evaluation.py
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv()

from app.workflow.state_helpers import create_initial_state
from app.workflow.graph import compile_graph
from app.core.errors import ServiceError
from app.services.datasources import get_datasource
from app.services.db_service import DBService
from app.services.llm_service import LLMService
from app.workflow.query_flow import ROUTE_VARIANTS
from scripts.replay_gold import digest, replay
from scripts.v1_eval_client import V1Graph
EVAL_PATH    = PROJECT_ROOT / "data" / "eval_questions.json"
HOLDOUT_PATH = PROJECT_ROOT / "data" / "eval_holdout.json"
OUTPUT_DIR   = PROJECT_ROOT / "output"

# 所有可评测的模型预设
ALL_PRESETS = [
    "deepseek_v4_flash",
    "deepseek_v4_pro",
    "ali_qwen_plus",
    "gemini_flash",
    "gemini_pro",
    "kimi_8k",
    "kimi_32k",
    "mimo_flash",
    "mimo_pro",
    "mimo_2_5_flash",
    "mimo_2_5_pro",
    "gemini_3_1_flash",
]

# 北京时间时区
CST = timezone(timedelta(hours=8))


def get_current_preset() -> str:
    """读取当前 .env 中激活的模型预设名"""
    return os.getenv("LLM_PRESET", "deepseek_v4_flash").lower()


def run_eval_set(
    questions, graph, force_decompose: bool = False, *, judge_preset: str | None = None,
    include_rows: bool = False, route_variant: str = "optimized", progress: bool = True,
):
    """Exercise one model and configuration, recording task-specific traces."""
    from app.core.run_scope import TaskScope, use_scope
    from app.services.context_service import conversation_facts
    from scripts.eval_schema_labels import coverage

    results = []
    aggregate = Counter()
    for i, q in enumerate(questions):
        if progress:
            print(f"  [{i+1}/{len(questions)}] {q['id']} {q['question'][:40]}...", end=" ", flush=True)
        state = create_initial_state("eval", q["question"], "ecommerce_db", force_decompose=force_decompose)
        state["route_variant"] = route_variant
        events = []
        scope = TaskScope(state["trace_id"], state["trace_id"], lambda name, data: events.append({
            "type": name, **data,
        }))
        gold_rows = execute_gold_sql(q["gold_sql"])
        start = time.perf_counter()
        error = None
        prior_usage = None
        try:
            previous = q.get("previous_question")
            if previous:
                prior = create_initial_state("eval", previous, "ecommerce_db")
                prior["route_variant"] = route_variant
                prior_scope = TaskScope(prior["trace_id"], prior["trace_id"])
                with use_scope(prior_scope):
                    previous_result = graph.invoke(prior)
                prior_usage = previous_result.get("_legacy_usage", prior_scope.stats())
                if previous_result.get("execution_error") or previous_result.get("sql_validation_error"):
                    raise ServiceError("HISTORY_SETUP_FAILED", "留出题前置查询失败。")
                if isinstance(graph, V1Graph):
                    state["conversation_context"] = []
                else:
                    state["conversation_context"] = [conversation_facts(previous_result)]
            start = time.perf_counter()
            with use_scope(scope):
                final = graph.invoke(state)
        except Exception as exc:
            final = {}
            error = getattr(exc, "code", type(exc).__name__)
        elapsed = time.perf_counter() - start
        usage = final.get("_legacy_usage", scope.stats())
        aggregate.update(usage)
        trace = final.get("debug_trace", [])
        rows = final.get("execution_result", [])
        sub_results = final.get("sub_results") or []
        generated_sql = final.get("validated_sql") or final.get("generated_sql") or ""
        error = error or final.get("execution_error_code")
        if not error and final.get("execution_error"):
            error = "EXECUTION_ERROR"
        if not error and final.get("sql_validation_error"):
            error = "INVALID_SQL"
        is_complex = q.get("difficulty") == "complex"
        visited = {event.get("node") for event in trace}
        routing_ok = {"decompose", "orchestrator"} <= visited if is_complex else None
        successful_subqueries = sum(not row.get("error") for row in sub_results)
        sub_ok = f"{successful_subqueries}/{len(sub_results)}" if sub_results else None
        evidence_rows = sub_results[-1].get("rows", []) if sub_results else rows
        truncated = final.get("execution_truncated") or any(step.get("truncated") for step in sub_results)
        answer_match = bool(
            final and not error and not truncated
            and compare_results(evidence_rows, gold_rows, q.get("order_sensitive", False))
        )
        judge_equiv = None
        if is_complex and not answer_match and not error and not truncated and judge_preset:
            judge_equiv, _ = llm_judge(q["question"], evidence_rows, gold_rows, judge_preset)
        match = answer_match or judge_equiv is True
        status = (
            "exec_error" if error else "truncated" if truncated else
            "pass" if answer_match else "pass|judge" if judge_equiv else
            "answer_mismatch" if is_complex else "mismatch"
        )
        results.append({
            "id": q["id"], "question": q["question"], "difficulty": q["difficulty"],
            "expected_complexity": q.get("expected_complexity", ""),
            "status": status, "generated_sql": generated_sql, "gold_sql": q["gold_sql"],
            "match": match, "error": error, "complexity": final.get("complexity", "?"),
            "routing_ok": routing_ok, "sub_ok": sub_ok, "answer_match": answer_match,
            "judge_equiv": judge_equiv, "judge_review_required": judge_equiv is not None,
            "sub_results": sub_results if include_rows else [
                {key: value for key, value in result.items() if key != "rows"} for result in sub_results
            ],
            "generated_rows": evidence_rows if include_rows else [],
            "gold_rows": gold_rows if include_rows else [],
            "rows_count": len(evidence_rows), "gold_rows_count": len(gold_rows),
            "elapsed": round(elapsed, 4), "debug_trace": trace,
            "task_usage": usage, "events": events, "schema_coverage": coverage(q, trace),
            "prior_turn_usage": prior_usage,
        })
        if progress:
            print("PASS" if match else "FAIL", flush=True)
    passed = sum(result["match"] for result in results)
    durations = [result["elapsed"] for result in results]
    p95 = quantiles(durations, n=100, method="inclusive")[94] if len(durations) > 1 else durations[0]
    return {
        "total": len(results), "passed": passed, "failed": len(results) - passed,
        "accuracy": round(100 * passed / len(results), 1),
        "avg_time_sec": round(mean(durations), 4),
        "p50_sec": round(median(durations), 4), "p95_sec": round(p95, 4),
        "tokens": dict(aggregate), "results": results,
    }


def execute_gold_sql(sql: str) -> list[dict]:
    reply = DBService().execute_readonly_sql("ecommerce_db", sql)
    if not reply["success"] or reply["truncated"]:
        raise RuntimeError(f"Reference SQL failed or was truncated: {reply['error_code']}")
    return reply["rows"]


def _normalize_value(v) -> str:
    """归一化单元格值用于比较。

    浮点数必须做容差：LLM 返回 14.125 而 gold 写 ROUND(...,2) 得 14.13，
    语义相同但字符串不等。统一按 2 位小数比较，避免精度差异造成误判。
    """
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return f"{round(float(v), 2):.2f}"
    return str(v)


def compare_results(generated_rows: list[dict], gold_rows: list[dict], order_sensitive: bool = False) -> bool:
    """比较两个结果集是否等价。"""
    if len(generated_rows) != len(gold_rows):
        return False
    if not generated_rows and not gold_rows:
        return True

    def row_to_values(row: dict, keys: list[str] | None = None) -> tuple:
        if keys is None:
            keys = sorted(row.keys())
        return tuple(_normalize_value(row[k]) for k in keys if k in row)

    gen_keys = list(generated_rows[0].keys())
    gold_keys = list(gold_rows[0].keys())
    common = [k for k in gen_keys if k in gold_keys]

    def row_to_values_by_position(row: dict) -> tuple:
        return tuple(_normalize_value(v) for v in row.values())

    if len(gen_keys) != len(gold_keys):
        return False
    if len(common) == len(gen_keys):
        key_fn = lambda r: row_to_values(r, common)
    else:
        key_fn = row_to_values_by_position

    if order_sensitive:
        return all(
            key_fn(gen) == key_fn(gold)
            for gen, gold in zip(generated_rows, gold_rows)
        )
    else:
        gen_sorted = sorted(key_fn(r) for r in generated_rows)
        gold_sorted = sorted(key_fn(r) for r in gold_rows)
        return gen_sorted == gold_sorted


JUDGE_SYSTEM_PROMPT = """你是严谨的 SQL 查询判分员。你只判断两个结果集是否「语义等价」，不做其他分析。

判断标准：
- 两个结果集必须是在回答同一个问题
- 「语义等价」指包含相同的信息：同一批实体 + 同一批数值/结论

以下差异一律【不算】错误，不要因为它们判 false：
1. 列名不同（如 customer_id vs customer）
2. 行/列顺序不同
3. 标识符表示不同（用 ID 还是用名称，只要指向同一实体）
4. 数值精度不同（14.125 vs 14.13）
5. 聚合粒度不同（每个实体的明细行，vs 每实体一行、其他信息用逗号拼接——只要实体集合和值相同）
6. 多返回或漏返回了非核心列（如多返回了筛选条件用的数值）

只有在【实体集合不同】或【核心数值不同】时才判 false。

输出 JSON：{"equivalent": true/false, "reason": "一句话说明"}"""


def _trim_rows(rows: list[dict], limit: int = 60) -> str:
    """结果集转文本，超长截断并注明总数，避免 LLM judge 输入过长。"""
    if not rows:
        return "（空）"
    text = json.dumps(rows[:limit], ensure_ascii=False)
    if len(rows) > limit:
        text += f"\n…（共 {len(rows)} 行，仅显示前 {limit} 行）"
    return text


def llm_judge(question: str, gen_rows: list[dict], gold_rows: list[dict], preset: str) -> tuple[bool, str]:
    """第 2 层判分：规则匹配不过时，让 LLM 判断语义等价。

    Returns (equivalent, reason)。judge 本身异常时保守返回 (False, 异常信息)。
    """
    from app.services.llm_service import LLMService

    user_prompt = (
        f"问题：{question}\n\n"
        f"系统生成的答案（{len(gen_rows)} 行）：\n{_trim_rows(gen_rows)}\n\n"
        f"标准答案（{len(gold_rows)} 行）：\n{_trim_rows(gold_rows)}\n\n"
        "这两个答案语义等价吗？"
    )
    try:
        result = LLMService(preset).generate_json(
            system_prompt=JUDGE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        return bool(result.get("equivalent")), str(result.get("reason", ""))
    except Exception as exc:
        return False, type(exc).__name__


def save_model_output(preset: str, summary: dict, tag: str = ""):
    """保存评测到 output/<preset>.json，tag 用于区分版本（如 v1/v2）"""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # 精简 results
    compact_results = []
    for r in summary["results"]:
        compact_results.append({
            "id": r["id"],
            "question": r["question"],
            "difficulty": r.get("difficulty", "?"),
            "status": r.get("status", "?"),
            "match": r.get("match", False),
            "generated_sql": r.get("generated_sql", ""),
            "gold_sql": r.get("gold_sql", ""),
            "generated_rows": r.get("generated_rows", []),
            "gold_rows": r.get("gold_rows", []),
            "rows_count": r.get("rows_count", 0),
            "gold_rows_count": r.get("gold_rows_count", 0),
            "elapsed": r.get("elapsed", 0),
            "complexity": r.get("complexity", "?"),
            "error": r.get("error", ""),
            # complex 专用：路由是否走到 orchestrator / 子任务成功率 / 答案是否比对通过
            "routing_ok": r.get("routing_ok"),
            "sub_ok": r.get("sub_ok"),
            "answer_match": r.get("answer_match"),
            "judge_equiv": r.get("judge_equiv"),
            "judge_reason": r.get("judge_reason"),
            "sub_results": r.get("sub_results"),
            # 保留 trace（含每节点耗时/token + schema 节点返回的候选表），
            # analyze_bad_cases.py 依赖它做 table_out_of_scope / missing_join 判定。
            "debug_trace": r.get("debug_trace", []),
            "task_usage": r.get("task_usage", {}),
            "prior_turn_usage": r.get("prior_turn_usage"),
            "events": r.get("events", []),
            "schema_coverage": r.get("schema_coverage", {}),
            "judge_review_required": r.get("judge_review_required", False),
        })

    output = {
        "model": preset,
        "tag": tag,
        "evaluated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
        "configuration": summary.get("configuration", {}),
        "summary": {
            "total": summary["total"],
            "passed": summary["passed"],
            "failed": summary["failed"],
            "accuracy": summary["accuracy"],
            "avg_time_sec": summary["avg_time_sec"],
            "p50_sec": summary["p50_sec"],
            "p95_sec": summary["p95_sec"],
            "tokens": summary["tokens"],
        },
        "results": compact_results,
    }

    # tag 进文件名：同一 preset 多次跑不再互相覆盖（否则 A/B 对比数据会自毁）
    suffix = f"_{tag}" if tag else ""
    out_path = OUTPUT_DIR / f"{preset}{suffix}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    # 同时写一份固定名 latest，保证 analyze_bad_cases.py 等依赖它的脚本仍可用
    latest_path = OUTPUT_DIR / f"{preset}.json"
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"  输出已保存: {out_path}")
    print(f"  latest 副本: {latest_path}")


def refresh_comparison():
    """扫描 output/*.json，生成 output/comparison.json（二维对比：模型间 + 版本间）"""
    models = []
    seen: set[tuple] = set()
    for f in sorted(OUTPUT_DIR.glob("*.json")):
        if f.name == "comparison.json":
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            sm = data.get("summary", {})
            if not sm:
                continue
            # 去重：latest 副本（{preset}.json）与 {preset}_{tag}.json 内容相同，
            # 按 (model, tag, evaluated_at) 去重，避免 comparison 里出现重复行
            dedup_key = (data["model"], data.get("tag", ""), data.get("evaluated_at", ""))
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            by_diff = {}
            for r in data.get("results", []):
                diff = r.get("difficulty", "?")
                if diff not in by_diff:
                    by_diff[diff] = {"total": 0, "passed": 0}
                by_diff[diff]["total"] += 1
                if r.get("match"):
                    by_diff[diff]["passed"] += 1

            models.append({
                "model": data["model"],
                "tag": data.get("tag", ""),
                "evaluated_at": data.get("evaluated_at", ""),
                "accuracy": sm.get("accuracy", 0),
                "passed": sm.get("passed", 0),
                "total": sm.get("total", 0),
                "avg_time_sec": sm.get("avg_time_sec", 0),
                "tokens": sm.get("tokens", {}),
                "by_difficulty": {
                    diff: {
                        "accuracy": round(v["passed"] / v["total"] * 100, 1) if v["total"] else 0,
                        "passed": v["passed"],
                        "total": v["total"],
                    }
                    for diff, v in by_diff.items()
                },
            })
        except Exception:
            continue

    if not models:
        return []

    # 按 model 分组，每个 model 内按 accuracy 排序
    by_model: dict[str, list] = {}
    for m in models:
        by_model.setdefault(m["model"], []).append(m)
    for v in by_model.values():
        v.sort(key=lambda x: x["accuracy"], reverse=True)

    output = {
        "generated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
        "cross_model": sorted(models, key=lambda m: m["accuracy"], reverse=True),
        "by_model_versions": {k: [
            {"tag": m["tag"], "accuracy": m["accuracy"],
             "simple_pct": m["by_difficulty"].get("simple",{}).get("accuracy",0),
             "medium_pct": m["by_difficulty"].get("medium",{}).get("accuracy",0),
             "tokens": m["tokens"].get("total_tokens",0),
             "avg_time": m["avg_time_sec"]}
            for m in v
        ] for k, v in by_model.items()},
    }

    comp_path = OUTPUT_DIR / "comparison.json"
    with open(comp_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    return models


def print_report(summary, label=""):
    """打印评测报告（复杂题用子问题成功率）"""
    total = summary["total"]
    results = summary["results"]

    simple = [r for r in results if r.get("difficulty") == "simple"]
    medium = [r for r in results if r.get("difficulty") == "medium"]
    complex_qs = [r for r in results if r.get("difficulty") == "complex"]
    non_complex = simple + medium

    all_ok = sum(1 for r in results if r.get("match"))
    simple_ok = sum(1 for r in simple if r.get("match"))
    medium_ok = sum(1 for r in medium if r.get("match"))
    complex_ok = sum(1 for r in complex_qs if r.get("match"))

    print(f"\n{'='*60}")
    print(f"  正确率 — {label}")
    print(f"{'='*60}")
    print(f"  总: {all_ok}/{total} = {all_ok/total*100:.1f}%")
    print(f"  (简单/中等: SQL执行结果对比 | 复杂: 路由 + 子任务 + 答案三重校验)")
    print(f"  {'─'*50}")
    tokens = summary.get("tokens", {})
    if tokens:
        avg_tok = tokens.get("total_tokens", 0) // total if total else 0
        print(f"  Token: {tokens.get('total_tokens',0):,}  |  {avg_tok:,}/题  |  {summary['avg_time_sec']:.1f}s/题")
    print(f"  {'─'*50}")
    print(f"  {'simple':6s}: {simple_ok}/{len(simple)} ({simple_ok/len(simple)*100:.0f}%)" if simple else "")
    print(f"  {'medium':6s}: {medium_ok}/{len(medium)} ({medium_ok/len(medium)*100:.0f}%)" if medium else "")
    if complex_qs:
        print(f"  {'complex':6s}: {complex_ok}/{len(complex_qs)} ({complex_ok/len(complex_qs)*100:.0f}%)")
        routed = sum(1 for r in complex_qs if r.get("routing_ok"))
        subok = sum(1 for r in complex_qs
                    if r.get("sub_ok") and r["sub_ok"].split("/")[0] == r["sub_ok"].split("/")[1])
        ansm = sum(1 for r in complex_qs if r.get("answer_match"))
        judged = sum(1 for r in complex_qs if r.get("judge_equiv"))
        n = len(complex_qs)
        print(f"            ├ 走 decompose→orchestrator : {routed}/{n} ({routed/n*100:.0f}%)")
        print(f"            ├ 子任务全部执行成功       : {subok}/{n} ({subok/n*100:.0f}%)")
        print(f"            ├ 规则层匹配 gold_sql       : {ansm}/{n} ({ansm/n*100:.0f}%)")
        print(f"            └ LLM judge 补判通过        : {judged}/{n}")
    print(f"  {'─'*50}")

    failures = [r for r in results if not r.get("match")]
    if failures:
        print(f"  失败 {len(failures)} 题:")
        for f in failures:
            detail = f.get('status','?')
            if f['difficulty'] == 'complex':
                detail = f"子问题: {detail}"
            sql_snippet = (f.get('generated_sql') or 'NONE')[:70]
            print(f"    [{f['id']}] {f['question'][:45]} | {detail} | {sql_snippet}")
            print(f"    [{f['id']}] {f['question'][:50]}")
            print(f"      {f['status']:12s} | rows={f.get('rows_count','?')}/{f.get('gold_rows_count','?')} | {sql_snippet}")
    print(f"{'='*60}")


def print_comparison(models):
    """打印多模型对比 + 版本内对比"""
    if not models:
        return
    print(f"\n{'='*80}")
    print(f"  评测对比 (output/comparison.json)")
    print(f"{'='*80}")
    print(f"  {'Model':<24s} {'Tag':<6s} {'Acc':>6s} {'Simple':>8s} {'Medium':>8s} {'Tokens':>10s} {'Time/q':>7s}")
    print(f"  {'─'*72}")
    for m in sorted(models, key=lambda x: x["accuracy"], reverse=True):
        bd = m.get("by_difficulty", {})
        s_acc = f"{bd.get('simple',{}).get('accuracy',0):.0f}%" if 'simple' in bd else '-'
        m_acc = f"{bd.get('medium',{}).get('accuracy',0):.0f}%" if 'medium' in bd else '-'
        tok = m.get("tokens", {}).get("total_tokens", 0)
        print(f"  {m['model']:<24s} {m.get('tag',''):<6s} {m['accuracy']:>5.1f}%  {s_acc:>8s} {m_acc:>8s} {tok:>10,} {m['avg_time_sec']:>6.1f}s")
    print(f"{'='*80}")


def main():
    import argparse
    import subprocess
    from tempfile import mkdtemp

    from app.services.schema_service import SchemaService
    from scripts.v1_eval_client import open_v1

    parser = argparse.ArgumentParser(description="Enterprise Text2SQL 离线回放和模型评测")
    parser.add_argument("--preset", choices=ALL_PRESETS)
    parser.add_argument("--all", action="store_true", help="运行所有已列出的模型预设")
    parser.add_argument("--compare", action="store_true", help="汇总本地已有报告")
    parser.add_argument("--tag", default="")
    parser.add_argument("--difficulty", choices=("simple", "medium", "complex"))
    parser.add_argument("--dataset", choices=("original", "holdout"), default="original")
    parser.add_argument("--force-decompose", action="store_true")
    parser.add_argument("--offline", action="store_true", help="直接回放 68 道黄金 SQL，不启动模型")
    parser.add_argument("--output", type=Path, help="离线回放 JSON 路径")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--route-variant", choices=ROUTE_VARIANTS, default="simple_optimized")
    parser.add_argument("--schema-mode", choices=("full", "configured"), default="configured")
    parser.add_argument("--cache", choices=("cold", "warm"), default="warm")
    parser.add_argument("--judge-preset", choices=ALL_PRESETS, help="仅用于规则判分失败的复杂题")
    parser.add_argument("--include-rows", action="store_true", help="显式在本地报告中保存完整结果行")
    parser.add_argument("--v1-checkout", type=Path, help="原版 main 的独立检出目录")
    parser.add_argument("--v1-python", type=Path, help="安装了 V1 依赖的 Python")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds 必须大于 0")

    if args.offline:
        if args.dataset == "holdout":
            from scripts.check_holdout import check_holdout
            report = check_holdout()
        else:
            report = replay(args.rounds, PROJECT_ROOT / "uv.lock")
        target = args.output or OUTPUT_DIR / ("v2-offline-holdout.json" if args.dataset == "holdout"
                                              else "v2-sql-replay.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"离线 SQL 回放结果已保存 {target}")
        if args.dataset == "holdout":
            if report["passed"] != report["total"]:
                raise SystemExit(1)
        elif report["statuses"] != {"pass": report["questions"] * report["rounds"]}:
            raise SystemExit(1)
        return

    if args.compare:
        print_comparison(refresh_comparison())
        return

    question_path = EVAL_PATH if args.dataset == "original" else HOLDOUT_PATH
    payload = json.loads(question_path.read_text(encoding="utf-8"))
    if args.dataset == "original":
        questions = payload["questions"]
    else:
        questions = [
            {**item, "difficulty": "complex" if item["category"] == "multi_hop" else "medium"}
            for item in payload["cases"] if "gold_sql" in item
        ]
    if args.difficulty:
        questions = [q for q in questions if q["difficulty"] == args.difficulty]
    if not questions:
        parser.error("当前数据集没有匹配难度的问题。")
    source = get_datasource("ecommerce_db")
    db_hash = digest(source.database)
    source_head = None
    if args.v1_checkout:
        source_head = subprocess.check_output(
            ["git", "-C", str(args.v1_checkout), "rev-parse", "HEAD"], text=True,
        ).strip()
        for filename, expected in (
            ("ecommerce.db", db_hash), ("eval_questions.json", digest(EVAL_PATH)),
            ("schema_catalog.json", digest(source.catalog)),
        ):
            if digest(args.v1_checkout / "data" / filename) != expected:
                parser.error(f"V1 和 V2 的 {filename} 必须与基线一致。")
        if args.schema_mode == "full":
            os.environ["SILICONFLOW_API_KEY"] = ""

    model_presets = ALL_PRESETS if args.all else [args.preset or get_current_preset()]
    tag = args.tag or datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    original_preset = os.getenv("LLM_PRESET")
    original_chroma = os.getenv("TEXT2SQL_CHROMA_DIR")
    try:
        if args.judge_preset:
            LLMService(args.judge_preset)
        for preset in model_presets:
            os.environ["LLM_PRESET"] = preset
            model = LLMService().model
            for round_number in range(1, args.rounds + 1):
                round_tag = f"{tag}-{args.cache}-r{round_number}"
                cache_root = OUTPUT_DIR / "schema-bench" / ("v1" if args.v1_checkout else "v2")
                cache_root.mkdir(parents=True, exist_ok=True)
                cache_dir = (Path(mkdtemp(prefix=f"{round_tag}-", dir=cache_root))
                             if args.cache == "cold" else cache_root / "warm")
                os.environ["TEXT2SQL_CHROMA_DIR"] = str(cache_dir)
                os.environ["RAG_MODE"] = args.schema_mode
                if args.cache == "warm" and not args.v1_checkout:
                    SchemaService()
                graph_context = (
                    open_v1(args.v1_checkout.resolve(), args.v1_python.resolve() if args.v1_python else None,
                            cache_dir, warm=args.cache == "warm")
                    if args.v1_checkout else nullcontext(compile_graph())
                )
                with graph_context as graph:
                    summary = run_eval_set(
                        questions, graph, args.force_decompose, judge_preset=args.judge_preset,
                        include_rows=args.include_rows, route_variant=args.route_variant,
                    )
                summary["configuration"] = {
                    "mode": "live_model", "actual_model": model, "v1_commit": source_head,
                    "route_variant": "v1" if source_head else args.route_variant,
                    "schema_mode": args.schema_mode, "cache": args.cache,
                    "round": round_number, "rounds": args.rounds, "judge_preset": args.judge_preset,
                    "database_sha256": db_hash, "questions_sha256": digest(question_path),
                    "dataset": args.dataset,
                    "catalog_sha256": digest(source.catalog), "lock_sha256": digest(PROJECT_ROOT / "uv.lock"),
                    "rag_hybrid_enabled": os.getenv("RAG_HYBRID_ENABLED", "1"),
                    "rag_rerank_enabled": os.getenv("RAG_RERANK_ENABLED", "1"),
                    "rag_threshold": os.getenv("RAG_THRESHOLD", "15"),
                    "embedding_model": os.getenv("SILICONFLOW_EMBEDDING_MODEL", "BAAI/bge-m3"),
                    "rerank_model": os.getenv("SILICONFLOW_RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
                }
                print_report(summary, preset)
                save_model_output(preset, summary, tag=round_tag)
    except ServiceError as exc:
        parser.exit(2, f"{exc.code} {exc}\n")
    finally:
        for key, value in (("LLM_PRESET", original_preset), ("TEXT2SQL_CHROMA_DIR", original_chroma)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    main()
