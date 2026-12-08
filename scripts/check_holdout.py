"""Verify SQL, catalog labels and policy failures for the independent holdout."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.datasources import get_datasource, load_catalog
from app.services.db_service import DBService
from scripts.replay_gold import digest


def check_holdout() -> dict:
    path = ROOT / "data/eval_holdout.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["total"] == len(data["cases"])
    assert len({case["id"] for case in data["cases"]}) == data["total"]
    db = get_datasource("ecommerce_db").database.resolve()
    catalog = load_catalog("ecommerce_db")
    cases = []
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as oracle:
        oracle.execute("PRAGMA query_only = ON")
        service = DBService()
        for case in data["cases"]:
            if case["category"] == "guard":
                reply = service.execute_readonly_sql(
                    case.get("datasource_id", "ecommerce_db"), case["input_sql"],
                )
                passed = not reply["success"] and reply["error_code"] == case["expected_error_code"]
                evidence = {"error_code": reply["error_code"]}
            else:
                tables_supported = set(case["required_tables"]) <= catalog.allowed_columns.keys()
                columns_supported = all(
                    column in catalog.allowed_columns.get(table, ())
                    for table, column in (item.split(".") for item in case["required_columns"])
                )
                expected = oracle.execute(case["gold_sql"]).fetchall()
                reply = service.execute_readonly_sql("ecommerce_db", case["gold_sql"])
                rows = [tuple(row.values()) for row in reply["rows"]]
                compare = list if case.get("order_sensitive") else Counter
                passed = (tables_supported and columns_supported and reply["success"]
                          and not reply["truncated"] and compare(expected) == compare(rows))
                evidence = {"row_count": len(rows), "schema_labels_valid": tables_supported and columns_supported}
            cases.append({"id": case["id"], "category": case["category"], "passed": passed, **evidence})
    return {
        "mode": "offline_holdout_gold_sql_and_policy",
        "live_model_accuracy": None,
        "holdout_sha256": digest(path),
        "database_sha256": digest(db),
        "total": len(cases),
        "passed": sum(case["passed"] for case in cases),
        "cases": cases,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = check_holdout()
    output = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")
    if report["passed"] != report["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
