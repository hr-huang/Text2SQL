"""Replay checked-in gold SQL against the real demo DB without any model calls."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import mean, median, quantiles
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.db_service import DBService


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replay(rounds: int, dependencies: Path | None = None) -> dict:
    db_path = ROOT / "data/ecommerce.db"
    questions_path = ROOT / "data/eval_questions.json"
    catalog_path = ROOT / "data/schema_catalog.json"
    questions = json.loads(questions_path.read_text(encoding="utf-8"))["questions"]
    service = DBService()
    results = []
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as oracle:
        oracle.execute("PRAGMA query_only = ON")
        for round_index in range(rounds):
            for question in questions:
                sql = question["gold_sql"]
                expected = oracle.execute(sql).fetchall()
                start = perf_counter()
                reply = service.execute_readonly_sql("ecommerce_db", sql)
                elapsed = (perf_counter() - start) * 1000
                actual = [tuple(row.values()) for row in reply["rows"]]
                compare = list if question.get("order_sensitive") else Counter
                status = (
                    "pass" if reply["success"] and compare(expected) == compare(actual)
                    else "mismatch" if reply["success"] else "execution_error"
                )
                results.append({
                    "round": round_index + 1,
                    "id": question["id"],
                    "difficulty": question["difficulty"],
                    "status": status,
                    "duration_ms": round(elapsed, 3),
                    "expected_rows": len(expected),
                    "actual_rows": len(actual),
                    "error": reply.get("error"),
                    "error_code": reply.get("error_code"),
                })
    durations = [item["duration_ms"] for item in results]
    return {
        "mode": "offline_gold_sql_replay",
        "model_calls": 0,
        "live_model_accuracy": None,
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "database_sha256": digest(db_path),
        "questions_sha256": digest(questions_path),
        "schema_catalog_sha256": digest(catalog_path),
        "dependency_file_sha256": digest(dependencies) if dependencies else None,
        "rounds": rounds,
        "questions": len(questions),
        "statuses": Counter(item["status"] for item in results),
        "duration_ms": {
            "mean": round(mean(durations), 3),
            "p50": round(median(durations), 3),
            "p95": round(quantiles(durations, n=100, method="inclusive")[94], 3),
        },
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--deps", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    report = replay(args.rounds, args.deps)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "results"}, indent=2))
    if report["statuses"] != {"pass": report["questions"] * report["rounds"]}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
