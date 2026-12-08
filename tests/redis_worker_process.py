"""Subprocess worker fixture with a deterministic checkpointed graph."""

from pathlib import Path
import sys
from time import monotonic, sleep

from langgraph.graph import END, START, StateGraph

from app.core.errors import ServiceError
from app.runtime.worker import run_worker
from app.schemas.state import Text2SQLState


def fixture_graph(root: Path, mode: str):
    def build(checkpointer):
        def prepare(state):
            with (root / "prepare_calls").open("a", encoding="utf-8") as handle:
                handle.write(f"{state['task_id']}\n")
            return {"metrics": ["销量"]}

        def finish(state):
            task_id = state["task_id"]
            attempts = root / f"attempts-{task_id}"
            with attempts.open("a", encoding="utf-8") as handle:
                handle.write("finish\n")
            if mode == "hold":
                (root / f"entered-{task_id}").touch()
                deadline = monotonic() + 45
                while not (root / f"release-{task_id}").exists() and monotonic() < deadline:
                    sleep(0.05)
            if state["original_question"] == "fail" or (
                state["original_question"] == "retry" and len(attempts.read_text().splitlines()) == 1
            ):
                raise ServiceError("MODEL_UNAVAILABLE", "测试中的暂时错误。")
            assert state["metrics"] == ["销量"]
            return {"final_answer": "已完成", "confidence": 1}

        builder = StateGraph(Text2SQLState)
        builder.add_node("prepare", prepare)
        builder.add_node("finish", finish)
        builder.add_edge(START, "prepare")
        builder.add_edge("prepare", "finish")
        builder.add_edge("finish", END)
        return builder.compile(checkpointer=checkpointer)

    return build


if __name__ == "__main__":
    run_worker(graph_builder=fixture_graph(Path(sys.argv[1]), sys.argv[2]))
