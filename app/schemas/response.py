from typing import Any

from pydantic import BaseModel, Field


class Text2SQLResponse(BaseModel):
    answer: str
    sql: str | None = None
    rows: list[dict[str, Any]] = Field(default_factory=list)
    confidence: float = 0.0
    trace_id: str
    warnings: list[str] = Field(default_factory=list)
    debug_trace: list[dict[str, Any]] = Field(default_factory=list)
    task_id: str
    session_id: str
    status: str
    truncated: bool = False
    usage: dict[str, int] = Field(default_factory=dict)
