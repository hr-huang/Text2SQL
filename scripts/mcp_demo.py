"""Run an independent MCP client against the local demo database."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mcp.client import connect_tools


def main() -> None:
    with connect_tools() as client:
        schema = client.call("get_schema", {"datasource_id": "ecommerce_db", "table_names": ["orders"]})
        result = client.call("execute_readonly_sql", {
            "datasource_id": "ecommerce_db", "sql": "SELECT COUNT(*) AS orders FROM orders",
        })
        if not schema["success"] or not result["success"]:
            raise SystemExit(schema.get("error") or result.get("error"))
        print("Tools", ", ".join(sorted(client.tools)))
        print("Schema", schema["schema_version"])
        print("Query", result["rows"])


if __name__ == "__main__":
    main()
