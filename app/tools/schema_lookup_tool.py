from typing import Any

from app.core.run_scope import tool_span
from app.services.datasources import load_catalog


class SchemaLookupTool:
    """Direct, catalog-only adapter retained for semantic review."""

    name = "schema_lookup"
    description = "查询指定数据源中某张表的字段结构"

    def run(self, datasource_id: str, table_name: str) -> dict[str, Any]:
        with tool_span("schema.lookup", datasource_id=datasource_id) as trace:
            catalog = load_catalog(datasource_id)
            for table in catalog.data["tables"]:
                if isinstance(table_name, str) and table["table_name"].casefold() == table_name.casefold():
                    return table
            trace["error_type"] = "FORBIDDEN_SQL"
            return {"error": "请求的表不在授权范围内。", "columns": []}
