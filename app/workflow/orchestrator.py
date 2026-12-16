"""Serial query orchestration with dependency checks and one repair per step."""

from app.core.errors import ServiceError
from app.nodes.schema_retrieval_node import schema_retrieval_node
from app.nodes.semantic_parse_node import semantic_parse_node
from app.nodes.self_reflection_node import self_reflection_node
from app.nodes.sql_generation_node import sql_generation_node
from app.nodes.sql_review_node import sql_review_node
from app.nodes.sql_validation_node import sql_validation_node
from app.nodes.sql_execution_node import sql_execution_node
from app.nodes.sql_repair_node import sql_repair_node
from app.schemas.state import Text2SQLState
from app.services.context_service import compact_json, context_budget, estimate_tokens, preview_rows
from app.services.db_service import REPAIRABLE_SQL_ERRORS
from app.services.llm_service import LLMService
from app.workflow.query_flow import review_reason, uses_reflection
from app.workflow.trace_wrapper import traced

MERGE_SYSTEM_PROMPT = """
你是数据分析师。根据已执行子查询的结果回答原问题。说明失败的步骤和预览截断情况，
只使用已给出的数据。输出 JSON：{"answer":"...","confidence":0.0}
"""


def _topological_sort(sub_questions: list[dict]) -> list[dict]:
    if not isinstance(sub_questions, list) or len(sub_questions) > 12:
        raise ServiceError("DEPENDENCY_FAILED", "拆解步骤数量或格式无效。")
    ids = set()
    for step in sub_questions:
        if not isinstance(step, dict) or type(step.get("id")) is not int or step["id"] in ids:
            raise ServiceError("DEPENDENCY_FAILED", "子查询的步骤编号无效或重复。")
        if not isinstance(step.get("question"), str) or not step["question"].strip():
            raise ServiceError("DEPENDENCY_FAILED", "子查询的步骤问题为空。")
        ids.add(step["id"])
    for step in sub_questions:
        dependencies = step.get("depends_on", [])
        if not isinstance(dependencies, list) or any(type(dep) is not int or dep not in ids for dep in dependencies):
            raise ServiceError("DEPENDENCY_FAILED", "子查询引用了不存在的步骤依赖。")

    pending = list(sub_questions)
    ordered = []
    resolved = set()
    while pending:
        ready = [step for step in pending if set(step.get("depends_on", [])) <= resolved]
        if not ready:
            raise ServiceError("DEPENDENCY_FAILED", "子查询的步骤依赖存在环。")
        for step in ready:
            ordered.append(step)
            resolved.add(step["id"])
            pending.remove(step)
    return ordered


def _run_step(state: Text2SQLState) -> Text2SQLState:
    def run(name, fn):
        state.update(traced(name)(fn)(state))

    for name, node in (
        ("semantic", semantic_parse_node), ("schema", schema_retrieval_node),
        ("sql_gen", sql_generation_node), ("validate", sql_validation_node),
    ):
        run(name, node)

    if not state.get("sql_validation_error") and review_reason(state):
        run("sql_review", sql_review_node)
        run("validate_review", sql_validation_node)
    if state.get("sql_validation_error"):
        state["execution_error"] = state["sql_validation_error"]
        state["execution_error_code"] = state.get("sql_validation_error_code")
    else:
        if uses_reflection(state, subquery=True):
            run("self_reflection", self_reflection_node)
        run("execute", sql_execution_node)

    if state.get("execution_error_code") in REPAIRABLE_SQL_ERRORS:
        run("sql_repair", sql_repair_node)
    return state


def _dependency_context(dependency: dict, budget: int) -> dict:
    sql = dependency.get("sql") or ""
    context = {"step": dependency["sub_id"], "question": dependency["question"][:60]}
    if sql and estimate_tokens(compact_json({**context, "sql": sql})) <= max(0, budget - 300):
        context = {**context, "sql": sql}
    remaining = budget - estimate_tokens(compact_json(context)) - 85
    preview = preview_rows(dependency["rows"], remaining, truncated=dependency["truncated"])
    context["truncated"] = preview["truncated"]
    context["result_summary"] = compact_json(preview)
    if context["truncated"] and sql and "sql" not in context:
        # 依赖结果不完整：尽量附带前置 SQL，让下游按口径重建完整集合。
        # SQL 必须和整个 context JSON 一起计量，预览清空后仍超限就只能退回截断标记。
        candidate = {
            **context, "sql": sql,
            "truncated": True, "result_summary": compact_json(preview_rows([], 0, truncated=True)),
        }
        if estimate_tokens(compact_json(candidate)) <= budget:
            context = candidate
    if estimate_tokens(compact_json(context)) > budget:
        preview = preview_rows([], 0, truncated=True)
        context.update(truncated=True, result_summary=compact_json(preview))
    return context


def orchestrator_node(state: Text2SQLState) -> dict:
    ordered = _topological_sort(state.get("sub_questions", []))
    final_id = ordered[-1]["id"] if ordered else None
    sub_results: dict[int, dict] = {}
    traces = list(state.get("debug_trace", []))
    for step in ordered:
        number = step["id"]
        dependencies = [sub_results[dep] for dep in step.get("depends_on", [])]
        failed = [dep["sub_id"] for dep in dependencies if dep.get("error")]
        if failed:
            sub_results[number] = {
                "sub_id": number, "question": step["question"], "sql": None, "rows": [],
                "error": f"前置步骤 {failed} 失败。", "error_code": "DEPENDENCY_FAILED",
            }
            continue
        budget = context_budget() // max(1, len(dependencies))
        previous = [_dependency_context(dep, budget) for dep in dependencies]
        if number == final_id:
            # 最后一步的结果就是最终答案，必须按原问题的答案形状输出。
            previous.append({"role": "final_answer", "original_question": state["question"][:400]})
        result = _run_step({
            **state, "question": step["question"], "context_from_previous": previous,
            "debug_trace": [],
        })
        traces.extend({**trace, "sub_id": number} for trace in result["debug_trace"])
        sub_results[number] = {
            "sub_id": number, "question": step["question"], "sql": result.get("validated_sql"),
            "rows": result.get("execution_result", []), "truncated": result.get("execution_truncated", False),
            "error": result.get("execution_error"), "error_code": result.get("execution_error_code"),
        }
        if result.get("execution_error_code") in {
            "FORBIDDEN_SQL", "FORBIDDEN_DATASOURCE", "BUDGET_EXCEEDED", "TOOL_TIMEOUT",
        }:
            raise ServiceError(result["execution_error_code"], result["execution_error"])

    results = list(sub_results.values())
    rows_budget = context_budget() // max(1, len(results))
    merge_data = [
        {
            "step": item["sub_id"], "question": item["question"][:180], "error_code": item["error_code"],
            "data": preview_rows(item["rows"], rows_budget, truncated=item.get("truncated", False)),
        }
        for item in results
    ]
    failed = any(item.get("error") for item in results)
    merge = LLMService().generate_json(MERGE_SYSTEM_PROMPT, compact_json({
        "question": state["question"], "results": merge_data,
    })) if any(not item.get("error") for item in results) else {"answer": "子查询未能完成。", "confidence": 0}
    return {
        "sub_results": results, "debug_trace": traces, "final_answer": merge.get("answer", "汇总未完成。"),
        "confidence": float(merge.get("confidence", 0)),
        "execution_error": "部分子查询未能完成。" if failed else None,
        "execution_error_code": "DEPENDENCY_FAILED" if failed else None,
    }
