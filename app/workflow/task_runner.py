"""Own graph execution and checkpoint connections for one executor process."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
from time import time

from langgraph.checkpoint.sqlite import SqliteSaver

from app.core.errors import ServiceError
from app.core.run_scope import TaskScope, use_scope
from app.services.context_service import conversation_facts, context_budget, pack_latest
from app.services.datasources import DATA_DIR, get_datasource
from app.services.runtime_store import RuntimeStore
from app.workflow.graph import compile_graph
from app.workflow.state_helpers import create_initial_state

TRANSIENT_FAILURES = {"MODEL_UNAVAILABLE", "TOOL_TIMEOUT", "TOOL_UNAVAILABLE"}


def runtime_path() -> Path:
    return Path(os.getenv("TEXT2SQL_RUNTIME_DIR") or DATA_DIR / "runtime")


def task_timeout() -> float:
    return float(os.getenv("TEXT2SQL_TASK_TIMEOUT", "300"))


@contextmanager
def open_runner(runtime_dir: Path | None = None, *, graph_builder=compile_graph):
    directory = runtime_dir or runtime_path()
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "instance.db", timeout=0)) as guard:
        guard.execute("BEGIN EXCLUSIVE")
        store = RuntimeStore(directory / "runtime.db")
        store.interrupt_running_tasks()
        with SqliteSaver.from_conn_string(str(directory / "checkpoints.db")) as saver:
            saver.conn.execute("PRAGMA busy_timeout = 5000")
            saver.setup()
            yield TaskRunner(store, graph_builder(checkpointer=saver), saver.delete_thread)


class TaskRunner:
    def __init__(self, store: RuntimeStore, graph, delete_checkpoint):
        self.store = store
        self.graph = graph
        self.delete_checkpoint = delete_checkpoint

    def start(
        self, owner_token: str, datasource_id: str, question: str,
        session_id: str | None = None, idempotency_key: str | None = None,
    ) -> tuple[dict, bool]:
        get_datasource(datasource_id)
        return self.store.start_task(owner_token, datasource_id, question, session_id, idempotency_key)

    def run(self, task: dict, *, max_attempts: int = 1) -> dict:
        task_id = task["task_id"]
        scope = TaskScope(
            task_id, task["trace_id"], lambda event, data: self.store.record_event(task_id, event, data),
            timeout=task_timeout() - max(0, time() - (task["started_at"] or task["created_at"])),
            **self.store.usage(task_id),
        )
        config = {"configurable": {"thread_id": task_id}}
        with use_scope(scope):
            scope.emit("task_started", attempt=task["attempt"])
            try:
                scope.remaining()
                snapshot = self.graph.get_state(config) if task["attempt"] > 1 else None
                if snapshot and snapshot.created_at:
                    state = self.graph.invoke(None, config=config, durability="sync") if snapshot.next else snapshot.values
                else:
                    state = self._initial_state(task)
                    state = self.graph.invoke(state, config=config, durability="sync")
                scope.remaining()
                result = self._make_result(state, scope)
                error_code = state.get("execution_error_code")
                if error_code:
                    error = ServiceError(error_code, state.get("execution_error") or "查询未能完成。")
                    return self._finish_error(task, scope, max_attempts, error, result=result)
                return self.store.finish(task_id, result=result, facts=conversation_facts(state))
            except ServiceError as exc:
                return self._finish_error(task, scope, max_attempts, exc)
            except Exception as exc:
                if isinstance(exc, sqlite3.OperationalError) and task["execution_mode"] == "redis":
                    raise
                scope.emit("task_exception", error_type=type(exc).__name__)
                return self.store.finish(task_id, error=ServiceError("INTERNAL_ERROR", "任务未能完成。"))

    def _finish_error(self, task, scope, max_attempts, error, *, result=None):
        delay = None
        if error.code in TRANSIENT_FAILURES and task["attempt"] < max_attempts:
            try:
                if scope.remaining() > 1 and scope.model_calls < scope.max_models and scope.tool_calls < scope.max_tools:
                    delay = 1
            except ServiceError:
                pass
        if delay is not None and result is not None:
            # A completed graph recorded the transient error as an output.
            self.delete_checkpoint(task["task_id"])
        return self.store.finish(task["task_id"], result=result, error=error, retry_delay=delay)

    def _initial_state(self, task: dict) -> dict:
        state = create_initial_state("local", task["question"], task["datasource_id"], task["session_id"])
        history, _ = pack_latest(self.store.recent_facts(task["session_id"]), context_budget())
        return {**state, "task_id": task["task_id"], "trace_id": task["trace_id"],
                "original_question": task["question"], "conversation_context": history}

    @staticmethod
    def _make_result(state: dict, scope: TaskScope) -> dict:
        return {
            "answer": state.get("final_answer", ""),
            "sql": state.get("validated_sql"),
            "rows": state.get("execution_result", []),
            "truncated": state.get("execution_truncated", False),
            "confidence": state.get("confidence", 0.0),
            "trace_id": scope.trace_id,
            "warnings": state.get("warnings", []),
            "debug_trace": state.get("debug_trace", []),
            "usage": scope.stats(),
            "complexity": state.get("complexity"),
        }
