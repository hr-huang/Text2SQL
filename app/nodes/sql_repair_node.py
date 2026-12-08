from app.agents.react_sql_repair_agent import ReactSQLRepairAgent
from app.schemas.state import Text2SQLState


def sql_repair_node(state: Text2SQLState) -> dict:
    result = ReactSQLRepairAgent().run(
        question=state["question"],
        datasource_id=state["datasource_id"],
        failed_sql=state.get("generated_sql") or state.get("validated_sql") or "",
        error_message=state.get("execution_error") or state.get("sql_validation_error") or "SQL 无法执行",
        candidate_tables=state.get("candidate_tables", []),
        candidate_columns=state.get("candidate_columns", []),
    )
    return {
        "repair_attempts": result["repair_attempts"],
        "validated_sql": result["sql"] if result["success"] else None,
        "execution_result": result["rows"],
        "execution_truncated": result["truncated"],
        "execution_error": result["error"],
        "execution_error_code": result["error_code"],
        "sql_validation_error": None if result["success"] else state.get("sql_validation_error"),
        "sql_validation_error_code": None if result["success"] else state.get("sql_validation_error_code"),
    }
