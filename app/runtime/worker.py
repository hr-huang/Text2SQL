"""Run one Redis consumer service with bounded intra-process task concurrency."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import logging
import os
from pathlib import Path
import signal
import sqlite3
from threading import Event
from time import monotonic, time
from uuid import uuid4

from dotenv import load_dotenv
from redis.exceptions import RedisError

from app.core.errors import ServiceError
from app.runtime.queue import RedisQueue, dispatch_pending
from app.workflow.graph import compile_graph
from app.workflow.task_runner import open_runner, task_timeout

LOGGER = logging.getLogger(__name__)


class Worker:
    def __init__(self, queue, runner, executor, *, concurrency: int, max_attempts: int, retention: int):
        self.queue = queue
        self.runner = runner
        self.store = runner.store
        self.executor = executor
        self.concurrency = concurrency
        self.max_attempts = max_attempts
        self.retention = retention
        self.consumer = f"worker-{uuid4().hex}"
        self.cursor = "0-0"
        self.inbox = deque()
        self.active: dict[str, tuple[Future, set[str]]] = {}
        self.acks: set[str] = set()
        self.next_reconcile = 0.0
        self.next_cleanup = 0.0
        self.needs_group = True

    def run(self, stop: Event) -> None:
        self.store.recover_queued_tasks(self.max_attempts, task_timeout())
        outage = None
        while not stop.is_set():
            try:
                self._step(stop)
            except RedisError as exc:
                # A successful read reply may have been lost. Revisit the PEL.
                self.cursor = "0-0"
                self.needs_group = True
                if outage != type(exc):
                    LOGGER.warning("Redis queue unavailable (%s); retrying", type(exc).__name__)
                outage = type(exc)
                stop.wait(0.5)
            except sqlite3.OperationalError as exc:
                if outage != type(exc):
                    LOGGER.warning("Runtime SQLite temporarily unavailable (%s); retrying", type(exc).__name__)
                outage = type(exc)
                stop.wait(0.5)
            else:
                outage = None

    def _step(self, stop: Event) -> None:
        self.collect_finished()
        if self.needs_group:
            self.queue.ensure_group()
            self.needs_group = False
        self.flush_acks()
        self._process_inbox()
        remaining = self.concurrency - len(self.active)
        if remaining and self.cursor is not None:
            cursor, messages = self.queue.reclaim(self.consumer, self.cursor, remaining)
            self.cursor = None if cursor == "0-0" else cursor
            self.inbox.extend(messages)
            self._process_inbox()
            if self.cursor is None:
                self.queue.remove_drained_consumers(self.consumer)
        self._reconcile()
        if self.cursor is None and len(self.active) < self.concurrency:
            self.inbox.extend(self.queue.read(self.consumer, self.concurrency - len(self.active)))
            self._process_inbox()
        else:
            stop.wait(0.05)

    def _process_inbox(self) -> None:
        while self.inbox:
            message_id, fields = self.inbox[0]
            self._deliver(message_id, fields.get("task_id"))
            self.inbox.popleft()

    def _deliver(self, message_id: str, task_id: str | None) -> None:
        if not task_id:
            self.acks.add(message_id)
            return
        if task_id in self.active:
            self.active[task_id][1].add(message_id)
            return
        try:
            task, claimed = self.store.claim_pending(task_id)
        except ServiceError as exc:
            if exc.code != "TASK_NOT_FOUND":
                raise
            self.acks.add(message_id)
            return
        if claimed:
            future = self.executor.submit(self.runner.run, task, max_attempts=self.max_attempts)
            self.active[task_id] = (future, {message_id})
        elif task["status"] != "RUNNING" or task["execution_mode"] != "redis":
            # A delayed retry can be delivered by an older message. SQLite will publish when due.
            self.acks.add(message_id)

    def collect_finished(self) -> None:
        for task_id, (future, messages) in list(self.active.items()):
            if not future.done():
                continue
            try:
                result = future.result()
            except Exception as exc:
                LOGGER.error("Task %s could not finish (%s)", task_id, type(exc).__name__)
                task = self.store.get_task(task_id)
                can_retry = (
                    isinstance(exc, sqlite3.OperationalError)
                    and task["attempt"] < self.max_attempts
                    and time() - (task["started_at"] or task["created_at"]) + 1 < task_timeout()
                )
                result = self.store.finish(
                    task_id, error=ServiceError("INTERNAL_ERROR", "任务未能完成。"),
                    retry_delay=1 if can_retry else None,
                )
            if result["status"] in {"PENDING", "SUCCEEDED", "FAILED"}:
                self.acks.update(messages)
                del self.active[task_id]

    def flush_acks(self) -> None:
        if self.acks:
            batch = list(self.acks)[:128]
            self.queue.ack(batch)
            self.acks.difference_update(batch)

    def _reconcile(self) -> None:
        now = monotonic()
        if now >= self.next_reconcile:
            self.next_reconcile = now + 0.5
            for task_id in self.store.pending_task_ids(limit=32):
                if not dispatch_pending(self.store, self.queue, task_id):
                    break
        if now >= self.next_cleanup:
            self.next_cleanup = now + 60
            for task_id in self.store.expired_task_ids(time() - self.retention):
                self.runner.delete_checkpoint(task_id)
                self.store.delete_expired_task(task_id)


def _positive_setting(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def run_worker(*, graph_builder=compile_graph, stop: Event | None = None) -> None:
    stop = stop if stop is not None else Event()
    concurrency = _positive_setting("TEXT2SQL_WORKER_CONCURRENCY", 2)
    max_attempts = _positive_setting("TEXT2SQL_WORKER_MAX_ATTEMPTS", 3)
    retention = _positive_setting("TEXT2SQL_TASK_RETENTION_SECONDS", 7 * 24 * 60 * 60)
    queue = RedisQueue.from_env()
    try:
        with open_runner(graph_builder=graph_builder) as runner:
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="text2sql") as executor:
                worker = Worker(queue, runner, executor, concurrency=concurrency,
                                max_attempts=max_attempts, retention=retention)
                worker.run(stop)
            try:
                worker.collect_finished()
                worker.flush_acks()
            except (RedisError, sqlite3.OperationalError):
                LOGGER.warning("Some deliveries will be recovered on next worker startup")
    finally:
        queue.close()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    logging.basicConfig(level=logging.INFO)
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run_worker(stop=stop)


if __name__ == "__main__":
    main()
