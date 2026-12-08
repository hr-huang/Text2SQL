"""Bounded counters and redacted events for one workflow invocation."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import os
from time import monotonic

from app.core.errors import ServiceError

_current_scope: ContextVar["TaskScope | None"] = ContextVar("task_scope", default=None)
_current_node: ContextVar[str | None] = ContextVar("task_node", default=None)


@dataclass
class TaskScope:
    task_id: str
    trace_id: str
    sink: Callable[[str, dict], None] | None = None
    timeout: float = field(default_factory=lambda: float(os.getenv("TEXT2SQL_TASK_TIMEOUT", "300")))
    max_models: int = field(default_factory=lambda: int(os.getenv("TEXT2SQL_MAX_MODEL_CALLS", "48")))
    max_tools: int = field(default_factory=lambda: int(os.getenv("TEXT2SQL_MAX_TOOL_CALLS", "48")))
    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    prompt_chars: int = 0
    deadline: float = field(init=False)

    def __post_init__(self):
        self.deadline = monotonic() + self.timeout

    def remaining(self) -> float:
        left = self.deadline - monotonic()
        if left <= 0:
            raise ServiceError("BUDGET_EXCEEDED", "任务超过总耗时上限。")
        return left

    def emit(self, event: str, **details) -> None:
        if self.sink is not None:
            self.sink(event, {
                "task_id": self.task_id,
                "trace_id": self.trace_id,
                "node": _current_node.get(),
                **details,
            })

    def reserve_model(self, model: str, prompt_chars: int) -> None:
        self.remaining()
        if self.model_calls >= self.max_models:
            raise ServiceError("BUDGET_EXCEEDED", "任务超过模型调用次数上限。")
        self.model_calls += 1
        self.prompt_chars += prompt_chars
        self.emit("llm_started", model=model, prompt_chars=prompt_chars)

    def reserve_tool(self, tool: str, **summary) -> None:
        self.remaining()
        if self.tool_calls >= self.max_tools:
            raise ServiceError("BUDGET_EXCEEDED", "任务超过工具调用次数上限。")
        self.tool_calls += 1
        self.emit("tool_started", tool=tool, **summary)

    def stats(self) -> dict:
        return {
            "calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "prompt_chars": self.prompt_chars,
        }


@contextmanager
def use_scope(scope: TaskScope):
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)


@contextmanager
def use_node(node: str):
    token = _current_node.set(node)
    try:
        yield
    finally:
        _current_node.reset(token)


def current_scope() -> TaskScope | None:
    return _current_scope.get()


def time_left(maximum: float) -> float:
    scope = current_scope()
    return min(maximum, scope.remaining()) if scope else maximum


@contextmanager
def tool_span(tool: str, **summary):
    scope = current_scope()
    status: dict = {}
    start = monotonic()
    if scope:
        scope.reserve_tool(tool, **summary)
    try:
        yield status
    except Exception as exc:
        status["error_type"] = getattr(exc, "code", type(exc).__name__)
        raise
    finally:
        if scope:
            scope.emit("tool_finished", tool=tool, duration_ms=round((monotonic() - start) * 1000, 2),
                       **summary, **status)
