from typing import Any

from app.services.db_service import DBService


class ExecuteSQLTool:
    """Local adapter used by offline tests and earlier integrations."""

    name = "execute_sql"
    description = "校验并执行只读 SQL"

    def run(
        self,
        datasource_id: str,
        sql: str,
        candidate_tables: list[dict[str, Any]] | None = None,
        candidate_columns: list[dict[str, Any]] | None = None,
        max_rows: int = 500,
    ) -> dict[str, Any]:
        return DBService().execute_readonly_sql(datasource_id, sql, max_rows)
