# app/services/schema_service.py
"""Schema retrieval service with multi-stage RAG pipeline.

Pipeline:
    ① Vector recall  — SiliconFlow bge-m3 → ChromaDB ANN
    ② Lexical recall — BM25 (jieba tokenized) on table & column text
    ③ RRF fusion     — Reciprocal Rank Fusion over both recall sources
    ④ Rerank         — SiliconFlow bge-reranker-v2-m3 cross-encoder
    ⑤ Fallback       — any stage failure → degrade to full schema

Caching:
    Schema hash + embedding model name + reranker model name → SHA256.
    If any change, rebuild vector + BM25 indexes from scratch.
"""

from __future__ import annotations

import hashlib
import logging
import os
import pickle
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
from dotenv import load_dotenv
from app.core.errors import ServiceError
from app.core.run_scope import time_left, tool_span
from app.services.datasources import DEFAULT_DATASOURCE, load_catalog

load_dotenv()
_index_lock = Lock()
_logger = logging.getLogger(__name__)


# ── Helpers ──────────────────────────────────────────────────────


def _rrf_fuse(ranked_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """Reciprocal Rank Fusion.

    Each list contributes 1/(k + rank). Higher score = more relevant.
    Returns {item_id: rrf_score}.
    """
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return scores


def _tokenize(text: str) -> list[str]:
    """Tokenize for BM25. Prefer jieba for Chinese; fall back to whitespace."""
    text = text.lower()
    try:
        import jieba
        tokens = [t for t in jieba.lcut(text) if t.strip()]
        if tokens:
            return tokens
    except Exception:
        pass
    return [t for t in text.replace(":", " ").replace(",", " ").replace(".", " ").split() if t]


# ── SchemaService ────────────────────────────────────────────────


class SchemaService:
    def __init__(self, datasource_id: str = DEFAULT_DATASOURCE):
        snapshot = load_catalog(datasource_id)
        self.catalog = snapshot.data
        self.schema_version = snapshot.version

        # ── Configuration (env-driven) ──
        self._rag_threshold = int(os.getenv("RAG_THRESHOLD", "15"))
        self._hybrid_enabled = os.getenv("RAG_HYBRID_ENABLED", "1") == "1"
        self._rerank_enabled = os.getenv("RAG_RERANK_ENABLED", "1") == "1"

        # ── SiliconFlow client (single key for embedding + rerank) ──
        self._sf_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
        self._sf_base = os.getenv("SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1").rstrip("/")
        self._emb_model = os.getenv("SILICONFLOW_EMBEDDING_MODEL", "BAAI/bge-m3")
        self._rerank_model = os.getenv("SILICONFLOW_RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
        self._sf_timeout = float(os.getenv("SILICONFLOW_TIMEOUT", "60"))
        self._index_version = hashlib.sha256(
            f"{datasource_id}:{snapshot.version}:{self._index_provider()}:v2".encode()
        ).hexdigest()
        self._chroma_path = str(Path(os.getenv("TEXT2SQL_CHROMA_DIR", "chroma_data")) / self._index_version)

        # Treat placeholder as not-configured.
        self._sf_configured = bool(self._sf_key) and not self._sf_key.startswith("sk-your_")

        self._embedding_available = (
            self._has_embeddings() and len(self.catalog["tables"]) > self._rag_threshold
            and os.getenv("RAG_MODE", "configured") != "full"
        )

        # Lazy caches populated by _load_index / _build_index.
        self._chroma = None
        self._table_coll = None  # type: ignore[assignment]
        self._col_coll = None  # type: ignore[assignment]
        self._bm25_tables = None  # type: ignore[assignment]
        self._bm25_table_docs: list[str] = []
        self._bm25_table_ids: list[str] = []
        self._bm25_cols = None  # type: ignore[assignment]
        self._bm25_col_docs: list[str] = []
        self._bm25_col_ids: list[str] = []
        self._table_text_cache: dict[str, str] = {}
        self._col_text_cache: dict[str, str] = {}

        if self._embedding_available:
            try:
                with _index_lock:
                    if self._index_version == self._get_stored_hash():
                        self._load_index()
                    else:
                        self._build_index()
                        self._persist_bm25()
                        self._save_schema_hash(self._index_version)
            except ServiceError:
                raise
            except Exception as exc:
                # Embedding/rerank 不可用 → 关闭 RAG，回到全量 schema
                _logger.warning("Schema index unavailable (%s); using full catalog", type(exc).__name__)
                self._embedding_available = False
                self._chroma = None
                self._table_coll = None
                self._col_coll = None
                self._bm25_tables = None
                self._bm25_cols = None

    def _index_provider(self) -> str:
        return f"{self._emb_model}:{self._rerank_model}:{self._sf_base}"

    def _has_embeddings(self) -> bool:
        return self._sf_configured

    # ══════════════════════════════════════════════════════════════
    # Cache hash
    # ══════════════════════════════════════════════════════════════

    def _hash_file_path(self) -> Path:
        return Path(self._chroma_path) / ".schema_hash"

    def _get_stored_hash(self) -> str | None:
        try:
            hp = self._hash_file_path()
            if hp.exists():
                return hp.read_text().strip()
        except Exception:
            pass
        return None

    def _save_schema_hash(self, h: str) -> None:
        try:
            hp = self._hash_file_path()
            hp.parent.mkdir(parents=True, exist_ok=True)
            hp.write_text(h)
        except Exception:
            pass

    # ══════════════════════════════════════════════════════════════
    # Catalog helpers (unchanged behavior)
    # ══════════════════════════════════════════════════════════════

    def get_all_schema(self, datasource_id: str) -> dict[str, Any]:
        if self.catalog["datasource_id"] != datasource_id:
            raise ServiceError("FORBIDDEN_DATASOURCE", "该数据源未配置访问权限。")
        return self.catalog

    def get_table_schema(
        self, datasource_id: str, table_name: str
    ) -> dict[str, Any]:
        catalog = self.get_all_schema(datasource_id)
        for table in catalog["tables"]:
            if table["table_name"] == table_name:
                return table
        return {
            "table_name": table_name,
            "error": f"没有找到表：{table_name}",
            "columns": [],
        }

    def build_all_candidate_schema(self, datasource_id: str) -> dict[str, Any]:
        """全量返回（保留给 tools 和 repair agent 使用，它们需要完整 schema）"""
        catalog = self.get_all_schema(datasource_id)
        candidate_tables = []
        candidate_columns = []

        for table in catalog["tables"]:
            candidate_tables.append({
                "table_name": table["table_name"],
                "business_name": table.get("business_name", table["table_name"]),
                "description": table.get("description", ""),
                "primary_key": table.get("primary_key"),
            })
            for column in table.get("columns", []):
                candidate_columns.append({
                    "table_name": table["table_name"],
                    "column_name": column["column_name"],
                    "type": column.get("type", ""),
                    "business_name": column.get("business_name", column["column_name"]),
                    "description": column.get("description", ""),
                    "sample_values": column.get("sample_values", []),
                    "is_primary_key": column.get("is_primary_key", False),
                    "is_foreign_key": column.get("is_foreign_key", False),
                    "references": column.get("references"),
                })

        return {
            "candidate_tables": candidate_tables,
            "candidate_columns": candidate_columns,
            "candidate_relationships": catalog.get("relationships", []),
            "schema_version": self.schema_version,
            "retrieval_mode": "full",
        }

    # ══════════════════════════════════════════════════════════════
    # SiliconFlow embedding & rerank
    # ══════════════════════════════════════════════════════════════

    def _embed(self, text: str) -> list[float]:
        return self._embed_batch([text])[0]

    def _embed_batch(self, texts: list[str], batch: int = 50) -> list[list[float]]:
        if not self._sf_configured:
            raise RuntimeError("SiliconFlow API key not configured")
        from openai import OpenAI
        all_vectors: list[list[float]] = []
        with OpenAI(api_key=self._sf_key, base_url=self._sf_base, max_retries=0) as client:
            for start in range(0, len(texts), batch):
                with tool_span("schema.embedding", model=self._emb_model) as event:
                    resp = client.embeddings.create(
                        model=self._emb_model, input=texts[start:start + batch], timeout=time_left(self._sf_timeout),
                    )
                    event["input_tokens"] = getattr(getattr(resp, "usage", None), "prompt_tokens", 0)
                    all_vectors.extend(d.embedding for d in resp.data)
        return all_vectors

    def _rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        """Call SiliconFlow /v1/rerank. Returns [(original_index, score), ...] sorted by score desc.

        On failure or when disabled, returns identity ranking (1/(i+1) score) so downstream
        code can still proceed.
        """
        if not documents:
            return []
        if not (self._sf_configured and self._rerank_enabled):
            return [(i, 1.0 / (i + 1)) for i in range(min(top_n, len(documents)))]
        try:
            payload = {
                "model": self._rerank_model,
                "query": query,
                "documents": documents,
                "top_n": min(top_n, len(documents)),
                "return_documents": False,
            }
            with tool_span("schema.rerank", model=self._rerank_model), httpx.Client(timeout=time_left(self._sf_timeout)) as client:
                resp = client.post(
                    f"{self._sf_base}/rerank",
                    headers={
                        "Authorization": f"Bearer {self._sf_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
            return [(r["index"], float(r["relevance_score"])) for r in data["results"]]
        except ServiceError:
            raise
        except (httpx.HTTPError, ValueError, KeyError):
            return [(i, 1.0 / (i + 1)) for i in range(min(top_n, len(documents)))]

    # ══════════════════════════════════════════════════════════════
    # Index build / load
    # ══════════════════════════════════════════════════════════════

    def _build_texts(self) -> tuple[list[str], list[str], list[str], list[str], list[dict], list[dict]]:
        """Build (table_texts, table_ids, col_texts, col_ids, table_metas).

        Also caches text for later reranking.
        """
        table_texts: list[str] = []
        table_ids: list[str] = []
        table_metas: list[dict] = []
        col_texts: list[str] = []
        col_ids: list[str] = []
        col_metas: list[dict] = []

        for table in self.catalog["tables"]:
            col_names = [c["column_name"] for c in table["columns"]]

            text_samples = ""
            num_info_parts: list[str] = []
            for col in table["columns"]:
                samples = col.get("sample_values", [])
                if not samples:
                    continue
                if any(isinstance(v, str) for v in samples) and not text_samples:
                    text_samples = ", ".join(str(v) for v in samples[:5])
                nums = [v for v in samples if isinstance(v, (int, float))]
                if nums:
                    num_info_parts.append(
                        f"{col['column_name']}值如{min(nums)}~{max(nums)}"
                    )
            parts = [f"表 {table['table_name']}: 字段 {', '.join(col_names)}."]
            if text_samples:
                parts.append(f"示例: {text_samples}.")
            if num_info_parts:
                parts.append("; ".join(num_info_parts[:3]))
            table_text = " ".join(parts)
            table_texts.append(table_text)
            table_ids.append(f"t_{table['table_name']}")
            table_metas.append({"table_name": table["table_name"]})
            self._table_text_cache[table["table_name"]] = table_text

            for col in table["columns"]:
                samples = col.get("sample_values", [])
                sample_str = ", ".join(str(v) for v in samples[:3]) if samples else "无"
                col_text = (
                    f"字段 {table['table_name']}.{col['column_name']}: "
                    f"类型 {col.get('type', '')}. 样本值: {sample_str}."
                )
                col_texts.append(col_text)
                col_ids.append(f"c_{table['table_name']}.{col['column_name']}")
                col_metas.append({
                    "table_name": table["table_name"],
                    "column_name": col["column_name"],
                })
                self._col_text_cache[f"{table['table_name']}.{col['column_name']}"] = col_text

        return table_texts, table_ids, col_texts, col_ids, table_metas, col_metas

    def _build_index(self):
        """Build (or rebuild) ChromaDB vector store + BM25 lexical index."""
        import chromadb
        from chromadb.config import Settings
        from rank_bm25 import BM25Okapi

        self._chroma = chromadb.PersistentClient(
            path=self._chroma_path, settings=Settings(anonymized_telemetry=False),
        )

        table_texts, table_ids, col_texts, col_ids, table_metas, col_metas = self._build_texts()

        # ── Vector embeddings (SiliconFlow bge-m3) ──
        all_texts = table_texts + col_texts
        all_vectors = self._embed_batch(all_texts)

        # 表级 collection
        try:
            self._chroma.delete_collection("schema_tables")
        except Exception:
            pass
        self._table_coll = self._chroma.create_collection("schema_tables")
        self._table_coll.add(
            ids=table_ids,
            embeddings=all_vectors[: len(table_texts)],
            metadatas=table_metas,
        )

        # 字段级 collection
        try:
            self._chroma.delete_collection("schema_columns")
        except Exception:
            pass
        self._col_coll = self._chroma.create_collection("schema_columns")
        self._col_coll.add(
            ids=col_ids,
            embeddings=all_vectors[len(table_texts):],
            metadatas=col_metas,
        )

        # ── BM25 lexical index ──
        self._bm25_table_docs = table_texts
        self._bm25_table_ids = table_ids
        self._bm25_tables = BM25Okapi([_tokenize(t) for t in table_texts])

        self._bm25_col_docs = col_texts
        self._bm25_col_ids = col_ids
        self._bm25_cols = BM25Okapi([_tokenize(t) for t in col_texts])

    def _load_index(self):
        """Load ChromaDB collections and BM25 from cache if hash matches."""
        import chromadb
        from chromadb.config import Settings

        self._chroma = chromadb.PersistentClient(
            path=self._chroma_path, settings=Settings(anonymized_telemetry=False),
        )
        try:
            self._table_coll = self._chroma.get_collection("schema_tables")
            self._col_coll = self._chroma.get_collection("schema_columns")
        except Exception:
            self._build_index()
            return

        bm25_path = Path(self._chroma_path) / "bm25.pkl"
        if bm25_path.exists():
            try:
                with open(bm25_path, "rb") as f:
                    data = pickle.load(f)
                    self._bm25_table_docs = data["table_docs"]
                    self._bm25_table_ids = data["table_ids"]
                    self._bm25_tables = data["table_obj"]
                    self._bm25_col_docs = data["col_docs"]
                    self._bm25_col_ids = data["col_ids"]
                    self._bm25_cols = data["col_obj"]
            except Exception:
                self._build_index()
                return
        else:
            self._build_index()
            return

        # Rerank exactly the indexed documents on both a cold build and a warm load.
        self._table_text_cache = {
            key.removeprefix("t_"): document
            for key, document in zip(self._bm25_table_ids, self._bm25_table_docs, strict=True)
        }
        self._col_text_cache = {
            key.removeprefix("c_"): document
            for key, document in zip(self._bm25_col_ids, self._bm25_col_docs, strict=True)
        }

    def _persist_bm25(self):
        """Persist BM25 to disk after _build_index."""
        try:
            path = Path(self._chroma_path) / "bm25.pkl"
            with open(path, "wb") as f:
                pickle.dump({
                    "table_docs": self._bm25_table_docs,
                    "table_ids": self._bm25_table_ids,
                    "table_obj": self._bm25_tables,
                    "col_docs": self._bm25_col_docs,
                    "col_ids": self._bm25_col_ids,
                    "col_obj": self._bm25_cols,
                }, f)
        except Exception:
            pass

    # ══════════════════════════════════════════════════════════════
    # Core RAG: hybrid retrieval + RRF + rerank
    # ══════════════════════════════════════════════════════════════

    def search_relevant_schema(
        self,
        datasource_id: str,
        question: str,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        *,
        include_rankings: bool = False,
    ) -> dict[str, Any]:
        """RAG: hybrid vector + BM25 → RRF → rerank → schema."""
        # 兜底：未配置 SF 或表过少 → 全量返回
        if not self._embedding_available or len(self.catalog["tables"]) <= self._rag_threshold:
            return self.build_all_candidate_schema(datasource_id)

        self.get_all_schema(datasource_id)

        try:
            return {**self._hybrid_search(question, include_rankings=include_rankings), "schema_version": self.schema_version,
                    "retrieval_mode": "hybrid" if self._hybrid_enabled else "vector"}
        except ServiceError:
            raise
        except Exception:
            # 任何阶段失败 → 降级到全量
            return {**self.build_all_candidate_schema(datasource_id), "retrieval_mode": "full_fallback"}

    def _hybrid_search(self, question: str, *, include_rankings: bool = False) -> dict[str, Any]:
        # ── Vector recall (table-level + column-level) ──
        question_vec = self._embed(question)
        table_results = self._table_coll.query(
            query_embeddings=[question_vec], n_results=30
        )
        col_results = self._col_coll.query(
            query_embeddings=[question_vec], n_results=60
        )

        vector_table_ranks = [
            m["table_name"] for m in table_results["metadatas"][0]
        ]
        vector_col_ranks = [
            (m["table_name"], m["column_name"])
            for m in col_results["metadatas"][0]
        ]

        # ── BM25 lexical recall ──
        bm25_table_ranks: list[str] = []
        bm25_col_ranks: list[tuple[str, str]] = []
        if self._hybrid_enabled and self._bm25_tables is not None:
            tokens = _tokenize(question)
            scores = self._bm25_tables.get_scores(tokens)
            bm25_table_ranks = [
                self._bm25_table_ids[i].removeprefix("t_")
                for i in scores.argsort()[::-1]
            ]
        if self._hybrid_enabled and self._bm25_cols is not None:
            tokens = _tokenize(question)
            scores = self._bm25_cols.get_scores(tokens)
            bm25_col_ranks = []
            for i in scores.argsort()[::-1]:
                cid = self._bm25_col_ids[i]
                if cid.startswith("c_"):
                    t, c = cid[2:].split(".", 1)
                    bm25_col_ranks.append((t, c))

        # ── RRF fusion ──
        table_rrf = _rrf_fuse([vector_table_ranks, bm25_table_ranks])
        col_rrf_raw = _rrf_fuse(
            [
                [f"{t}.{c}" for t, c in vector_col_ranks],
                [f"{t}.{c}" for t, c in bm25_col_ranks],
            ]
        )
        col_rrf = {tuple(k.split(".", 1)): v for k, v in col_rrf_raw.items()}

        # ── Rerank top candidates ──
        top_table_candidates = sorted(
            table_rrf.items(), key=lambda x: x[1], reverse=True
        )[:20]
        rerank_in = [self._table_text_cache.get(name, name) for name, _ in top_table_candidates]
        reranked = self._rerank(question, rerank_in, top_n=12)
        top_table_names: set[str] = {
            top_table_candidates[idx][0] for idx, _ in reranked
        }
        if not top_table_names:
            top_table_names = {name for name, _ in top_table_candidates[:10]}

        # 入选表的所有列 + RRF top 60 列（仅入选表）
        selected_cols: set[tuple[str, str]] = set()
        for table in self.catalog["tables"]:
            if table["table_name"] in top_table_names:
                for col in table["columns"]:
                    selected_cols.add((table["table_name"], col["column_name"]))
        for k, _ in sorted(col_rrf.items(), key=lambda x: x[1], reverse=True)[:60]:
            if len(selected_cols) >= 80:
                break
            t, c = k
            if t in top_table_names:
                selected_cols.add((t, c))

        # ── Build response in canonical shape ──
        candidate_tables: list[dict[str, Any]] = []
        candidate_columns: list[dict[str, Any]] = []
        for table in self.catalog["tables"]:
            if table["table_name"] not in top_table_names:
                continue
            candidate_tables.append({
                "table_name": table["table_name"],
                "business_name": table.get("business_name", table["table_name"]),
                "description": table.get("description", ""),
                "primary_key": table.get("primary_key"),
            })
            for column in table.get("columns", []):
                key = (table["table_name"], column["column_name"])
                if key not in selected_cols:
                    continue
                candidate_columns.append({
                    "table_name": table["table_name"],
                    "column_name": column["column_name"],
                    "type": column.get("type", ""),
                    "business_name": column.get("business_name", column["column_name"]),
                    "description": column.get("description", ""),
                    "sample_values": column.get("sample_values", []),
                    "is_primary_key": column.get("is_primary_key", False),
                    "is_foreign_key": column.get("is_foreign_key", False),
                    "references": column.get("references"),
                })

        all_relationships = self.catalog.get("relationships", [])
        filtered_relationships = [
            r for r in all_relationships
            if r["left_table"] in top_table_names
            and r["right_table"] in top_table_names
        ]

        result = {
            "candidate_tables": candidate_tables,
            "candidate_columns": candidate_columns,
            "candidate_relationships": filtered_relationships,
        }
        if include_rankings:
            result["table_rankings"] = {
                "vector": vector_table_ranks,
                "bm25": bm25_table_ranks,
                "rrf_top_20": [name for name, _ in top_table_candidates],
                "rerank_top_12": [top_table_candidates[idx][0] for idx, _ in reranked],
            }
        return result
