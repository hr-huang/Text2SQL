from types import SimpleNamespace

import httpx
from openai import APIStatusError
import pytest

from app.core.errors import ServiceError
from app.services.context_service import FOLLOW_UP
from app.services import llm_service
from app.workflow.orchestrator import _dependency_context
from app.workflow.query_flow import review_reason, uses_reflection


def test_context_detects_named_references_without_calendar_false_positive():
    assert FOLLOW_UP.search("该区域的商品总数。")
    assert FOLLOW_UP.search("这两类商品的月均销量是多少？")
    assert not FOLLOW_UP.search("这个月的商品总数。")


def test_dependency_context_never_labels_partial_list_complete():
    record = {
        "sub_id": 1, "question": "第一组", "sql": "SELECT product_id FROM products ORDER BY product_id",
        "rows": [{"product_id": n, "title": "a" * 80} for n in range(200)],
        "truncated": False,
    }
    context = _dependency_context(record, 800)
    assert context["truncated"] is True
    assert context["sql"] == record["sql"]
    assert '"truncated":true' in context["result_summary"]


def test_provider_balance_error_stops_without_retry_or_leaking_body(monkeypatch):
    calls = []

    def blocked(**options):
        calls.append(options)
        response = httpx.Response(402, request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"))
        raise APIStatusError("private gateway response", response=response, body={"private": "fixture"})

    monkeypatch.setenv("DEEPSEEK_V4_FLASH_KEY", "fixture")
    monkeypatch.setenv("DEEPSEEK_V4_FLASH_MODEL", "deepseek-flash")
    monkeypatch.setenv("LLM_THINKING", "disabled")
    monkeypatch.setattr(llm_service, "_client", lambda *_: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=blocked)),
    ))
    with pytest.raises(ServiceError) as error:
        llm_service.LLMService("deepseek_v4_flash").generate_json("JSON", "fixture")
    assert error.value.code == "MODEL_BALANCE_EXHAUSTED"
    assert "private" not in str(error.value)
    assert len(calls) == 1
    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.parametrize("complexity,full_review", [("simple", False), ("medium", True), ("complex", True)])
def test_default_preserves_classic_review_for_non_simple_questions(monkeypatch, complexity, full_review):
    monkeypatch.delenv("TEXT2SQL_ROUTE_VARIANT", raising=False)
    state = {"complexity": complexity, "question": "统计订单"}
    assert bool(review_reason(state)) == full_review
    assert uses_reflection(state) == full_review
    assert not uses_reflection(state, subquery=True)
