"""Run the Redis worker with a deterministic Graph for HTTP and Locust checks."""

import argparse
from pathlib import Path
from time import sleep

from langgraph.graph import END, START, StateGraph

from app.core.run_scope import current_scope
from app.runtime.worker import run_worker
from app.schemas.state import Text2SQLState
from app.workflow.trace_wrapper import traced


def build_graph(pause_file: Path | None, delay: float):
    def compile_with_checkpoint(checkpointer):
        @traced("answer")
        def answer(state):
            sleep(delay)
            while pause_file is not None and pause_file.exists():
                current_scope().remaining()
                sleep(0.02)
            return {"final_answer": "测试查询已完成", "confidence": 1.0}

        graph = StateGraph(Text2SQLState)
        graph.add_node("answer", answer)
        graph.add_edge(START, "answer")
        graph.add_edge("answer", END)
        return graph.compile(checkpointer=checkpointer)

    return compile_with_checkpoint


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=0.20)
    parser.add_argument("--pause-file", type=Path)
    args = parser.parse_args()
    run_worker(graph_builder=build_graph(args.pause_file, args.delay))
