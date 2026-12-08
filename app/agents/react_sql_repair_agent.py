"""ReAct SQL Repair Agent — 基于 OpenAI Function Calling 的工具调度"""
from contextlib import ExitStack
from typing import Any

from app.prompts.sql_repair_prompt import (
    SQL_REPAIR_SYSTEM_PROMPT,
    build_sql_repair_user_prompt,
)
from app.services.llm_service import LLMService
from app.mcp.client import connect_tools
from app.services.db_service import REPAIRABLE_SQL_ERRORS


# ── Function Calling 工具定义 ──
REPAIR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "schema_lookup",
            "description": "查询指定数据源中某张表的完整字段结构（字段名、类型、样本值）",
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {
                        "type": "string",
                        "description": "要查询的表名",
                    }
                },
                "required": ["table_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rewrite_sql",
            "description": "根据错误信息和观察结果，改写当前 SQL，修正错误",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "修正后的 SELECT 查询语句",
                    }
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "执行当前 SQL，校验通过后运行并返回结果。调用此函数前应先确保 SQL 已修正",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "give_up",
            "description": "判断当前错误无法修复，放弃修复。仅在多次尝试失败后使用",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "放弃修复的原因",
                    }
                },
                "required": ["reason"],
            },
        },
    },
]


class ReactSQLRepairAgent:
    """Run a single bounded repair loop with schema and query tools over MCP."""

    def __init__(self, max_execute_attempts: int = 3, max_total_calls: int = 10):
        self.llm = LLMService()
        self.max_execute_attempts = min(max_execute_attempts, 3)
        self.max_total_calls = max_total_calls

    def run(
        self,
        question: str,
        datasource_id: str,
        failed_sql: str,
        error_message: str,
        candidate_tables: list[dict[str, Any]],
        candidate_columns: list[dict[str, Any]],
    ) -> dict[str, Any]:
        current_sql = failed_sql
        last_error = error_message
        execute_attempts = 0
        observations: list[dict[str, Any]] = []
        outcome = {
            "success": False, "sql": None, "rows": [], "truncated": False,
            "error_code": "INVALID_SQL", "error": last_error, "repair_attempts": 0,
        }
        with ExitStack() as stack:
            client = None
            for _ in range(self.max_total_calls):
                decision = self.llm.generate_with_tools(
                    system_prompt=SQL_REPAIR_SYSTEM_PROMPT,
                    user_prompt=build_sql_repair_user_prompt(
                        question=question, datasource_id=datasource_id,
                        current_sql=current_sql, last_error=last_error,
                        candidate_tables=candidate_tables, candidate_columns=candidate_columns,
                        observations=observations, execute_attempts=execute_attempts,
                    ),
                    tools=REPAIR_TOOLS,
                )
                name = decision.get("tool_name")
                args = decision.get("arguments", {})
                if name == "give_up":
                    return {**outcome, "error": "无法修复这条 SQL。", "repair_attempts": execute_attempts}
                if name == "rewrite_sql" and isinstance(args.get("sql"), str) and args["sql"].strip():
                    current_sql = args["sql"]
                    observations.append({"tool": name, "result": "已更新待验证 SQL"})
                    continue
                if name not in {"schema_lookup", "execute_sql"}:
                    last_error = "工具名或参数无效，请选择已提供的工具。"
                    continue
                if name == "schema_lookup" and not isinstance(args.get("table_name"), str):
                    last_error = "schema_lookup 需要字符串 table_name。"
                    continue
                if name == "execute_sql" and not current_sql.strip():
                    last_error = "请先用 rewrite_sql 生成有效查询。"
                    continue
                if client is None:
                    client = stack.enter_context(connect_tools())
                if name == "schema_lookup":
                    result = client.call("get_schema", {
                        "datasource_id": datasource_id, "table_names": [args["table_name"]],
                    })
                    # A nonexistent schema hint may be a typo; it never grants access.
                    if result.get("error_code") not in {None, "FORBIDDEN_SQL", "INVALID_ARGUMENT"}:
                        return {**outcome, "error": result["error"], "error_code": result["error_code"],
                                "repair_attempts": execute_attempts}
                    observations.append({
                        "tool": name, "result": result.get("tables") or result.get("error"),
                    })
                    continue
                result = client.call("execute_readonly_sql", {
                    "datasource_id": datasource_id, "sql": current_sql, "max_rows": 500,
                })
                execute_attempts += 1
                if result["success"]:
                    return {
                        "success": True, "sql": result["validated_sql"], "rows": result["rows"],
                        "truncated": result["truncated"], "error": None, "error_code": None,
                        "repair_attempts": execute_attempts,
                    }
                last_error = result.get("error") or "此 SQL 无法执行。"
                error_code = result.get("error_code") or "INVALID_SQL"
                observations.append({"tool": name, "error": last_error, "error_code": error_code})
                if error_code not in REPAIRABLE_SQL_ERRORS or execute_attempts >= self.max_execute_attempts:
                    return {**outcome, "error": last_error, "error_code": error_code,
                            "repair_attempts": execute_attempts}
        return {**outcome, "error": "SQL 修复预算已耗尽。", "error_code": "BUDGET_EXCEEDED",
                "repair_attempts": execute_attempts}
