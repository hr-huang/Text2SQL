"""Best-effort dispatch to the single consumer group. SQLite owns task status."""

import os

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError
from redis.retry import Retry

from app.services.runtime_store import RuntimeStore

STREAM = "text2sql:tasks"
GROUP = "text2sql:worker"
REDIS_UNAVAILABLE = "REDIS_UNAVAILABLE"


def redis_mode() -> bool:
    mode = os.getenv("TEXT2SQL_TASK_MODE", "direct")
    if mode not in {"direct", "redis"}:
        raise ValueError("TEXT2SQL_TASK_MODE must be direct or redis")
    return mode == "redis"


class RedisQueue:
    def __init__(self, client: Redis):
        self.client = client

    @classmethod
    def from_env(cls):
        return cls(Redis.from_url(
            os.getenv("TEXT2SQL_REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.75,
            retry=Retry(NoBackoff(), 0),
        ))

    def close(self) -> None:
        self.client.close()

    def put(self, task_id: str) -> str:
        return self.client.xadd(STREAM, {"task_id": task_id})

    def contains(self, message_id: str, task_id: str) -> bool:
        rows = self.client.xrange(STREAM, min=message_id, max=message_id, count=1)
        return bool(rows and rows[0][1].get("task_id") == task_id)

    def ensure_group(self) -> None:
        try:
            self.client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if not str(exc).startswith("BUSYGROUP"):
                raise

    def read(self, consumer: str, count: int):
        rows = self.client.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=count, block=250)
        return rows[0][1] if rows else []

    def reclaim(self, consumer: str, cursor: str, count: int):
        next_cursor, rows, _deleted = self.client.xautoclaim(
            STREAM, GROUP, consumer, min_idle_time=0, start_id=cursor, count=count,
        )
        return next_cursor, rows

    def ack(self, message_ids: list[str]) -> None:
        # One consumer group owns this stream. Delete only the deliveries being acknowledged.
        with self.client.pipeline(transaction=True) as pipe:
            pipe.xack(STREAM, GROUP, *message_ids)
            pipe.xdel(STREAM, *message_ids)
            pipe.execute()

    def remove_drained_consumers(self, consumer: str) -> None:
        for entry in self.client.xinfo_consumers(STREAM, GROUP):
            if entry["name"] != consumer and entry["pending"] == 0:
                self.client.xgroup_delconsumer(STREAM, GROUP, entry["name"])


def dispatch_pending(store: RuntimeStore, queue: RedisQueue, task_id: str) -> bool:
    reservation = store.reserve_dispatch(task_id)
    if reservation is None:
        return True
    attempt, message_id = reservation
    error = None
    try:
        if message_id is None or not queue.contains(message_id, task_id):
            message_id = queue.put(task_id)
    except RedisError:
        error = REDIS_UNAVAILABLE
    store.finish_dispatch(task_id, attempt, message_id, error)
    return error is None


def submit_pending(store: RuntimeStore, queue: RedisQueue, task: dict) -> dict:
    if task["status"] != "PENDING":
        return task
    dispatch_pending(store, queue, task["task_id"])
    return store.get_task(task["task_id"])
