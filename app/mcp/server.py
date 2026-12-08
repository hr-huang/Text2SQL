"""Run with python -m app.mcp.server. Stdio is reserved for MCP messages."""

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, StrictInt, StrictStr

from app.core.errors import ServiceError
from app.services.datasources import load_catalog
from app.services.db_service import DBService
from app.services.sql_service import MAX_ROWS, MAX_SQL_BYTES

server = FastMCP("text2sql-readonly", log_level="ERROR")
DataSourceID = Annotated[StrictStr, Field(min_length=1, max_length=64)]
TableName = Annotated[StrictStr, Field(min_length=1, max_length=128)]


class SchemaResult(BaseModel):
    success: bool
    tables: list[dict[str, Any]] = Field(default_factory=list)
    relationships: list[dict[str, Any]] = Field(default_factory=list)
    schema_version: str | None = None
    error_code: str | None = None
    error: str | None = None


class SQLResult(BaseModel):
    success: bool
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    validated_sql: str | None = None
    error_code: str | None = None
    error: str | None = None


@server.tool()
def get_schema(
    datasource_id: DataSourceID,
    table_names: Annotated[list[TableName] | None, Field(max_length=32)] = None,
) -> SchemaResult:
    """Return schema metadata for authorized tables in the selected business datasource."""
    try:
        catalog = load_catalog(datasource_id)
    except ServiceError as exc:
        return SchemaResult(success=False, error_code=exc.code, error=str(exc))
    requested = {name.casefold() for name in table_names} if table_names else set(catalog.allowed_columns)
    if not requested <= catalog.allowed_columns.keys():
        return SchemaResult(success=False, error_code="FORBIDDEN_SQL", error="请求的表不在授权范围内。")
    tables = [
        {
            "table_name": table["table_name"],
            "primary_key": table.get("primary_key"),
            "columns": [
                {"column_name": col["column_name"], "type": col.get("type", "")}
                for col in table["columns"]
            ],
        }
        for table in catalog.data["tables"] if table["table_name"].casefold() in requested
    ]
    relationships = [
        rel for rel in catalog.data.get("relationships", [])
        if {rel["left_table"].casefold(), rel["right_table"].casefold()} <= requested
    ]
    return SchemaResult(success=True, tables=tables, relationships=relationships, schema_version=catalog.version)


@server.tool()
def execute_readonly_sql(
    datasource_id: DataSourceID,
    sql: Annotated[StrictStr, Field(min_length=1, max_length=MAX_SQL_BYTES)],
    max_rows: Annotated[StrictInt, Field(ge=1, le=MAX_ROWS)] = MAX_ROWS,
) -> SQLResult:
    """Run an allowed SQLite SELECT using the same policy as the HTTP workflow."""
    return SQLResult.model_validate(DBService().execute_readonly_sql(datasource_id, sql, max_rows))


if __name__ == "__main__":
    server.run(transport="stdio")
