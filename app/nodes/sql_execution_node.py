from app.core.run_scope import time_left, tool_span
from app.schemas.state import Text2SQLState
from app.services.db_service import DBService


def sql_execution_node(state: Text2SQLState) -> dict:
    datasource_id = state["datasource_id"]
    sql = state.get("generated_sql") or state.get("validated_sql") or ""
    with tool_span("sqlite.execute", datasource_id=datasource_id) as trace:
        result = DBService().execute_readonly_sql(datasource_id, sql, timeout=time_left(300))
        trace.update(error_type=result["error_code"], row_count=result["row_count"])
    return {
        "validated_sql": result["validated_sql"],
        "execution_result": result["rows"],
        "execution_error": result["error"],
        "execution_error_code": result["error_code"],
        "execution_truncated": result["truncated"],
    }
