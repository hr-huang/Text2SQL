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

    def embeddings(self, texts, batch=50):
        batches.append(len(texts))
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(SchemaService, "_embed_batch", embeddings)
    cold = SchemaService()
    result = cold.search_relevant_schema("ecommerce_db", "统计订单数")
    assert result["retrieval_mode"] == "hybrid"
    assert result["candidate_tables"]
    assert batches[0] > 27
    batches.clear()
    warm = SchemaService()
    assert warm.schema_version == cold.schema_version
    assert warm.search_relevant_schema("ecommerce_db", "统计订单数")["retrieval_mode"] == "hybrid"
    assert batches == [1]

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
