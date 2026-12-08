from app.schemas.state import Text2SQLState


def answer_non_data_node(state: Text2SQLState) -> dict:
    return {
        "final_answer": "我可以查询电商数据。请提供要分析的指标、对象或时间范围。",
        "confidence": 0.8,
    }


def answer_validation_failed_node(state: Text2SQLState) -> dict:
    return {
        "final_answer": f"查询未通过校验。{state.get('sql_validation_error') or ''}",
        "execution_result": [],
        "execution_error": state.get("sql_validation_error") or "SQL 无法通过校验。",
        "execution_error_code": state.get("sql_validation_error_code") or "INVALID_SQL",
    }


def answer_exec_failed_node(state: Text2SQLState) -> dict:
    return {
        "final_answer": f"查询执行失败。{state.get('execution_error') or ''}",
        "execution_result": [],
        "execution_error_code": state.get("execution_error_code") or "INVALID_SQL",
    }
