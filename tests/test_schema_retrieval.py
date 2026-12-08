import json
from pathlib import Path

from app.services.business_metrics import metric_hints
from app.services.schema_service import SchemaService

ROOT = Path(__file__).resolve().parents[1]


def test_chroma_index_reuses_same_version_and_isolates_changed_catalog(monkeypatch, tmp_path):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "fixture-embeddings")
    monkeypatch.setenv("RAG_THRESHOLD", "0")
    monkeypatch.setenv("RAG_MODE", "configured")
    monkeypatch.setenv("RAG_RERANK_ENABLED", "0")
    monkeypatch.setenv("TEXT2SQL_CHROMA_DIR", str(tmp_path / "chroma"))
    catalog = tmp_path / "catalog.json"
    original = json.loads((ROOT / "data/schema_catalog.json").read_text(encoding="utf-8"))
    catalog.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setenv("TEXT2SQL_CATALOG_PATH", str(catalog))
    batches = []
    reranker_documents = []

    def embeddings(self, texts, batch=50):
        batches.append(len(texts))
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def rerank(self, query, documents, top_n):
        reranker_documents.append(set(documents))
        return [(i, 1.0 / (i + 1)) for i in range(top_n)]

    monkeypatch.setattr(SchemaService, "_embed_batch", embeddings)
    monkeypatch.setattr(SchemaService, "_rerank", rerank)
    cold = SchemaService()
    result = cold.search_relevant_schema("ecommerce_db", "统计订单数", include_rankings=True)
    assert result["retrieval_mode"] == "hybrid"
    assert result["candidate_tables"]
    assert set(result["table_rankings"]["rerank_top_12"]) == {t["table_name"] for t in result["candidate_tables"]}
    assert batches[0] > 27
    batches.clear()
    warm = SchemaService()
    assert warm.schema_version == cold.schema_version
    warm_result = warm.search_relevant_schema("ecommerce_db", "统计订单数")
    assert warm_result["retrieval_mode"] == "hybrid"
    assert "table_rankings" not in warm_result
    assert batches == [1]
    assert reranker_documents[0] == reranker_documents[1]

    original["tables"][0]["description"] = "目录版本发生变化"
    catalog.write_text(json.dumps(original), encoding="utf-8")
    changed = SchemaService()
    assert changed.schema_version != cold.schema_version
    assert changed._chroma_path != cold._chroma_path


def test_business_metric_dictionary_has_concrete_source_columns():
    hints = metric_hints("销量、折后销售额和退货率")
    assert len(hints) == 3
    assert "order_details.quantity" in hints[0]
    assert "(1 - discount)" in hints[1]
    assert "去重订单数" in hints[2]
    payment_hint = metric_hints("按支付方式统计成功支付的订单数和实付金额")
    assert len(payment_hint) == 1
    assert "COUNT(DISTINCT payments.order_id)" in payment_hint[0]
    assert "payments.status = '成功'" in payment_hint[0]
