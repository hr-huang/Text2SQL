from pathlib import Path
import sys

from mcp import StdioServerParameters

from app.mcp.client import connect_tools

ROOT = Path(__file__).resolve().parents[1]


def test_real_stdio_lists_tools_and_queries_demo_database():
    with connect_tools() as client:
        assert client.tools == {"get_schema", "execute_readonly_sql"}
        schema = client.call("get_schema", {"datasource_id": "ecommerce_db", "table_names": ["orders"]})
        assert schema["success"] and len(schema["tables"]) == 1
        assert schema["schema_version"]
        assert "order_id" in {column["column_name"] for column in schema["tables"][0]["columns"]}
        query = client.call("execute_readonly_sql", {
            "datasource_id": "ecommerce_db", "sql": "SELECT COUNT(*) AS n FROM orders"
        })
        assert query["rows"] == [{"n": 2000}]
        rejected = client.call("execute_readonly_sql", {
            "datasource_id": "ecommerce_db", "sql": "DELETE FROM orders",
        })
        assert rejected["error_code"] == "FORBIDDEN_SQL"
        denied = client.call("get_schema", {"datasource_id": "unknown"})
        assert denied["error_code"] == "FORBIDDEN_DATASOURCE"
        invalid = client.call("execute_readonly_sql", {
            "datasource_id": "ecommerce_db", "sql": "SELECT 1", "max_rows": "5",
        })
        assert invalid["error_code"] == "INVALID_ARGUMENT"


def test_stdio_timeout_and_closed_server_are_distinct():
    from pytest import raises
    from app.core.errors import ServiceError

    def server(code):
        return StdioServerParameters(command=sys.executable, args=["-c", code], cwd=ROOT)

    with raises(ServiceError) as timed:
        with connect_tools(server("import time; time.sleep(5)"), timeout=0.2):
            pass
    assert timed.value.code == "TOOL_TIMEOUT"
    with raises(ServiceError) as closed:
        with connect_tools(server("raise SystemExit(0)"), timeout=3):
            pass
    assert closed.value.code == "TOOL_UNAVAILABLE"
