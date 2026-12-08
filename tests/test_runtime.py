from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import sys
from time import monotonic, sleep

from fastapi.testclient import TestClient
import pytest

from app.core.errors import ServiceError
from app.main import app
from app.prompts.answer_prompt import ANSWER_SYSTEM_PROMPT
from app.prompts.classify_prompt import CLASSIFY_SYSTEM_PROMPT
from app.prompts.intent_prompt import INTENT_SYSTEM_PROMPT
from app.prompts.semantic_parse_prompt import SEMANTIC_PARSE_SYSTEM_PROMPT
from app.prompts.sql_generation_prompt import SQL_GENERATION_SYSTEM_PROMPT
from app.services.context_service import compact_json, pack_latest, preview_rows
from app.services.llm_service import LLMService
from app.services.runtime_store import RuntimeStore
from app.workflow.task_runner import open_runner
from tests.checkpoint_process import checkpoint_graph

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fake_llm(monkeypatch, tmp_path):
    calls = []
    rng = {"start": "2025-01-01", "end_exclusive": "2026-01-01"}

    def generate(self, system_prompt, user_prompt):
        calls.append(system_prompt)
        if system_prompt == INTENT_SYSTEM_PROMPT:
            return {"is_data_question": True}
        if system_prompt == CLASSIFY_SYSTEM_PROMPT:
            return {"complexity": "simple"}
        if system_prompt == SEMANTIC_PARSE_SYSTEM_PROMPT:
            return {"metrics": ["订单数"], "time_range": rng}
        if system_prompt == SQL_GENERATION_SYSTEM_PROMPT:
            assert "2025" in user_prompt
            if "试用修复" in user_prompt:
                return {"sql": "SELECT bad_column FROM orders"}
            return {"sql": "SELECT COUNT(*) AS orders FROM orders WHERE order_date LIKE '2025-%'"}
        if system_prompt == ANSWER_SYSTEM_PROMPT:
            return {"answer": "查询已完成", "confidence": 1}
        context = json.loads(user_prompt)
        assert context["recent_facts"][-1]["time_range"] == rng
        assert "2025-01-01" in context["recent_facts"][-1]["sql"] or "2025-%" in context["recent_facts"][-1]["sql"]
        return {"question": "2025年各月订单数量是多少？"}

    def choose_tool(self, **kwargs):
        if "schema_lookup" not in self._fixture_tools:
            self._fixture_tools.append("schema_lookup")
            return {"tool_name": "schema_lookup", "arguments": {"table_name": "orders"}}
        if "rewrite_sql" not in self._fixture_tools:
            self._fixture_tools.append("rewrite_sql")
            return {"tool_name": "rewrite_sql", "arguments": {"sql": "SELECT COUNT(*) AS n FROM orders"}}
        return {"tool_name": "execute_sql", "arguments": {}}

    monkeypatch.setenv("TEXT2SQL_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("SILICONFLOW_API_KEY", raising=False)
    monkeypatch.setenv("TEXT2SQL_ROUTE_VARIANT", "optimized")
    monkeypatch.setattr(LLMService, "__init__", lambda instance: setattr(instance, "_fixture_tools", []))
    monkeypatch.setattr(LLMService, "generate_json", generate)
    monkeypatch.setattr(LLMService, "generate_with_tools", choose_tool)
    return calls


def test_real_api_persists_context_and_isolates_cookie_sessions(fake_llm):
    with TestClient(app) as client:
        first = client.post("/api/text2sql", json={"question": "2025年有多少笔订单？"}).json()
        second_response = client.post("/api/text2sql", json={
            "question": "那各月呢？", "session_id": first["session_id"],
        })
        assert second_response.status_code == 200, second_response.text
        second = second_response.json()
        assert second["session_id"] == first["session_id"]
        assert second["task_id"] != first["task_id"]
        assert second["rows"][0]["orders"] > 0
        assert any(t["node"] == "context" and t["output"]["context_tokens"] > 0 for t in second["debug_trace"])
        spoofed = {"Cookie": "text2sql_owner=" + token_urlsafe(32)}
        assert client.get(f"/api/tasks/{first['task_id']}", headers=spoofed).status_code == 404
        assert client.post("/api/text2sql", headers=spoofed, json={
            "question": "继续", "session_id": first["session_id"], "user_id": "local",
        }).status_code == 404


def test_sse_replays_persisted_events_and_repair_executes_over_mcp_once(fake_llm):
    with TestClient(app) as client:
        initial = client.post("/api/text2sql/stream", json={"question": "2025年试用修复"})
        events = [json.loads(line[5:]) for line in initial.text.splitlines() if line.startswith("data:")]
        assert events[-1]["type"] == "done", events[-1]
        assert events[-1]["result"]["rows"] == [{"n": 2000}]
        assert {item["tool"] for item in events if item["type"] == "tool"} >= {
            "mcp.get_schema", "mcp.execute_readonly_sql",
        }
        assert sum(item.get("tool") == "mcp.execute_readonly_sql" for item in events) == 1
        assert all(item.get("tool") != "sqlite.execute" for item in events)
        task_id = events[0]["task_id"]
        url = f"/api/tasks/{task_id}/events"
        replay = client.get(url).text
        ids = [int(line[3:]) for line in replay.splitlines() if line.startswith("id:")]
        assert ids == sorted(set(ids))
        after = client.get(url, headers={"Last-Event-ID": str(ids[-2])})
        assert [int(line[3:]) for line in after.text.splitlines() if line.startswith("id:")] == ids[-1:]


def test_error_stream_has_one_terminal_and_no_success(monkeypatch, tmp_path):
    monkeypatch.setenv("TEXT2SQL_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_V4_FLASH_KEY", "your_api_key_here")
    with TestClient(app) as client:
        reply = client.post("/api/text2sql/stream", json={"question": "查订单数量"})
        events = [json.loads(line[5:]) for line in reply.text.splitlines() if line.startswith("data:")]
        terminal = [e for e in events if e["type"] in ("done", "error")]
        assert len(terminal) == 1 and terminal[0]["type"] == "error"
        assert terminal[0]["error"]["code"] == "MODEL_NOT_CONFIGURED"


def test_one_active_task_per_session_and_atomic_idempotency(tmp_path):
    store = RuntimeStore(tmp_path / "state.db")
    first, _ = store.start_task("owner", "ecommerce_db", "第一轮")
    store.finish(first["task_id"], result={"answer": "完成"})
    session = first["session_id"]
    with ThreadPoolExecutor(2) as pool:
        replays = list(pool.map(
            lambda _: store.start_task("owner", "ecommerce_db", "第二轮", session, "same"),
            range(2),
        ))
    assert len({task["task_id"] for task, _ in replays}) == 1
    assert sorted(created for _, created in replays) == [False, True]
    with pytest.raises(ServiceError) as error:
        store.start_task("owner", "ecommerce_db", "第三轮", session, "new")
    assert error.value.code == "SESSION_BUSY"


def test_long_history_and_row_preview_remain_bounded():
    oversized = {"value": "界" * 2000}
    retained, measured = pack_latest([oversized, {"question": "最近一轮"}], 256)
    assert retained == [{"question": "最近一轮"}]
    assert measured == len(compact_json(retained).encode("utf-8"))
    preview = preview_rows([{"n": 1}, oversized], 256)
    assert preview["rows"] == [{"n": 1}] and preview["truncated"]
    assert len(compact_json(preview).encode("utf-8")) <= 256


def test_killed_process_resumes_only_unfinished_node_and_finalizes_once(tmp_path):
    child = subprocess.Popen(
        [sys.executable, "-m", "tests.checkpoint_process", str(tmp_path)],
        cwd=ROOT, env={**os.environ, "TEXT2SQL_TASK_TIMEOUT": "120"},
    )
    try:
        expires = monotonic() + 30
        while not (tmp_path / "entered_finish").exists() and monotonic() < expires:
            assert child.poll() is None
            sleep(0.05)
        assert (tmp_path / "entered_finish").exists()
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)

    task_id = (tmp_path / "task_id").read_text(encoding="utf-8")
    with open_runner(tmp_path, graph_builder=checkpoint_graph(tmp_path, pause=False)) as runner:
        interrupted = runner.store.get_task(task_id, "owner")
        assert interrupted["status"] == "INTERRUPTED"
        task, claimed = runner.store.resume(task_id, "owner")
        assert claimed and task["attempt"] == 2
        completed = runner.run(task)
        assert completed["status"] == "SUCCEEDED", completed
        assert completed["result"]["answer"] == "已从持久化进度恢复"
        assert (tmp_path / "prepare_calls").read_text(encoding="utf-8").splitlines() == ["prepare"]
        again, claimed = runner.store.resume(task_id, "owner")
        assert not claimed and again["status"] == "SUCCEEDED"
        with runner.store.connection() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE task_id = ? AND role = 'assistant'", (task_id,)
            ).fetchone()[0] == 1
