from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from app.services.db_service import DBService


@pytest.fixture
def demo_db(monkeypatch, tmp_path):
    path = tmp_path / "demo with space.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript("""
            CREATE TABLE products (id INTEGER PRIMARY KEY, category_id INTEGER, name TEXT);
            CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE internal_data (value TEXT);
            INSERT INTO categories VALUES (1, '电子产品');
            INSERT INTO products VALUES (1, 1, '手机');
            INSERT INTO internal_data VALUES ('private');
        """)
        connection.executemany(
            "INSERT INTO products VALUES (?, 1, ?)", ((n, f"Test {n}") for n in range(2, 601))
        )
    catalog = {
        "datasource_id": "ecommerce_db",
        "tables": [
            {"table_name": "products", "columns": [
                {"column_name": "id"}, {"column_name": "category_id"}
            ]},
            {"table_name": "categories", "columns": [
                {"column_name": "id"}, {"column_name": "name"}
            ]},
        ],
        "relationships": [],
    }
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("TEXT2SQL_DB_PATH", str(path))
    monkeypatch.setenv("TEXT2SQL_CATALOG_PATH", str(catalog_path))
    # V1 has no server-side path overrides. Point its existing service at the same fixture.
    service = DBService()
    service.datasource_map = {"ecommerce_db": Path(path)}
    return service


def test_reject_write_and_keep_fixture_intact(demo_db):
    result = demo_db.execute_readonly_sql("ecommerce_db", "DELETE FROM products")
    assert result.get("error_code") == "FORBIDDEN_SQL"
    assert demo_db.execute_readonly_sql("ecommerce_db", "SELECT COUNT(*) AS n FROM products")["rows"] == [
        {"n": 600}
    ]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM internal_data",
    "SELECT p.name FROM products AS p",
    "SELECT * FROM products",
    "SELECT name FROM sqlite_master",
    "SELECT 1; SELECT 2",
    "PRAGMA user_version",
])
def test_sql_policy_rejects_unauthorized_or_nonquery_inputs(demo_db, sql):
    assert demo_db.execute_readonly_sql("ecommerce_db", sql)["success"] is False


def test_authorized_cte_join_and_aliases(demo_db):
    result = demo_db.execute_readonly_sql("ecommerce_db", """
        WITH selected AS (SELECT category_id FROM products WHERE id <= 2)
        SELECT c.name AS category, COUNT(*) AS n
        FROM selected AS s JOIN categories AS c ON s.category_id = c.id
        GROUP BY c.name
    """)
    assert result["rows"] == [{"category": "电子产品", "n": 2}]


@pytest.mark.parametrize("sql", [
    "SELECT id FROM products ORDER BY id LIMIT 800",
    "SELECT id FROM products ORDER BY id LIMIT -1",
    "SELECT id FROM (SELECT id FROM products LIMIT 599) AS p ORDER BY id",
])
def test_enforces_top_level_limit(demo_db, sql):
    result = demo_db.execute_readonly_sql("ecommerce_db", sql)
    assert result["success"]
    assert len(result["rows"]) == result["row_count"] == 500
    assert result["truncated"]


def test_preserves_explicit_limit_and_offset(demo_db):
    result = demo_db.execute_readonly_sql(
        "ecommerce_db", "SELECT id FROM products ORDER BY id LIMIT 2 OFFSET 1", max_rows=2
    )
    assert result["rows"] == [{"id": 2}, {"id": 3}]
    assert not result["truncated"]


def test_deterministic_validation_reports_unknown_column(demo_db):
    result = demo_db.validate_sql("ecommerce_db", "SELECT invalid_column FROM products")
    assert not result["valid"]
    assert result["error_code"] == "INVALID_SQL"


def test_unknown_source_and_interrupted_query_are_distinct(demo_db, monkeypatch):
    assert demo_db.execute_readonly_sql("other", "SELECT 1")["error_code"] == "FORBIDDEN_DATASOURCE"
    monkeypatch.setenv("TEXT2SQL_SQL_TIMEOUT", "0.001")
    result = demo_db.execute_readonly_sql("ecommerce_db", """
        WITH RECURSIVE counter(x) AS (
            SELECT 1 UNION ALL SELECT x + 1 FROM counter WHERE x < 10000000
        )
        SELECT SUM(x) FROM counter
    """)
    assert result["error_code"] == "TOOL_TIMEOUT"
