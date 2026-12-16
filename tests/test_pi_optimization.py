import json

from app.services.context_service import compact_json, estimate_tokens, preview_rows
from app.workflow.orchestrator import _dependency_context


def _dependency(rows, sql):
    return {"sub_id": 1, "question": "Top products", "sql": sql, "rows": rows, "truncated": False}


def test_truncated_dependency_keeps_rebuild_sql_within_budget():
    sql = "SELECT product_id FROM products WHERE product_id IN (" + ",".join(map(str, range(125))) + ")"
    rows = [{"product_id": number, "name": f"Product {number}"} for number in range(125)]
    budget = 650

    context = _dependency_context(_dependency(rows, sql), budget)

    assert context["truncated"] is True
    assert context["sql"] == sql
    assert json.loads(context["result_summary"]) == {
        "rows": [], "available_rows": len(rows), "shown_rows": 0, "truncated": True,
    }
    assert estimate_tokens(compact_json(context)) <= budget


def test_dependency_sql_is_measured_with_the_whole_context():
    sql = "SELECT product_id FROM products WHERE product_id IN (" + ",".join(map(str, range(100))) + ")"
    rows = [{"product_id": number} for number in range(100)]
    summary = compact_json(preview_rows(rows, 0, truncated=True))
    budget = estimate_tokens(compact_json({
        "step": 1, "question": "Top products", "sql": sql, "truncated": True, "result_summary": summary,
    })) - 1

    context = _dependency_context(_dependency(rows, sql), budget)

    assert estimate_tokens(compact_json(sql)) <= budget
    assert "sql" not in context
    assert context["truncated"] is True
    assert estimate_tokens(compact_json(context)) <= budget


def test_complete_dependency_does_not_force_unaffordable_rebuild_sql():
    sql = "SELECT product_id FROM products WHERE product_id IN (" + ",".join(map(str, range(100))) + ")"

    context = _dependency_context(_dependency([{"product_id": 1}], sql), 400)

    assert context["truncated"] is False
    assert json.loads(context["result_summary"])["rows"] == [{"product_id": 1}]
    assert "sql" not in context
