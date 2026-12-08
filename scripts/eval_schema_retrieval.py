"""Measure the existing retrieval stages with local ONNX weights and no API calls."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import mean
from time import perf_counter
from unittest.mock import patch

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer


ROOT = Path(__file__).resolve().parents[1]
DATASOURCE = "ecommerce_db"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class LocalModel:
    def __init__(self, model: Path, threads: int):
        self.tokenizer = Tokenizer.from_file(str(model.with_name("tokenizer.json")))
        pad_token = next(token for token in ("<pad>", "[PAD]") if self.tokenizer.token_to_id(token) is not None)
        self.tokenizer.enable_padding(pad_token=pad_token, pad_id=self.tokenizer.token_to_id(pad_token))
        self.tokenizer.enable_truncation(max_length=256)
        settings = ort.SessionOptions()
        settings.intra_op_num_threads = threads
        settings.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model), sess_options=settings, providers=["CPUExecutionProvider"])

    def predict(self, texts: list[str] | list[tuple[str, str]], name: str) -> np.ndarray:
        encoded = self.tokenizer.encode_batch(texts)
        attributes = {"input_ids": "ids", "attention_mask": "attention_mask", "token_type_ids": "type_ids"}
        inputs = {
            item.name: np.asarray([getattr(row, attributes[item.name]) for row in encoded], dtype=np.int64)
            for item in self.session.get_inputs()
        }
        return self.session.run([name], inputs)[0]

    def embeddings(self, texts: list[str], batch: int) -> list[list[float]]:
        result = []
        for start in range(0, len(texts), batch):
            vectors = self.predict(texts[start:start + batch], "last_hidden_state")[:, 0, :]
            vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
            result.extend(vectors.tolist())
        return result

    def rerank(self, question: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        if not documents:
            return []
        pairs = [(question, document) for document in documents]
        scores = self.predict(pairs, "logits").reshape(len(pairs))
        ranks = scores.argsort(kind="stable")[::-1][:top_n]
        return [(int(i), float(scores[i])) for i in ranks]


def local_service(embedder, reranker, identity, descriptions, query_prefix):
    from app.services.schema_service import SchemaService

    class LocalSchemaService(SchemaService):
        def _has_embeddings(self) -> bool:
            return True

        def _index_provider(self) -> str:
            return f"local-onnx:{identity}"

        def _embed(self, text: str) -> list[float]:
            return self._embed_batch([query_prefix + text])[0]

        def _embed_batch(self, texts: list[str], batch: int = 16) -> list[list[float]]:
            return embedder.embeddings(texts, batch)

        def _rerank(self, question, documents, top_n):
            return reranker.rerank(question, documents, top_n)

        def _build_texts(self):
            texts = super()._build_texts()
            table_texts, table_ids, *_ = texts
            for i, table_id in enumerate(table_ids):
                name = table_id.removeprefix("t_")
                if name in descriptions:
                    table_texts[i] += f" 业务描述：{descriptions[name]}"
                    self._table_text_cache[name] = table_texts[i]
            return texts

    return LocalSchemaService


def evaluate_case(service, case, prompt_tokenizer, metric_labels):
    from app.prompts.sql_generation_prompt import build_sql_generation_user_prompt
    from scripts.eval_schema_labels import reference_labels

    question = case["question"]
    if "required_tables" in case:
        tables = set(case["required_tables"])
        columns = set(case["required_columns"])
        label_source = "manual_holdout"
    else:
        tables, columns = reference_labels(case["gold_sql"])
        label_source = "gold_sql_ast"
    if not tables:
        raise ValueError(f"Missing reference tables for {case['id']}")

    started = perf_counter()
    result = service.search_relevant_schema(DATASOURCE, question, include_rankings=True)
    latency_ms = (perf_counter() - started) * 1000

    candidate_tables = [table["table_name"] for table in result["candidate_tables"]]
    candidate_columns = [f"{c['table_name']}.{c['column_name']}" for c in result["candidate_columns"]]
    missing_tables = tables.difference(candidate_tables)
    missing_columns = columns.difference(candidate_columns)
    prompt = build_sql_generation_user_prompt(
        question, [], [], {}, {}, {}, None, result["candidate_tables"], result["candidate_columns"],
    )
    return {
        "id": case["id"],
        "question": question,
        "label_source": label_source,
        "mode": result["retrieval_mode"],
        "required_tables": sorted(tables),
        "required_columns": sorted(columns),
        "reference_metrics": metric_labels.get(str(case["id"])),
        "candidate_tables": candidate_tables,
        "table_rankings": result.get("table_rankings"),
        "missing_tables": sorted(missing_tables),
        "missing_columns": sorted(missing_columns),
        "table_recall": 1 - len(missing_tables) / len(tables),
        "all_required_tables": not missing_tables,
        "field_recall": 1 - len(missing_columns) / len(columns) if columns else None,
        "prompt_tokens_local": len(prompt_tokenizer.encode(prompt, add_special_tokens=False).ids),
        "lookup_ms": round(latency_ms, 3),
    }


def summarize(cases):
    fields = [item["field_recall"] for item in cases if item["field_recall"] is not None]
    return {
        "cases": len(cases),
        "macro_candidate_table_recall": mean(item["table_recall"] for item in cases),
        "macro_table_recall_at_12": mean(item["table_recall"] for item in cases) if cases[0]["mode"] == "hybrid" else None,
        "complete_table_cases": sum(item["all_required_tables"] for item in cases),
        "macro_field_recall": mean(fields) if fields else None,
        "field_recall_cases": len(fields),
        "average_candidate_table_count": mean(len(item["candidate_tables"]) for item in cases),
        "average_prompt_tokens_local": mean(item["prompt_tokens_local"] for item in cases),
        "lookup_ms_p50": float(np.percentile([item["lookup_ms"] for item in cases], 50)),
        "lookup_ms_p95": float(np.percentile([item["lookup_ms"] for item in cases], 95)),
    }


def compare_missing_tables(original_cases, described_cases):
    differences = []
    for original, described in zip(original_cases, described_cases, strict=True):
        if original["id"] != described["id"] or original["required_tables"] != described["required_tables"]:
            raise ValueError("The two retrieval strategies must share the same cases and table labels")
        before = set(original["missing_tables"])
        after = set(described["missing_tables"])
        if before or after:
            differences.append({
                "id": original["id"],
                "restored_tables": sorted(before - after),
                "newly_missing_tables": sorted(after - before),
                "still_missing_tables": sorted(before & after),
            })
    return differences


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embedding-onnx", required=True, type=Path)
    parser.add_argument("--reranker-onnx", required=True, type=Path)
    parser.add_argument("--prompt-tokenizer", required=True, type=Path)
    parser.add_argument("--index-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--dataset", choices=("original", "holdout"), default="original")
    parser.add_argument("--question-id", action="append", help="repeat to trace selected questions")
    parser.add_argument("--descriptions", type=Path)
    parser.add_argument("--strategy", action="append",
                        choices=("full", "hybrid_original_text", "hybrid_business_descriptions"))
    parser.add_argument("--query-prefix", default="")
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    if "hybrid_business_descriptions" in (args.strategy or ()) and not args.descriptions:
        parser.error("--strategy hybrid_business_descriptions requires --descriptions")

    experiment_environment = {
        "PYTHON_DOTENV_DISABLED": "1",
        "SILICONFLOW_API_KEY": "",
        "TEXT2SQL_CATALOG_PATH": str(ROOT / "data" / "schema_catalog.json"),
    }
    with patch.dict("os.environ", experiment_environment):
        from app.services.schema_service import SchemaService

        models = (args.embedding_onnx, args.reranker_onnx)
        embedder, reranker = [LocalModel(model, args.threads) for model in models]
        model_hashes = {label: {"model": digest(model), "tokenizer": digest(model.with_name("tokenizer.json"))}
                        for label, model in zip(("embedding", "rerank"), models, strict=True)}
        prompt_tokenizer = Tokenizer.from_file(str(args.prompt_tokenizer))
        prompt_tokenizer.no_truncation()
        prompt_tokenizer.no_padding()
        dataset_path = ROOT / "data" / ("eval_questions.json" if args.dataset == "original" else "eval_holdout.json")
        payload = json.loads(dataset_path.read_text(encoding="utf-8"))
        questions = [case for case in payload.get("questions", payload.get("cases", [])) if "gold_sql" in case]
        metric_path = ROOT / "data" / "schema_eval_metric_labels.json"
        metric_labels = json.loads(metric_path.read_text(encoding="utf-8")) if args.dataset == "original" else {}
        if args.dataset == "original" and set(metric_labels) != {str(case["id"]) for case in questions}:
            raise ValueError("The reference metric labels must cover the original questions")
        if args.question_id:
            ids = set(args.question_id)
            questions = [case for case in questions if str(case["id"]) in ids]
            if {str(case["id"]) for case in questions} != ids:
                parser.error("--question-id must match a SQL case in the selected dataset")
        modes = {"full": {}, "hybrid_original_text": {}}
        if args.descriptions:
            modes["hybrid_business_descriptions"] = json.loads(args.descriptions.read_text(encoding="utf-8"))
        if args.strategy:
            modes = {mode: descriptions for mode, descriptions in modes.items() if mode in args.strategy}
        evidence = {
            "config": {
                "dataset": args.dataset,
                "questions_sha256": digest(dataset_path),
                "onnx_sha256": model_hashes,
                "prompt_tokenizer_sha256": digest(args.prompt_tokenizer),
                "query_prefix": args.query_prefix,
                "threads": args.threads,
                "question_ids": args.question_id,
                "question_input": "raw_question",
                "descriptions_sha256": digest(args.descriptions) if args.descriptions else None,
                "reference_metric_labels_sha256": digest(metric_path) if metric_labels else None,
                "final_accuracy": None,
                "final_model_tokens": None,
            },
            "strategies": {},
        }
        for mode, descriptions in modes.items():
            identity = json.dumps((model_hashes, descriptions, args.query_prefix), ensure_ascii=False, sort_keys=True)
            service_class = (SchemaService if mode == "full" else
                             local_service(embedder, reranker, identity, descriptions, args.query_prefix))
            with patch.dict("os.environ", {"RAG_MODE": "full" if mode == "full" else "configured",
                                          "RAG_HYBRID_ENABLED": "1", "RAG_RERANK_ENABLED": "1",
                                          "RAG_THRESHOLD": "0", "TEXT2SQL_CHROMA_DIR": str(args.index_dir)}):
                started = perf_counter()
                service = service_class(DATASOURCE)
                preparation_ms = round((perf_counter() - started) * 1000, 3)
                cases = [evaluate_case(service, question, prompt_tokenizer, metric_labels) for question in questions]
            expected_mode = "full" if mode == "full" else "hybrid"
            if any(case["mode"] != expected_mode for case in cases):
                raise RuntimeError(f"{mode} did not exercise its intended path")
            evidence["strategies"][mode] = {"schema_version": service.schema_version,
                                             "index_preparation_ms": preparation_ms,
                                             "metrics": summarize(cases), "cases": cases}
            print(mode, json.dumps(evidence["strategies"][mode]["metrics"], ensure_ascii=False), flush=True)
        original = evidence["strategies"].get("hybrid_original_text")
        described = evidence["strategies"].get("hybrid_business_descriptions")
        if original and described:
            evidence["retrieval_differences"] = compare_missing_tables(original["cases"], described["cases"])
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
