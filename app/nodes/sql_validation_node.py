from app.core.run_scope import time_left, tool_span
from app.schemas.state import Text2SQLState
from app.services.db_service import DBService


def sql_validation_node(state: Text2SQLState) -> dict:
    datasource_id = state["datasource_id"]
    with tool_span("sqlite.validate", datasource_id=datasource_id) as trace:
        result = DBService().validate_sql(datasource_id, state.get("generated_sql"), time_left(300))
        trace["error_type"] = result["error_code"]
    return {
        "validated_sql": result["normalized_sql"],
        "sql_validation_error": result["error"],
        "sql_validation_error_code": result["error_code"],
        "sql_validation_warnings": result["warnings"],
    }
