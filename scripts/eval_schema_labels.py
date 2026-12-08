"""Extract reference schema labels from the original questions' gold SQL."""

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from app.services.datasources import load_catalog


def reference_labels(sql: str) -> tuple[set[str], set[str]]:
    catalog = load_catalog("ecommerce_db").data
    schema = {
        table["table_name"]: {col["column_name"]: col["type"] or "TEXT" for col in table["columns"]}
        for table in catalog["tables"]
    }
    root = sqlglot.parse_one(sql, read="sqlite")
    try:
        root = qualify(root.copy(), dialect="sqlite", schema=schema,
                       quote_identifiers=False, validate_qualify_columns=False, expand_stars=False)
    except sqlglot.errors.SqlglotError:
        pass
    tables = set()
    columns = set()
    for scope in traverse_scope(root):
        for _, source in scope.selected_sources.values():
            if isinstance(source, exp.Table):
                tables.add(source.name)
        for column in scope.columns:
            source = scope.sources.get(column.table)
            if isinstance(source, exp.Table) and column.name in schema.get(source.name, {}):
                columns.add(f"{source.name}.{column.name}")
    return tables, columns


def coverage(question: dict, trace: list[dict]) -> dict:
    if "required_tables" in question:
        required_tables = set(question["required_tables"])
        required_columns = set(question["required_columns"])
        source = "manual_holdout"
    else:
        required_tables, required_columns = reference_labels(question["gold_sql"])
        source = "gold_sql_ast"
    seen_tables = set()
    seen_columns = set()
    retrieval = []
    for entry in trace:
        if entry.get("node") != "schema":
            continue
        summary = entry.get("output", {})
        retrieval.append(summary.get("retrieval_mode"))
        seen_tables.update(table["table_name"] for table in summary.get("candidate_tables", []))
        seen_columns.update(f"{col['table_name']}.{col['column_name']}"
                            for col in summary.get("candidate_columns", []))
    return {
        "label_source": source,
        "retrieval_modes": retrieval,
        "required_tables": sorted(required_tables),
        "required_columns": sorted(required_columns),
        "table_recall": len(required_tables & seen_tables) / len(required_tables) if required_tables else None,
        "complete_table_recall": required_tables <= seen_tables if required_tables else None,
        "field_recall": len(required_columns & seen_columns) / len(required_columns) if required_columns else None,
    }
