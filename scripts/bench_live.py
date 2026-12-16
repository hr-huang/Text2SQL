"""Parallel, resumable real-model evaluation. A completed row is persisted immediately."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import json
import os
from pathlib import Path
from statistics import mean, median, quantiles
import subprocess
import sys
from threading import Event, Lock, local

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.pi_magpie import configure as configure_pi_provider, disable_repo_dotenv

# Keep the historical repo .env (old provider, proxy and credential) out of the
# process before app.services.llm_service calls load_dotenv at import below.
if "--pi-magpie" in sys.argv:
    disable_repo_dotenv()

from app.services.datasources import get_datasource
from app.services.llm_service import LLMService, PROVIDER_BLOCKS
from app.workflow.graph import compile_graph
from app.workflow.query_flow import ROUTE_VARIANTS
from scripts.run_evaluation import EVAL_PATH, HOLDOUT_PATH, run_eval_set
from scripts.replay_gold import digest
from scripts.v1_eval_client import open_v1


def group_summary(rows):
    timings = [row["elapsed"] for row in rows]
    costs = [row["task_usage"] for row in rows]
    judged = [row for row in rows if row.get("judge_review_required")]
    retrieval = [row["schema_coverage"] for row in rows]
    return dict(
        cases=len(rows), passed=sum(row["match"] for row in rows),
        reference_matches=sum(row["answer_match"] for row in rows),
        judge_review_required=len(judged),
        latency_seconds=dict(mean=round(mean(timings), 3), p50=round(median(timings), 3),
                             p95=round(quantiles(timings, method="inclusive", n=100)[94], 3)
                             if len(timings) > 1 else timings[0]),
        average_model_calls=round(mean(cost.get("calls", 0) for cost in costs), 3),
        average_tokens=round(mean(cost.get("total_tokens", 0) for cost in costs), 1),
        error_codes=dict(Counter(row["error"] for row in rows if row["error"])),
        mean_table_recall=round(mean(s["table_recall"] for s in retrieval
                                      if s.get("table_recall") is not None), 4)
                            if any(s.get("table_recall") is not None for s in retrieval) else None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variants", nargs="+", choices=("v1", *ROUTE_VARIANTS), default=["v1", "optimized"])
    parser.add_argument("--v1-checkout", type=Path)
    parser.add_argument("--v1-python", type=Path)
    parser.add_argument("--pi-magpie", action="store_true",
                        help="Resolve the model endpoint from Pi's local agent config instead of the repo .env.")
    parser.add_argument("--model", help="Override the model id resolved from Pi's config; requires --pi-magpie.")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--start-round", type=int, default=1)
    parser.add_argument("--dataset", choices=("original", "holdout"), default="original")
    parser.add_argument("--difficulty", choices=("simple", "medium", "complex"))
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--judge-preset")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    if min(args.jobs, args.rounds, args.start_round) < 1 or args.jobs > 32:
        parser.error("Use between 1 and 32 workers per version, with positive round counts.")
    if "v1" in args.variants and args.v1_checkout is None:
        parser.error("--v1-checkout is required for V1")
    os.environ["RAG_MODE"] = "full"
    os.environ["SILICONFLOW_API_KEY"] = ""
    os.environ["LLM_THINKING"] = "disabled"
    provider = None
    if args.pi_magpie:
        resolved = configure_pi_provider(model=args.model)
        provider = resolved["provider"]
        print(f"live model {resolved['model']} via {resolved['base_url']} ({provider})", flush=True)
    elif args.model:
        parser.error("--model requires --pi-magpie")
    dataset_path = EVAL_PATH if args.dataset == "original" else HOLDOUT_PATH
    content = json.loads(dataset_path.read_text(encoding="utf-8"))
    questions = content["questions"] if args.dataset == "original" else [
        {**case, "difficulty": "complex" if case["category"] == "multi_hop" else "medium"}
        for case in content["cases"] if "gold_sql" in case
    ]
    questions = [q for q in questions if (not args.difficulty or q["difficulty"] == args.difficulty)
                 and (not args.ids or str(q["id"]) in args.ids)]
    if not questions:
        parser.error("No matching questions")
    source = get_datasource("ecommerce_db")
    identity = {
        "mode": "live_chat_full_schema", "model": LLMService().model, "provider": provider,
        "thinking_request": {"type": "disabled"},
        "database_sha256": digest(source.database), "catalog_sha256": digest(source.catalog),
        "dataset": args.dataset, "dataset_sha256": digest(dataset_path), "worker_per_version": args.jobs,
        "judge_preset": args.judge_preset, "v2_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "v2_worktree_dirty": bool(subprocess.check_output(
            ["git", "status", "--porcelain", "--", "app", "scripts"], cwd=ROOT, text=True).strip()),
    }
    if args.v1_checkout:
        identity["v1_head"] = subprocess.check_output(
            ["git", "-C", str(args.v1_checkout), "rev-parse", "HEAD"], text=True).strip()
        for original, expected in (("ecommerce.db", identity["database_sha256"]),
                                   ("schema_catalog.json", identity["catalog_sha256"]),
                                   ("eval_questions.json", digest(EVAL_PATH))):
            if digest(args.v1_checkout / "data" / original) != expected:
                parser.error(f"Mismatched V1 fixture: {original}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    journal = args.output.with_suffix(".jsonl")
    data = {}
    if journal.exists():
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        if any(record["configuration"] != identity for record in records):
            parser.error("Existing journal has a different configuration or source revision")
        data = {(entry["variant"], entry["round"], entry["id"]): entry for entry in records}
    provider_blocks = {code for code, _ in PROVIDER_BLOCKS.values()}
    retryable = provider_blocks | {"MODEL_UNAVAILABLE"}
    completed = {key for key, entry in data.items() if entry["error"] not in retryable}
    work = [(variant, no, q) for no in range(args.start_round, args.start_round + args.rounds)
            for q in questions for variant in args.variants if (variant, no, q["id"]) not in completed]
    v1_lane = local()
    current = compile_graph()

    halted = Event()

    def evaluate(variant, no, item, resources):
        if halted.is_set():
            return None
        graph = current
        if variant == "v1":
            if not hasattr(v1_lane, "context"):
                v1_lane.context = resources.enter_context(open_v1(
                    args.v1_checkout.resolve(), args.v1_python,
                    args.scratch.resolve() / "v1",
                ))
            graph = v1_lane.context
        result = run_eval_set([item], graph, route_variant="legacy_nodes" if variant == "v1" else variant,
                              judge_preset=args.judge_preset, progress=False)["results"][0]
        if result["error"] in provider_blocks:
            halted.set()
        return {"variant": variant, "round": no, "configuration": identity, **result}

    lock = Lock()
    with ExitStack() as cleanup, journal.open("a", encoding="utf-8") as out:
        class LockedResources:
            def enter_context(self, resource):
                value = resource.__enter__()
                with lock:
                    cleanup.push(resource)
                return value
        resources = LockedResources()
        with ThreadPoolExecutor(args.jobs) as baseline, ThreadPoolExecutor(args.jobs) as updated:
            futures = [(baseline if variant == "v1" else updated).submit(evaluate, variant, no, q, resources)
                       for variant, no, q in work]
            start = len(data)
            count = start
            try:
                for future in as_completed(futures):
                    entry = future.result()
                    if entry is None:
                        continue
                    count += 1
                    key = (entry["variant"], entry["round"], entry["id"])
                    data[key] = entry
                    out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    out.flush()
                    if count == start + 1 or count % 10 == 0:
                        print(f"{count}/{start+len(work)} finished ({entry['variant']} {entry['id']} {entry['status']})",
                              flush=True)
            except KeyboardInterrupt:
                halted.set()
                raise
    rows = [row for (variant, no, qid), row in data.items()
            if variant in args.variants and args.start_round <= no < args.start_round + args.rounds
            and qid in {q["id"] for q in questions}]
    summary = {}
    for variant in args.variants:
        by_difficulty = {}
        for difficulty in sorted({q["difficulty"] for q in questions}):
            group = [r for r in rows if r["variant"] == variant and r["difficulty"] == difficulty]
            by_difficulty[difficulty] = group_summary(group) if group else {"cases": 0}
        summary[variant] = by_difficulty
    stopped = sorted({r["error"] for r in rows if r["error"] in provider_blocks})
    expected = len(questions) * len(args.variants) * args.rounds
    unavailable = sum(r["error"] == "MODEL_UNAVAILABLE" for r in rows)
    args.output.write_text(json.dumps({"configuration": identity, "summary": summary, "results": rows,
                                      "expected_cases": expected, "provider_blocks": stopped,
                                      "temporarily_unavailable_cases": unavailable},
                                      ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if stopped or unavailable or len(rows) != expected:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
