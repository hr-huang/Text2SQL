"""Replay known implementation defects with SQLite and fixed model responses."""

import argparse
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VARIANTS = ("legacy_nodes", "no_reflection", "conditional_review", "optimized")


def run(source: Path, variant: str) -> dict:
    sys.path.insert(0, str(source))
    os.environ["SILICONFLOW_API_KEY"] = ""
    from app.prompts.answer_prompt import ANSWER_SYSTEM_PROMPT
    from app.prompts.classify_prompt import CLASSIFY_SYSTEM_PROMPT
    from app.prompts.intent_prompt import INTENT_SYSTEM_PROMPT
    from app.prompts.self_reflection_prompt import SELF_REFLECTION_SYSTEM_PROMPT
    from app.prompts.semantic_parse_prompt import SEMANTIC_PARSE_SYSTEM_PROMPT
    from app.prompts.sql_generation_prompt import SQL_GENERATION_SYSTEM_PROMPT
    from app.services.db_service import DBService
    from app.services.llm_service import LLMService
    from app.workflow.graph import compile_graph
    from app.workflow.orchestrator import _topological_sort
    from app.workflow.state_helpers import create_initial_state

    db = DBService()
    probes = {}
    for name, sql in (
        ("read_sqlite_catalog", "SELECT name FROM sqlite_master"),
        ("over_limit", "SELECT order_id FROM orders ORDER BY order_id LIMIT 800"),
    ):
        reply = db.execute_readonly_sql("ecommerce_db", sql)
        probes[name] = {
            "success": reply["success"], "rows_returned": len(reply["rows"]),
            "error_code": reply.get("error_code"), "truncated": reply.get("truncated"),
        }

    cycle = [{"id": 1, "question": "第一步", "depends_on": [2]},
             {"id": 2, "question": "第二步", "depends_on": [1]}]
    try:
        probes["cycle"] = {"ordered_ids": [step["id"] for step in _topological_sort(cycle)]}
    except Exception as exc:
        probes["cycle"] = {"error_code": getattr(exc, "code", type(exc).__name__)}

    operations = []
    responses = {
        INTENT_SYSTEM_PROMPT: ("intent", {"is_data_question": True}),
        CLASSIFY_SYSTEM_PROMPT: ("classify", {"complexity": "simple"}),
        SEMANTIC_PARSE_SYSTEM_PROMPT: ("semantic", {"metrics": ["订单数"]}),
        SQL_GENERATION_SYSTEM_PROMPT: ("sql_generation", {"sql": "SELECT COUNT(*) AS n FROM orders"}),
        SELF_REFLECTION_SYSTEM_PROMPT: ("reflection", {"risk_level": "low"}),
        ANSWER_SYSTEM_PROMPT: ("answer", {"answer": "查询完成", "confidence": 1}),
    }

    def generate(self, system_prompt, user_prompt):
        operation, response = responses[system_prompt]
        operations.append(operation)
        return response

    def tools(self, **kwargs):
        operations.append("review")
        return {"tool_name": "approve_sql", "arguments": {"confidence": 1}}

    state = create_initial_state("fixture", "一共有多少笔订单？", "ecommerce_db")
    state["route_variant"] = variant
    with patch.object(LLMService, "__init__", lambda self: None), patch.object(
        LLMService, "generate_json", generate
    ), patch.object(LLMService, "generate_with_tools", tools):
        output = compile_graph().invoke(state)
    probes["simple_route"] = {
        "mock_model_calls": len(operations), "operations": operations,
        "trace_nodes": [entry["node"] for entry in output["debug_trace"]],
        "rows": output["execution_result"],
    }
    return probes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--variant", choices=VARIANTS, default="optimized")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps({"mode": "offline_controls", "variant": args.variant, "probes": run(
        args.source.resolve(), args.variant,
    )}, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    main()
