"""Exercise SSE disconnect and running tasks over real HTTP using a Redis 7+ test DB."""

import json
import os
from secrets import token_urlsafe
import socket
import subprocess
import sys
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

from app.main import app
from app.runtime.queue import RedisQueue


def _events(lines):
    for line in lines:
        if line.startswith("data:"):
            yield json.loads(line[5:])


def test_queue_failure_returns_accepted_and_preserves_idempotency(monkeypatch, tmp_path):
    def unavailable(queue, task_id):
        raise ConnectionError("internal connection details must remain private")

    monkeypatch.setenv("TEXT2SQL_TASK_MODE", "redis")
    monkeypatch.setenv("TEXT2SQL_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(RedisQueue, "put", unavailable)
    with TestClient(app) as client:
        question = {"question": "查订单", "idempotency_key": "same-request"}
        reply = client.post("/api/tasks", json=question)
        assert reply.status_code == 202, reply.text
        submitted = reply.json()
        assert submitted["status"] == "PENDING"
        assert submitted["dispatch_error"]["code"] == "QUEUE_UNAVAILABLE"
        assert "internal connection details" not in reply.text
        assert client.get(f"/api/tasks/{submitted['task_id']}").json() == submitted

        replay = {**question, "session_id": submitted["session_id"]}
        assert client.post("/api/tasks", json=replay).json()["task_id"] == submitted["task_id"]
        conflict = client.post("/api/tasks", json={**replay, "question": "查销量"})
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.fixture
def live_api(tmp_path):
    redis_url = os.getenv("TEXT2SQL_HTTP_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("set TEXT2SQL_HTTP_TEST_REDIS_URL to an isolated Redis 7+ database")
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    env = {
        **os.environ,
        "PYTHON_DOTENV_DISABLED": "1",
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "TEXT2SQL_TASK_MODE": "redis",
        "TEXT2SQL_RUNTIME_DIR": str(tmp_path / "runtime"),
        "TEXT2SQL_REDIS_URL": redis_url,
        "TEXT2SQL_TASK_TIMEOUT": "45",
    }
    pause_file = tmp_path / "pause"
    pause_file.touch()
    workers = []
    url = f"http://127.0.0.1:{port}"
    try:
        workers.append(subprocess.Popen([sys.executable, "-m", "app.main"], env=env))
        workers.append(subprocess.Popen([
            sys.executable, "-m", "tests.redis_http_worker", "--pause-file", str(pause_file),
        ], env=env))
        with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
            deadline = monotonic() + 25
            while monotonic() < deadline:
                assert all(worker.poll() is None for worker in workers)
                try:
                    if client.get("/health", timeout=1).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                sleep(0.05)
            else:
                pytest.fail("local HTTP server did not start")
            yield client, pause_file
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.terminate()
        for worker in workers:
            worker.wait(timeout=10)


def test_submitting_and_disconnecting_does_not_stop_worker(live_api):
    client, pause_file = live_api
    submitted = client.post("/api/tasks", json={"question": "查订单"})
    assert submitted.status_code == 202, submitted.text
    task = submitted.json()
    assert task["status"] in {"PENDING", "RUNNING"}
    url = f"/api/tasks/{task['task_id']}"
    assert client.get(url, headers={"Cookie": "text2sql_owner=" + token_urlsafe(32)}).status_code == 404
    assert client.get(url + "/events", headers={"Last-Event-ID": "1e2"}).status_code == 422

    prefix = []
    with client.stream("GET", url + "/events") as response:
        assert response.status_code == 200
        for event in _events(response.iter_lines()):
            prefix.append(event)
            if event["type"] == "node_started":
                break
    assert prefix[-1]["type"] == "node_started"
    assert client.get(url).json()["status"] == "RUNNING"
    assert client.post("/api/tasks", json={"question": "冲突", "session_id": task["session_id"]}).status_code == 409

    pause_file.unlink()
    deadline = monotonic() + 10
    while monotonic() < deadline:
        finished = client.get(url).json()
        if finished["status"] == "SUCCEEDED":
            break
        assert finished["status"] in {"PENDING", "RUNNING"}, finished
        sleep(0.05)
    else:
        pytest.fail("worker did not finish after the subscriber disconnected")
    assert finished["result"]["answer"] == "测试查询已完成"

    cursor = str(prefix[-1]["event_id"])
    replay = client.get(url + "/events", headers={"Last-Event-ID": cursor})
    tail = list(_events(replay.iter_lines()))
    assert all(item["event_id"] > int(cursor) for item in tail)
    assert [item["type"] for item in tail][-2:] == ["node_finished", "task_succeeded"]
    assert replay.text == client.get(url + "/events", params={"after": cursor}).text
    assert prefix + tail == list(_events(client.get(url + "/events").iter_lines()))

    legacy = {"question": "继续查询", "session_id": task["session_id"]}
    synchronous = client.post("/api/text2sql", json=legacy)
    assert synchronous.status_code == 200, synchronous.text
    assert synchronous.json()["answer"] == "测试查询已完成"
    streamed = client.post("/api/text2sql/stream", json=legacy)
    legacy_events = list(_events(streamed.iter_lines()))
    assert legacy_events[0]["type"] == "start"
    assert legacy_events[-1]["type"] == "done"
