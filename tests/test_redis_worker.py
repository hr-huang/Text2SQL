"""Real Redis delivery and process/failure checks with a synthetic workflow."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from time import monotonic, sleep

import pytest
from redis.exceptions import ConnectionError, TimeoutError

from app.core.errors import ServiceError
from app.runtime.queue import GROUP, STREAM, RedisQueue, submit_pending
from app.services.runtime_store import RuntimeStore

ROOT = Path(__file__).resolve().parents[1]


def wait_for(check, *, timeout=20, process=None):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if process is not None:
            assert process.poll() is None, f"Worker exited early: {process.returncode}"
        result = check()
        if result:
            return result
        sleep(0.05)
    pytest.fail(f"Condition not met within {timeout} seconds")


class RedisServer:
    def __init__(self, command, data_dir, port, url, *, appendonly):
        self.command = [
            *command, "--port", str(port), "--bind", "127.0.0.1",
            "--dir", data_dir, "--save", "", "--appendonly", appendonly,
            "--appendfsync", "everysec", "--loglevel", "warning",
        ]
        self.url = url
        self.appendonly = appendonly
        self.process = None

    def start(self, queue):
        self.process = subprocess.Popen(self.command)

        def ping():
            try:
                return queue.client.ping()
            except (ConnectionError, TimeoutError):
                return False

        wait_for(ping, process=self.process)

    def stop(self, queue):
        if self.process is not None and self.process.poll() is None:
            try:
                queue.client.execute_command("SHUTDOWN", "NOSAVE")
            except ConnectionError:
                pass
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=8)


@pytest.fixture
def real_redis(tmp_path, monkeypatch, request):
    executable = os.getenv("TEXT2SQL_REDIS_TEST_SERVER") or shutil.which("redis-server")
    wsl_binary = os.getenv("TEXT2SQL_REDIS_TEST_WSL_BINARY")
    data_dir = str(tmp_path)
    if wsl_binary:
        command = ["wsl", "-d", "Ubuntu", "--", wsl_binary]
        data_dir = subprocess.check_output(
            ["wsl", "-d", "Ubuntu", "--", "wslpath", "-a", tmp_path.as_posix()], encoding="utf-8",
        ).strip()
    elif executable:
        command = [executable]
    else:
        pytest.skip("Set TEXT2SQL_REDIS_TEST_SERVER or TEXT2SQL_REDIS_TEST_WSL_BINARY to Redis 7+")
    if b"v=6." in subprocess.check_output([*command, "--version"]):
        pytest.skip("Redis 7+ is required for the recovery test")
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    url = f"redis://127.0.0.1:{port}/0"
    monkeypatch.setenv("TEXT2SQL_REDIS_URL", url)
    server = RedisServer(command, data_dir, port, url, appendonly=getattr(request, "param", "yes"))
    queue = RedisQueue.from_env()
    try:
        server.start(queue)
        yield server, queue
    finally:
        server.stop(queue)
        queue.close()


@contextmanager
def worker(directory, url, mode="normal"):
    env = {
        **os.environ, "TEXT2SQL_RUNTIME_DIR": str(directory), "TEXT2SQL_REDIS_URL": url,
        "TEXT2SQL_TASK_TIMEOUT": "120", "TEXT2SQL_WORKER_MAX_ATTEMPTS": "3",
        "TEXT2SQL_TASK_RETENTION_SECONDS": "604800", "PYTHON_DOTENV_DISABLED": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.redis_worker_process", str(directory), mode], cwd=ROOT, env=env,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


def new_task(store, question="查订单"):
    task, created = store.start_task("owner", "ecommerce_db", question, queued=True)
    assert created and task["status"] == "PENDING"
    return task


def settled(store, task):
    current = store.get_task(task["task_id"])
    return current if current["status"] in {"SUCCEEDED", "FAILED"} else None


def assert_finished_once(store, task):
    task_id = task["task_id"]
    assert len([evt for evt in store.events(task_id) if evt["type"] == "task_succeeded"]) == 1
    with store.connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE task_id = ? AND role = 'assistant'", (task_id,),
        ).fetchone()[0] == 1


def test_duplicate_waits_for_active_delivery_and_sessions_can_overlap(real_redis, tmp_path):
    server, queue = real_redis
    store = RuntimeStore(tmp_path / "runtime.db")
    first = new_task(store)
    first_id = first["task_id"]
    timer = monotonic()
    with worker(tmp_path, server.url, "hold") as proc:
        submit_pending(store, queue, first)
        wait_for((tmp_path / f"entered-{first_id}").exists, process=proc)
        for _ in range(3):
            queue.put(first_id)
        second = new_task(store)
        second_id = second["task_id"]
        submit_pending(store, queue, second)
        wait_for((tmp_path / f"entered-{second_id}").exists, process=proc)
        assert queue.client.xpending(STREAM, GROUP)["pending"] == 5
        for task_id in (first_id, second_id):
            assert store.get_task(task_id)["attempt"] == 1
            (tmp_path / f"release-{task_id}").touch()
        for task in (first, second):
            assert wait_for(lambda: settled(store, task), process=proc)["status"] == "SUCCEEDED"
            assert_finished_once(store, task)
        wait_for(lambda: queue.client.xpending(STREAM, GROUP)["pending"] == 0 and queue.client.xlen(STREAM) == 0)
    assert sorted((tmp_path / "prepare_calls").read_text().splitlines()) == sorted([first_id, second_id])
    print(f"duplicate delivery: 2/2 tasks finalized once in {monotonic() - timer:.2f}s")


def test_xadd_failure_keeps_pending_and_is_reconciled(real_redis, tmp_path, monkeypatch):
    server, queue = real_redis
    store = RuntimeStore(tmp_path / "runtime.db")
    task = new_task(store)
    # Keep the host and PEL live; apply an actual Redis-side XADD rejection to the API connection.
    queue.client.acl_setuser("reject_append", enabled=True, nopass=True, keys=["*"], commands=["+xrange"])
    monkeypatch.setenv("TEXT2SQL_REDIS_URL", server.url.replace("://", "://reject_append@"))
    api_queue = RedisQueue.from_env()
    try:
        accepted = submit_pending(store, api_queue, task)
    finally:
        api_queue.close()
    assert accepted["status"] == "PENDING" and accepted["dispatch_error"] == "REDIS_UNAVAILABLE"
    assert store.events(task["task_id"])[-1]["type"] == "task_dispatch_failed"
    timer = monotonic()
    with worker(tmp_path, server.url) as proc:
        final = wait_for(lambda: settled(store, task), process=proc)
        assert final["status"] == "SUCCEEDED" and final["attempt"] == 1
        assert_finished_once(store, task)
    print(f"XADD rejected: 1/1 task recovered in {monotonic() - timer:.2f}s")


def test_killed_worker_claims_pel_and_resumes_checkpoint(real_redis, tmp_path):
    server, queue = real_redis
    store = RuntimeStore(tmp_path / "runtime.db")
    task = new_task(store)
    task_id = task["task_id"]
    with worker(tmp_path, server.url, "hold") as first:
        submit_pending(store, queue, task)
        wait_for((tmp_path / f"entered-{task_id}").exists, process=first)
        assert store.get_task(task_id)["status"] == "RUNNING"
        assert queue.client.xpending(STREAM, GROUP)["pending"] == 1
    assert first.poll() is not None
    assert queue.client.xpending(STREAM, GROUP)["pending"] == 1
    timer = monotonic()
    with worker(tmp_path, server.url) as second:
        final = wait_for(lambda: settled(store, task), process=second)
        assert final["status"] == "SUCCEEDED" and final["attempt"] == 2
        assert_finished_once(store, task)
        assert (tmp_path / "prepare_calls").read_text().splitlines() == [task_id]
        wait_for(lambda: queue.client.xpending(STREAM, GROUP)["pending"] == 0)
    print(f"killed worker: 1/1 checkpointed task recovered in {monotonic() - timer:.2f}s")


@pytest.mark.parametrize("real_redis", ["yes", "no"], indirect=True, ids=["aof", "sqlite-rebuild"])
def test_redis_restart_recovers_dispatched_pending_task(real_redis, tmp_path):
    server, queue = real_redis
    store = RuntimeStore(tmp_path / "runtime.db")
    task = submit_pending(store, queue, new_task(store))
    assert task["dispatch_message_id"]
    server.stop(queue)
    timer = monotonic()
    server.start(queue)
    assert queue.client.xlen(STREAM) == (1 if server.appendonly == "yes" else 0)
    with worker(tmp_path, server.url) as proc:
        final = wait_for(lambda: settled(store, task), process=proc)
        assert final["status"] == "SUCCEEDED" and final["attempt"] == 1
        assert_finished_once(store, task)
    print(f"Redis restart (appendonly={server.appendonly}): 1/1 task recovered in {monotonic() - timer:.2f}s")


def test_transient_error_is_retried_and_exhaustion_is_terminal(real_redis, tmp_path):
    server, queue = real_redis
    store = RuntimeStore(tmp_path / "runtime.db")
    transient, persistent = new_task(store, "retry"), new_task(store, "fail")
    with worker(tmp_path, server.url) as proc:
        for task in (transient, persistent):
            submit_pending(store, queue, task)
        final = wait_for(lambda: settled(store, transient), process=proc)
        failed = wait_for(lambda: settled(store, persistent), process=proc)
        assert final["status"] == "SUCCEEDED" and final["attempt"] == 2
        assert failed["status"] == "FAILED" and failed["attempt"] == 3
        assert failed["error_code"] == "MODEL_UNAVAILABLE"
        assert_finished_once(store, transient)
        assert len([e for e in store.events(persistent["task_id"]) if e["type"] == "task_failed"]) == 1
        wait_for(lambda: queue.client.xpending(STREAM, GROUP)["pending"] == 0 and queue.client.xlen(STREAM) == 0)


def test_pending_task_migration_preserves_old_messages_and_blocks_second_claim(tmp_path):
    database = tmp_path / "runtime.db"
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, datasource_id TEXT NOT NULL, created_at REAL
            );
            INSERT INTO sessions VALUES ('legacy-session', 'legacy-owner-hash', 'ecommerce_db', 0);
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, trace_id TEXT UNIQUE, session_id TEXT REFERENCES sessions(session_id),
                question TEXT, status TEXT CHECK(status IN ('RUNNING','INTERRUPTED','SUCCEEDED','FAILED')),
                attempt INTEGER, result_json TEXT, error_code TEXT, error_message TEXT, idempotency_key TEXT,
                created_at REAL, updated_at REAL, UNIQUE(session_id, idempotency_key)
            );
            INSERT INTO tasks VALUES (
                'legacy-task', 'legacy-trace', 'legacy-session', 'legacy question', 'SUCCEEDED',
                1, '{"answer":"legacy answer"}', NULL, NULL, NULL, 0, 0
            );
            CREATE TABLE messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT REFERENCES sessions(session_id),
                task_id TEXT REFERENCES tasks(task_id), role TEXT, content TEXT, facts_json TEXT, created_at REAL,
                UNIQUE(task_id, role)
            );
            INSERT INTO messages VALUES (1, 'legacy-session', 'legacy-task', 'assistant', 'legacy answer', NULL, 0);
        """)
    store = RuntimeStore(database)
    assert store.get_task("legacy-task")["result"]["answer"] == "legacy answer"
    with store.connection() as conn:
        assert conn.execute("SELECT content FROM messages WHERE message_id = 1").fetchone()[0] == "legacy answer"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    initial, _ = store.start_task("owner", "ecommerce_db", "queued", idempotency_key="key", queued=True)
    session_id = initial["session_id"]
    assert store.start_task("owner", "ecommerce_db", "queued", session_id, "key", queued=True) == (initial, False)
    with pytest.raises(ServiceError) as error:
        store.start_task("owner", "ecommerce_db", "different", session_id, "key", queued=True)
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(ServiceError) as error:
        store.start_task("owner", "ecommerce_db", "second", session_id, "second", queued=True)
    assert error.value.code == "SESSION_BUSY"
    assert store.claim_pending(initial["task_id"])[1]
    assert not store.claim_pending(initial["task_id"])[1]
    store.interrupt_running_tasks()
    assert store.get_task(initial["task_id"])["status"] == "RUNNING"


def test_retention_cleans_terminal_events_messages_and_checkpoint(tmp_path):
    from app.runtime.worker import Worker
    from app.workflow.task_runner import open_runner
    from tests.redis_worker_process import fixture_graph

    with open_runner(tmp_path, graph_builder=fixture_graph(tmp_path, "normal")) as runner:
        store = runner.store
        queued = new_task(store)
        task, _ = store.claim_pending(queued["task_id"])
        terminal = runner.run(task)
        task_id = terminal["task_id"]
        assert terminal["status"] == "SUCCEEDED"
        with store.connection(write=True) as conn:
            conn.execute("UPDATE tasks SET updated_at = 0 WHERE task_id = ?", (task_id,))
        with closing(sqlite3.connect(tmp_path / "checkpoints.db")) as checkpoints:
            assert checkpoints.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (task_id,),
            ).fetchone()[0] > 0
            worker = Worker(None, runner, None, concurrency=2, max_attempts=3, retention=1)
            worker._reconcile()
            assert checkpoints.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (task_id,),
            ).fetchone()[0] == 0
        with pytest.raises(ServiceError) as error:
            store.get_task(task_id)
        assert error.value.code == "TASK_NOT_FOUND"
        with store.connection() as conn:
            for table in ("messages", "task_events"):
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE task_id = ?", (task_id,),
                ).fetchone()[0] == 0
