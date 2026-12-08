"""Subprocess fixture that pauses after an earlier LangGraph node is committed."""

from pathlib import Path
import sys
from time import sleep

from langgraph.graph import END, START, StateGraph

from app.schemas.state import Text2SQLState
from app.workflow.task_runner import open_runner


def checkpoint_graph(root: Path, *, pause: bool):
    def build(checkpointer):
        def prepare(state):
            calls = root / "prepare_calls"
            with calls.open("a", encoding="utf-8") as handle:
                handle.write("prepare\n")
            return {"metrics": ["销量"]}

        def finish(state):
            if pause:
                (root / "entered_finish").touch()
                sleep(60)
            assert state["metrics"] == ["销量"]
            return {"final_answer": "已从持久化进度恢复", "confidence": 1}

        builder = StateGraph(Text2SQLState)
        builder.add_node("prepare", prepare)
        builder.add_node("finish", finish)
        builder.add_edge(START, "prepare")
        builder.add_edge("prepare", "finish")
        builder.add_edge("finish", END)
        return builder.compile(checkpointer=checkpointer)

    return build


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    with open_runner(folder, graph_builder=checkpoint_graph(folder, pause=True)) as runner:
        task, _ = runner.start("owner", "ecommerce_db", "测试恢复")
        (folder / "task_id").write_text(task["task_id"], encoding="utf-8")
        runner.run(task)
