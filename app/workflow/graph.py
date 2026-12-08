"""LangGraph workflow and conditional SQL review and repair routes."""

from langgraph.graph import END, START, StateGraph

from app.core.run_scope import TaskScope, current_scope, use_scope
from app.nodes.answer_node import answer_node
from app.nodes.classify_node import classify_node
from app.nodes.decompose_node import decompose_node
from app.nodes.intent_node import intent_node
from app.nodes.schema_retrieval_node import schema_retrieval_node
from app.nodes.self_reflection_node import self_reflection_node
from app.nodes.semantic_parse_node import semantic_parse_node
from app.nodes.sql_execution_node import sql_execution_node
from app.nodes.sql_generation_node import sql_generation_node
from app.nodes.sql_repair_node import sql_repair_node
from app.nodes.sql_review_node import sql_review_node
from app.nodes.sql_validation_node import sql_validation_node
from app.nodes.terminal_nodes import (
    answer_exec_failed_node, answer_non_data_node, answer_validation_failed_node,
)
from app.schemas.state import Text2SQLState
from app.services.context_service import resolve_context_node
from app.services.db_service import REPAIRABLE_SQL_ERRORS
from app.workflow.orchestrator import orchestrator_node
from app.workflow.query_flow import review_reason, uses_reflection
from app.workflow.trace_wrapper import traced


def route_after_intent(state: Text2SQLState) -> str:
    return "classify" if state.get("is_data_question") else "answer_non_data"


def route_after_classify(state: Text2SQLState) -> str:
    return "decompose" if state.get("force_decompose") or state.get("complexity") == "complex" else "semantic"


def route_after_decompose(state: Text2SQLState) -> str:
    return "orchestrator" if state.get("sub_questions") else "semantic"


def route_after_validate(state: Text2SQLState) -> str:
    if state.get("sql_validation_error"):
        if state.get("sql_validation_error_code") in REPAIRABLE_SQL_ERRORS:
            return "sql_repair"
        return "answer_validation_failed"
    if review_reason(state):
        return "sql_review"
    return "self_reflection" if uses_reflection(state) else "execute"


def route_after_review_validation(state: Text2SQLState) -> str:
    if state.get("sql_validation_error"):
        if state.get("sql_validation_error_code") in REPAIRABLE_SQL_ERRORS:
            return "sql_repair"
        return "answer_validation_failed"
    return "self_reflection" if uses_reflection(state) else "execute"


def route_after_execute(state: Text2SQLState) -> str:
    if not state.get("execution_error"):
        return "answer"
    if state.get("execution_error_code") in REPAIRABLE_SQL_ERRORS:
        return "sql_repair"
    return "answer_exec_failed"


def route_after_repair(state: Text2SQLState) -> str:
    return "answer_exec_failed" if state.get("execution_error") else "answer"


def compile_graph(checkpointer=None):
    builder = StateGraph(Text2SQLState)
    nodes = {
        "context": resolve_context_node,
        "detect_intent": intent_node,
        "classify": classify_node,
        "decompose": decompose_node,
        "orchestrator": orchestrator_node,
        "semantic": semantic_parse_node,
        "schema": schema_retrieval_node,
        "sql_gen": sql_generation_node,
        "validate": sql_validation_node,
        "sql_review": sql_review_node,
        "validate_review": sql_validation_node,
        "self_reflection": self_reflection_node,
        "execute": sql_execution_node,
        "sql_repair": sql_repair_node,
        "answer": answer_node,
        "answer_non_data": answer_non_data_node,
        "answer_validation_failed": answer_validation_failed_node,
        "answer_exec_failed": answer_exec_failed_node,
    }
    for name, node in nodes.items():
        builder.add_node(name, traced(name)(node))

    for start, end in (
        (START, "context"), ("context", "detect_intent"), ("semantic", "schema"),
        ("schema", "sql_gen"), ("sql_gen", "validate"), ("sql_review", "validate_review"),
        ("self_reflection", "execute"),
    ):
        builder.add_edge(start, end)
    for start, route, targets in (
        ("detect_intent", route_after_intent, ["classify", "answer_non_data"]),
        ("classify", route_after_classify, ["decompose", "semantic"]),
        ("decompose", route_after_decompose, ["orchestrator", "semantic"]),
        ("validate", route_after_validate, [
            "sql_review", "self_reflection", "execute", "sql_repair", "answer_validation_failed",
        ]),
        ("validate_review", route_after_review_validation, [
            "self_reflection", "execute", "sql_repair", "answer_validation_failed",
        ]),
        ("execute", route_after_execute, ["answer", "sql_repair", "answer_exec_failed"]),
        ("sql_repair", route_after_repair, ["answer", "answer_exec_failed"]),
    ):
        builder.add_conditional_edges(start, route, targets)
    for terminal in ("answer", "answer_non_data", "answer_validation_failed", "answer_exec_failed", "orchestrator"):
        builder.add_edge(terminal, END)
    return builder.compile(checkpointer=checkpointer)


_graph = None


def get_graph():
    if _graph is None:
        raise RuntimeError("Graph not compiled. Call set_graph() after compile_graph().")
    return _graph


def set_graph(compiled_graph):
    global _graph
    _graph = compiled_graph


def run_text2sql_workflow(state: Text2SQLState) -> Text2SQLState:
    graph = get_graph()
    task_id = state.get("task_id") or state["trace_id"]
    config = {"configurable": {"thread_id": task_id}}
    if current_scope():
        return graph.invoke(state, config=config)
    with use_scope(TaskScope(task_id, state["trace_id"])):
        return graph.invoke(state, config=config)
