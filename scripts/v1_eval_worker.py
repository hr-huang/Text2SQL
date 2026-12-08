"""Run the original Graph in a separate interpreter for apples-to-apples scoring."""

from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import sys


def main() -> None:
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    with redirect_stdout(sys.stderr):
        from app.services.llm_service import LLMService
        from app.services.schema_service import SchemaService
        from app.workflow.graph import compile_graph
        from app.workflow.state_helpers import create_initial_state

        original_init = LLMService.__init__

        def configure_provider(self):
            original_init(self)
            thinking = os.getenv("LLM_THINKING", "disabled")
            if "deepseek" in self.model.lower() and thinking in {"enabled", "disabled"}:
                self.extra_body["thinking"] = {"type": thinking}

        LLMService.__init__ = configure_provider
        if len(sys.argv) > 2 and sys.argv[2] == "warm":
            SchemaService()
        graph = compile_graph()

    print('{"ready": true}', flush=True)
    for line in sys.stdin:
        args = json.loads(line)
        try:
            with redirect_stdout(sys.stderr):
                LLMService.reset_stats()
                result = graph.invoke(create_initial_state(
                    "eval", args["question"], "ecommerce_db",
                    force_decompose=args.get("force_decompose", False),
                ))
            result["_legacy_usage"] = LLMService.get_stats()
            # Keep the V1 metrics and catalog identities while dropping raw node outputs.
            for event in result.get("debug_trace", []):
                output = event.get("output") or {}
                event["output"] = {
                    "candidate_tables": [
                        {"table_name": table["table_name"]} for table in output.get("candidate_tables", [])
                    ],
                    "candidate_columns": [
                        {"table_name": col["table_name"], "column_name": col["column_name"]}
                        for col in output.get("candidate_columns", [])
                    ],
                }
                event.pop("tool_calls", None)
                if event.get("error"):
                    event["error"] = "NODE_ERROR"
            result = {key: result[key] for key in (
                "validated_sql", "generated_sql", "execution_result", "debug_trace",
                "complexity", "sub_results", "_legacy_usage", "execution_error", "sql_validation_error",
            ) if key in result}
            print(json.dumps({"result": result}, ensure_ascii=False, default=str), flush=True)
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__, "status": getattr(exc, "status_code", None)}), flush=True)


if __name__ == "__main__":
    main()
