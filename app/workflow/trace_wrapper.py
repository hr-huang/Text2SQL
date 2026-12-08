"""Node events include timing and usage, with model responses kept out of Trace."""

from time import monotonic
from typing import Callable

from app.core.run_scope import current_scope, use_node
from app.schemas.state import Text2SQLState


def _output_summary(result: dict) -> dict:
    fields = (
        "complexity", "retrieval_mode", "schema_version", "review_reason", "repair_attempts",
        "sql_validation_error_code", "execution_error_code", "execution_truncated", "context_tokens",
    )
    summary = {field: result[field] for field in fields if result.get(field) is not None}
    if "candidate_tables" in result:
        summary["candidate_tables"] = [
            {"table_name": table["table_name"]} for table in result["candidate_tables"]
        ]
        summary["candidate_columns"] = [
            {"table_name": col["table_name"], "column_name": col["column_name"]}
            for col in result.get("candidate_columns", [])
        ]
    if "execution_result" in result:
        summary["row_count"] = len(result["execution_result"])
    return summary


def traced(node_name: str):
    def decorator(fn: Callable[[Text2SQLState], dict]):
        def wrapper(state: Text2SQLState) -> dict:
            scope = current_scope()
            before = scope.stats() if scope else {}
            start = monotonic()
            with use_node(node_name):
                if scope:
                    scope.remaining()
                    scope.emit("node_started")
                try:
                    result = fn(state)
                    if scope:
                        scope.remaining()
                except Exception as exc:
                    if scope:
                        scope.emit("node_finished", duration_ms=round((monotonic() - start) * 1000, 2),
                                   error_type=getattr(exc, "code", type(exc).__name__))
                    raise
                after = scope.stats() if scope else {}
                tokens = {key: after.get(key, 0) - before.get(key, 0) for key in
                          ("input_tokens", "output_tokens", "calls", "tool_calls")}
                summary = _output_summary(result)
                trace = {
                    "node": node_name,
                    "duration_ms": round((monotonic() - start) * 1000, 2),
                    "output": summary,
                    "token_usage": {
                        "prompt": tokens["input_tokens"], "completion": tokens["output_tokens"],
                        "total": tokens["input_tokens"] + tokens["output_tokens"],
                    },
                }
                if scope:
                    scope.emit("node_finished", duration_ms=trace["duration_ms"], output=summary, **tokens)
                history = result.get("debug_trace", state.get("debug_trace", []))
                return {**result, "debug_trace": [*history, trace]}
        return wrapper
    return decorator
