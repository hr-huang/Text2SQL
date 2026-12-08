from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.core.errors import ServiceError
from app.core.run_scope import TaskScope, use_scope
from app.services import llm_service
from app.workflow import graph, orchestrator
from app.workflow.state_helpers import create_initial_state


def _state():
    return create_initial_state("local", "商品数量", "ecommerce_db")


def test_simple_flow_repairs_validation_error_once_without_reexecuting(monkeypatch):
    calls = []
    monkeypatch.setattr(graph, "intent_node", lambda state: {"is_data_question": True})
    monkeypatch.setattr(graph, "classify_node", lambda state: {"complexity": "simple"})
    monkeypatch.setattr(graph, "semantic_parse_node", lambda state: {})
    monkeypatch.setattr(graph, "schema_retrieval_node", lambda state: {})
    monkeypatch.setattr(graph, "sql_generation_node", lambda state: {"generated_sql": "SELECT missing"})
    monkeypatch.setattr(graph, "sql_validation_node", lambda state: {
        "sql_validation_error": "no such column: missing",
        "sql_validation_error_code": "INVALID_SQL",
    })
    monkeypatch.setattr(graph, "sql_review_node", lambda state: calls.append("review") or {})
    monkeypatch.setattr(graph, "self_reflection_node", lambda state: calls.append("reflection") or {})
    monkeypatch.setattr(graph, "sql_execution_node", lambda state: calls.append("execute") or {})
    monkeypatch.setattr(graph, "sql_repair_node", lambda state: calls.append("repair") or {
        "validated_sql": "SELECT 2 AS n", "execution_result": [{"n": 2}],
        "execution_error": None, "execution_error_code": None,
    })
    monkeypatch.setattr(graph, "answer_node", lambda state: {"final_answer": "完成"})
    result = graph.compile_graph().invoke(_state())
    assert result["execution_result"] == [{"n": 2}]
    assert result["final_answer"] == "完成"
    assert calls == ["repair"]


@pytest.mark.parametrize("plan", [
    [{"id": 1, "depends_on": [2], "question": "A"}],
    [{"id": 1, "depends_on": [1], "question": "A"}],
    [{"id": 1, "depends_on": [2], "question": "A"},
     {"id": 2, "depends_on": [1], "question": "B"}],
    [{"id": 1, "depends_on": [], "question": "A"},
     {"id": 1, "depends_on": [], "question": "B"}],
])
def test_invalid_dependencies_are_never_executed(plan):
    with pytest.raises(ServiceError, match="依赖|编号") as error:
        orchestrator._topological_sort(plan)
    assert error.value.code == "DEPENDENCY_FAILED"


def test_model_usage_is_isolated_and_budget_checked_before_api_call(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.delenv("DEEPSEEK_V4_FLASH_KEY", raising=False)

    def complete(**kwargs):
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2),
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
        )

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    monkeypatch.setattr(llm_service, "_client", lambda *args: fake)

    def run(task_id, limit):
        events = []
        scope = TaskScope(task_id, task_id, lambda event, payload: events.append((event, payload)), max_models=limit)
        with use_scope(scope):
            for _ in range(limit):
                assert llm_service.LLMService().generate_json("test", "fixture") == {"ok": True}
            with pytest.raises(ServiceError) as error:
                llm_service.LLMService().generate_json("test", "second request")
            assert error.value.code == "BUDGET_EXCEEDED"
        assert {payload["task_id"] for _, payload in events} == {task_id}
        return scope.stats()

    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda args: run(*args), [("A", 1), ("B", 2)]))
    assert a["calls"] == 1 and a["total_tokens"] == 6
    assert b["calls"] == 2 and b["total_tokens"] == 12


def test_skipped_dependency_is_propagated_to_grandchild(monkeypatch):
    executed = []

    def run_step(state):
        executed.append(state["question"])
        return {**state, "execution_error": "fixture failure", "execution_error_code": "INVALID_SQL"}

    monkeypatch.setattr(orchestrator, "_run_step", run_step)
    result = orchestrator.orchestrator_node({
        **_state(), "sub_questions": [
            {"id": 1, "question": "first", "depends_on": []},
            {"id": 2, "question": "second", "depends_on": [1]},
            {"id": 3, "question": "third", "depends_on": [2]},
        ],
    })
    assert executed == ["first"]
    assert [step["error_code"] for step in result["sub_results"]] == [
        "INVALID_SQL", "DEPENDENCY_FAILED", "DEPENDENCY_FAILED",
    ]
