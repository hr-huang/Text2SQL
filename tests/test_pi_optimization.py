"""隔离回归：RAG 全量 fallback 下中/复杂题的通用失败类别。

1. 依赖结果不完整（预览截断）时下游只能枚举部分结果；
2. 聚合粒度漂移（用明细行数代替业务实体数、去重改变均值粒度）；
3. 多跳最后一步的输出形状不匹配原问题。

这些用例不调用真实模型，也不读网络/凭据。
"""

from types import SimpleNamespace

from app.prompts.decompose_prompt import DECOMPOSE_SYSTEM_PROMPT
from app.prompts.sql_generation_prompt import (
    SQL_GENERATION_SYSTEM_PROMPT,
    build_sql_generation_user_prompt,
)
from app.services.context_service import compact_json, estimate_tokens, preview_rows
from app.workflow import orchestrator


def _generation_prompt(context_from_previous=None):
    return build_sql_generation_user_prompt(
        question="这些客户分别买了哪些品类",
        metrics=["消费总额"],
        dimensions=["客户"],
        filters={},
        time_range={},
        sort={},
        limit=None,
        candidate_tables=[{"table_name": "customers", "description": "客户"}],
        candidate_columns=[
            {"table_name": "customers", "column_name": "customer_id", "type": "INTEGER"},
        ],
        context_from_previous=context_from_previous,
    )


def _dependency(sub_id, rows, sql="SELECT product_id FROM products", truncated=False):
    return {
        "sub_id": sub_id, "question": f"步骤 {sub_id}", "sql": sql,
        "rows": rows, "truncated": truncated,
    }


# ── 1. 依赖结果不完整 ─────────────────────────────────────────────


def test_truncated_dependency_keeps_rebuild_sql_within_budget():
    sql = "SELECT " + "x" * 300 + " FROM t"
    rows = [{"product_id": n, "note": "x" * 30} for n in range(200)]
    context = orchestrator._dependency_context(_dependency(1, rows, sql=sql), 500)
    assert context["truncated"] is True
    assert context["sql"] == sql
    assert estimate_tokens(compact_json(context)) <= 500


def test_dependency_sql_is_measured_with_the_whole_context():
    """边界：SQL 单独计量放得下，但与整体 context JSON 一起超限时不能强加。"""
    sql = "SELECT " + "a" * 200 + " FROM t"
    rows = [{"product_id": n} for n in range(50)]
    empty = compact_json(preview_rows([], 0, truncated=True))
    floor = estimate_tokens(compact_json({
        "step": 1, "question": "步骤 1", "sql": sql,
        "truncated": True, "result_summary": empty,
    }))
    budget = floor - 1
    # 前提：只按 SQL 自身计量会误判为放得下。
    assert estimate_tokens(compact_json(sql)) <= budget
    context = orchestrator._dependency_context(_dependency(1, rows, sql=sql), budget)
    assert "sql" not in context
    assert context["truncated"] is True
    assert estimate_tokens(compact_json(context)) <= budget


def test_complete_dependency_does_not_force_unaffordable_rebuild_sql():
    sql = "SELECT " + "x" * 300 + " FROM t"
    context = orchestrator._dependency_context(_dependency(1, [{"product_id": 1}], sql=sql), 400)
    assert context["truncated"] is False
    assert "sql" not in context


def test_generation_prompt_forbids_partial_dependency_enumeration():
    truncated = {
        "step": 1, "question": "消费最高的10个客户", "truncated": True,
        "sql": "SELECT customer_id FROM orders GROUP BY customer_id ORDER BY SUM(total_amount) DESC LIMIT 10",
        "result_summary": '{"rows":[],"available_rows":10,"shown_rows":0,"truncated":true}',
    }
    prompt = _generation_prompt([truncated])
    assert "重建完整集合" in prompt
    assert "绝不能只用预览里的部分 ID/取值做 IN 过滤" in prompt
    assert truncated["sql"] in prompt


# ── 2. 聚合粒度 ────────────────────────────────────────────────


def test_generation_prompt_pins_entity_counting_and_avoids_grain_drift():
    assert "COUNT(DISTINCT 业务ID)" in SQL_GENERATION_SYSTEM_PROMPT
    assert "不要在聚合子查询里加 DISTINCT" in SQL_GENERATION_SYSTEM_PROMPT


# ── 3. 多跳最后一步的输出形状 ────────────────────────────────────


def test_orchestrator_marks_only_final_step_with_answer_shape(monkeypatch):
    captured = []

    def run_step(state):
        captured.append((state["question"], list(state.get("context_from_previous") or [])))
        return {
            **state, "validated_sql": "SELECT 1 AS n", "execution_result": [{"n": 1}],
            "execution_error": None, "execution_error_code": None, "debug_trace": [],
        }

    monkeypatch.setattr(orchestrator, "_run_step", run_step)
    monkeypatch.setattr(orchestrator, "LLMService", lambda: SimpleNamespace(
        generate_json=lambda *args, **options: {"answer": "ok", "confidence": 0.5},
    ))
    question = "消费最高的10个客户分别买了哪些品类？"
    result = orchestrator.orchestrator_node({
        "question": question,
        "sub_questions": [
            {"id": 1, "question": "消费最高的10个客户", "depends_on": []},
            {"id": 2, "question": "这些客户分别买了哪些品类", "depends_on": [1]},
        ],
        "debug_trace": [],
    })
    assert [q for q, _ in captured] == ["消费最高的10个客户", "这些客户分别买了哪些品类"]
    assert not any(entry.get("role") == "final_answer" for entry in captured[0][1])
    markers = [entry for entry in captured[1][1] if entry.get("role") == "final_answer"]
    assert len(markers) == 1
    assert markers[0]["original_question"] == question
    assert result["final_answer"] == "ok"


def test_generation_prompt_renders_final_step_answer_shape():
    marker = {"role": "final_answer", "original_question": "消费最高的10个客户分别买了哪些品类？"}
    prompt = _generation_prompt([marker])
    assert "这是多跳查询的最后一步" in prompt
    assert "最终结果必须严格匹配原问题明确要求的答案形状" in prompt
    assert "消费最高的10个客户分别买了哪些品类？" in prompt
    # 只有最终步骤标记、没有依赖时，不渲染“前置步骤”区块
    assert "前置步骤已执行完毕" not in prompt


def test_final_shape_prompt_allows_relation_detail_and_uses_window_for_topn():
    for prompt in (SQL_GENERATION_SYSTEM_PROMPT, DECOMPOSE_SYSTEM_PROMPT):
        assert "关系明细" in prompt
        assert "窗口函数" in prompt
    assert "不要用笼统的全局 LIMIT 截断" in SQL_GENERATION_SYSTEM_PROMPT
    assert "最后一步的输出形状必须就是原问题明确要求的答案形状" in DECOMPOSE_SYSTEM_PROMPT
