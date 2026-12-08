"""Short SQLite transactions for conversations, task status and replayable events."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4

from app.core.errors import ServiceError

TASK_TABLE = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    question TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'INTERRUPTED', 'SUCCEEDED', 'FAILED')),
    attempt INTEGER NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    idempotency_key TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'direct' CHECK (execution_mode IN ('direct', 'redis')),
    started_at REAL,
    run_after REAL NOT NULL DEFAULT 0,
    dispatch_attempt INTEGER NOT NULL DEFAULT 0,
    dispatch_after REAL NOT NULL DEFAULT 0,
    dispatch_message_id TEXT,
    dispatch_error TEXT,
    UNIQUE(session_id, idempotency_key)
)
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    datasource_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
{TASK_TABLE};
CREATE UNIQUE INDEX IF NOT EXISTS one_active_task_per_session ON tasks(session_id)
WHERE status IN ('PENDING', 'RUNNING', 'INTERRUPTED');
CREATE INDEX IF NOT EXISTS pending_dispatch ON tasks(dispatch_after, created_at)
WHERE status = 'PENDING';
CREATE INDEX IF NOT EXISTS terminal_retention ON tasks(updated_at)
WHERE execution_mode = 'redis' AND status IN ('SUCCEEDED', 'FAILED');
CREATE TABLE IF NOT EXISTS messages (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    facts_json TEXT,
    created_at REAL NOT NULL,
    UNIQUE(task_id, role)
);
CREATE INDEX IF NOT EXISTS recent_messages ON messages(session_id, message_id);
CREATE TABLE IF NOT EXISTS task_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS task_events_by_task ON task_events(task_id, event_id);
"""

TASK_QUERY = """SELECT tasks.*, sessions.datasource_id FROM tasks
JOIN sessions USING (session_id) WHERE tasks.task_id = ?"""


def _owner_id(owner_token: str) -> str:
    return hashlib.sha256(owner_token.encode("utf-8")).hexdigest()


def _encode(item) -> str:
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))


class RuntimeStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            # Keep existing message/event foreign keys aimed at the stable table name.
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(tasks)")]
            migrating = columns and "execution_mode" not in columns
            if migrating:
                conn.execute(TASK_TABLE.replace("tasks (", "tasks_migrating (", 1))
                legacy = ", ".join(columns)
                conn.execute(f"INSERT INTO tasks_migrating ({legacy}) SELECT {legacy} FROM tasks")
                conn.execute("DROP TABLE tasks")
                conn.execute("ALTER TABLE tasks_migrating RENAME TO tasks")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            if migrating and conn.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Existing task references could not be migrated")

    @contextmanager
    def connection(self, *, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _read_task(conn, task_id, owner_token=None) -> dict:
        query = TASK_QUERY
        params = [task_id]
        if owner_token is not None:
            query += " AND sessions.owner_id = ?"
            params.append(_owner_id(owner_token))
        row = conn.execute(query, params).fetchone()
        if row is None:
            raise ServiceError("TASK_NOT_FOUND", "任务不存在或无法访问。")
        item = dict(row)
        encoded = item.pop("result_json")
        item["result"] = json.loads(encoded) if encoded else None
        item["recoverable"] = item["status"] == "INTERRUPTED"
        return item

    def start_task(
        self, owner_token: str, datasource_id: str, question: str,
        session_id: str | None = None, idempotency_key: str | None = None, *, queued: bool = False,
    ) -> tuple[dict, bool]:
        now = time()
        owner_id = _owner_id(owner_token)
        with self.connection(write=True) as conn:
            if session_id is None:
                session_id = str(uuid4())
                conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (session_id, owner_id, datasource_id, now))
            else:
                session = conn.execute(
                    "SELECT datasource_id FROM sessions WHERE session_id = ? AND owner_id = ?",
                    (session_id, owner_id),
                ).fetchone()
                if session is None:
                    raise ServiceError("SESSION_NOT_FOUND", "会话不存在或无法访问。")
                if session["datasource_id"] != datasource_id:
                    raise ServiceError("SESSION_DATASOURCE_MISMATCH", "请为新的数据源开启一个会话。")
            if idempotency_key is not None:
                existing = conn.execute(
                    "SELECT task_id, question FROM tasks WHERE session_id = ? AND idempotency_key = ?",
                    (session_id, idempotency_key),
                ).fetchone()
                if existing:
                    if existing["question"] != question:
                        raise ServiceError("IDEMPOTENCY_CONFLICT", "此请求编号已用于另一个问题。")
                    return self._read_task(conn, existing["task_id"]), False
            active = conn.execute(
                "SELECT task_id FROM tasks WHERE session_id = ? AND status IN ('PENDING', 'RUNNING', 'INTERRUPTED')",
                (session_id,),
            ).fetchone()
            if active:
                exc = ServiceError("SESSION_BUSY", "当前会话有尚未完成的任务。")
                exc.task_id = active["task_id"]
                raise exc
            task_id, trace_id = str(uuid4()), str(uuid4())
            conn.execute(
                """INSERT INTO tasks (task_id, trace_id, session_id, question, status, attempt,
                                      idempotency_key, created_at, updated_at, execution_mode)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, trace_id, session_id, question, "PENDING" if queued else "RUNNING",
                 0 if queued else 1, idempotency_key, now, now, "redis" if queued else "direct"),
            )
            conn.execute(
                """INSERT INTO messages (session_id, task_id, role, content, created_at)
                   VALUES (?, ?, 'user', ?, ?)""",
                (session_id, task_id, question, now),
            )
            if queued:
                self._insert_event(conn, task_id, "task_pending", {
                    "task_id": task_id, "trace_id": trace_id, "status": "PENDING",
                })
            return self._read_task(conn, task_id), True

    def get_task(self, task_id: str, owner_token: str | None = None) -> dict:
        with self.connection() as conn:
            return self._read_task(conn, task_id, owner_token)

    def recent_facts(self, session_id: str, limit: int = 12) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT facts_json FROM messages WHERE session_id = ? AND role = 'assistant'
                   AND facts_json IS NOT NULL ORDER BY message_id DESC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
            return [json.loads(row["facts_json"]) for row in reversed(rows)]

    @staticmethod
    def _insert_event(conn, task_id, event_type, payload) -> None:
        conn.execute(
            "INSERT INTO task_events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (task_id, event_type, _encode(payload), time()),
        )

    def record_event(self, task_id: str, event_type: str, payload: dict) -> None:
        with self.connection(write=True) as conn:
            self._insert_event(conn, task_id, event_type, payload)

    def events(self, task_id: str, after: int = 0, limit: int = 200) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT event_id, event_type, payload_json, created_at FROM task_events WHERE task_id = ?
                   AND event_id > ? ORDER BY event_id LIMIT ?""",
                (task_id, after, limit),
            ).fetchall()
            return [
                {"event_id": row["event_id"], "type": row["event_type"], "created_at": row["created_at"],
                 "payload": json.loads(row["payload_json"])}
                for row in rows
            ]

    def usage(self, task_id: str) -> dict:
        with self.connection() as conn:
            row = conn.execute(
                """SELECT
                   COUNT(*) FILTER (WHERE event_type = 'llm_started') AS model_calls,
                   COUNT(*) FILTER (WHERE event_type = 'tool_started') AS tool_calls,
                   COALESCE(SUM(json_extract(payload_json, '$.prompt_chars'))
                            FILTER (WHERE event_type = 'llm_started'), 0) AS prompt_chars,
                   COALESCE(SUM(json_extract(payload_json, '$.input_tokens'))
                            FILTER (WHERE event_type = 'llm_finished'), 0) AS input_tokens,
                   COALESCE(SUM(json_extract(payload_json, '$.output_tokens'))
                            FILTER (WHERE event_type = 'llm_finished'), 0) AS output_tokens
                   FROM task_events WHERE task_id = ?""",
                (task_id,),
            ).fetchone()
            return dict(row)

    def interrupt_running_tasks(self) -> None:
        with self.connection(write=True) as conn:
            rows = conn.execute(
                "SELECT task_id, trace_id FROM tasks WHERE status = 'RUNNING' AND execution_mode = 'direct'"
            ).fetchall()
            conn.execute(
                """UPDATE tasks SET status = 'INTERRUPTED', error_code = 'INTERRUPTED',
                   error_message = '进程已中断，可尝试恢复。', updated_at = ?
                   WHERE status = 'RUNNING' AND execution_mode = 'direct'""",
                (time(),),
            )
            for row in rows:
                self._insert_event(conn, row["task_id"], "task_interrupted", {
                    "task_id": row["task_id"], "trace_id": row["trace_id"], "error_type": "INTERRUPTED",
                })

    def resume(self, task_id: str, owner_token: str, *, queued: bool = False) -> tuple[dict, bool]:
        with self.connection(write=True) as conn:
            task = self._read_task(conn, task_id, owner_token)
            if task["status"] != "INTERRUPTED":
                return task, False
            if queued:
                self._mark_pending(conn, task, task["error_code"])
            else:
                conn.execute(
                    """UPDATE tasks SET status = 'RUNNING', attempt = attempt + 1, updated_at = ?,
                       error_code = NULL, error_message = NULL WHERE task_id = ?""",
                    (time(), task_id),
                )
            return self._read_task(conn, task_id), True

    @staticmethod
    def _mark_pending(conn, task: dict, error_code: str | None, delay: float = 0) -> None:
        now = time()
        conn.execute(
            """UPDATE tasks SET status = 'PENDING', execution_mode = 'redis', updated_at = ?,
               run_after = ?, dispatch_after = ?, dispatch_message_id = NULL, dispatch_error = NULL,
               error_code = NULL, error_message = NULL WHERE task_id = ?""",
            (now, now + delay, now + delay, task["task_id"]),
        )
        RuntimeStore._insert_event(conn, task["task_id"], "task_retry_scheduled", {
            "task_id": task["task_id"], "trace_id": task["trace_id"], "status": "PENDING",
            "attempt": task["attempt"], "error_type": error_code,
        })

    def claim_pending(self, task_id: str) -> tuple[dict, bool]:
        now = time()
        with self.connection(write=True) as conn:
            claimed = conn.execute(
                """UPDATE tasks SET status = 'RUNNING', attempt = attempt + 1, updated_at = ?,
                   started_at = COALESCE(started_at, ?), dispatch_error = NULL
                   WHERE task_id = ? AND status = 'PENDING' AND execution_mode = 'redis' AND run_after <= ?""",
                (now, now, task_id, now),
            ).rowcount == 1
            return self._read_task(conn, task_id), claimed

    def recover_queued_tasks(self, max_attempts: int, timeout: float) -> None:
        with self.connection(write=True) as conn:
            rows = conn.execute(
                """SELECT task_id FROM tasks WHERE status = 'RUNNING' AND execution_mode = 'redis'"""
            ).fetchall()
            for row in rows:
                task = self._read_task(conn, row["task_id"])
                if time() - (task["started_at"] or task["created_at"]) >= timeout:
                    self._finish(conn, task, None, None, ServiceError("BUDGET_EXCEEDED", "任务超过总耗时上限。"))
                elif task["attempt"] >= max_attempts:
                    self._finish(conn, task, None, None, ServiceError("WORKER_INTERRUPTED", "任务中断且已耗尽重试次数。"))
                else:
                    self._mark_pending(conn, task, "WORKER_INTERRUPTED")

    def pending_task_ids(self, limit: int = 100) -> list[str]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT task_id FROM tasks WHERE status = 'PENDING' AND dispatch_after <= ?
                   ORDER BY dispatch_after, created_at LIMIT ?""",
                (time(), limit),
            ).fetchall()
            return [row["task_id"] for row in rows]

    def reserve_dispatch(self, task_id: str) -> tuple[int, str | None] | None:
        now = time()
        with self.connection(write=True) as conn:
            task = conn.execute(
                """SELECT dispatch_attempt, dispatch_message_id FROM tasks
                   WHERE task_id = ? AND status = 'PENDING' AND dispatch_after <= ?""",
                (task_id, now),
            ).fetchone()
            if task is None:
                return None
            attempt = task["dispatch_attempt"] + 1
            delay = min(30, 2 ** min(attempt - 1, 5))
            conn.execute(
                "UPDATE tasks SET dispatch_attempt = ?, dispatch_after = ? WHERE task_id = ?",
                (attempt, now + delay, task_id),
            )
            return attempt, task["dispatch_message_id"]

    def finish_dispatch(
        self, task_id: str, attempt: int, message_id: str | None, error: str | None,
    ) -> None:
        with self.connection(write=True) as conn:
            updated = conn.execute(
                """UPDATE tasks SET dispatch_message_id = ?, dispatch_error = ?
                   WHERE task_id = ? AND status = 'PENDING' AND dispatch_attempt = ?""",
                (message_id, error, task_id, attempt),
            ).rowcount
            if updated and error:
                self._insert_event(conn, task_id, "task_dispatch_failed", {
                    "task_id": task_id, "status": "PENDING", "error_type": error, "dispatch_attempt": attempt,
                })

    def expired_task_ids(self, cutoff: float, limit: int = 100) -> list[str]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT task_id FROM tasks WHERE execution_mode = 'redis'
                   AND status IN ('SUCCEEDED', 'FAILED') AND updated_at <= ? ORDER BY updated_at LIMIT ?""",
                (cutoff, limit),
            ).fetchall()
            return [row["task_id"] for row in rows]

    def delete_expired_task(self, task_id: str) -> None:
        with self.connection(write=True) as conn:
            task = self._read_task(conn, task_id)
            if task["execution_mode"] != "redis" or task["status"] not in {"SUCCEEDED", "FAILED"}:
                return
            conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM messages WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))

    def finish(
        self, task_id: str, *, result: dict | None = None, facts: dict | None = None,
        error: ServiceError | None = None, retry_delay: float | None = None,
    ) -> dict:
        with self.connection(write=True) as conn:
            task = self._read_task(conn, task_id)
            if task["status"] != "RUNNING":
                return task
            if error and retry_delay is not None and task["execution_mode"] == "redis":
                self._mark_pending(conn, task, error.code, delay=retry_delay)
            else:
                self._finish(conn, task, result, facts, error)
            return self._read_task(conn, task_id)

    def _finish(self, conn, task: dict, result: dict | None, facts: dict | None, error: ServiceError | None) -> None:
        task_id = task["task_id"]
        now = time()
        status = "FAILED" if error else "SUCCEEDED"
        conn.execute(
            """UPDATE tasks SET status = ?, result_json = ?, error_code = ?,
               error_message = ?, updated_at = ? WHERE task_id = ?""",
            (status, _encode(result) if result is not None else None,
             error.code if error else None, str(error) if error else None, now, task_id),
        )
        if not error:
            conn.execute(
                """INSERT INTO messages (session_id, task_id, role, content, facts_json, created_at)
                   VALUES (?, ?, 'assistant', ?, ?, ?)""",
                (task["session_id"], task_id, result["answer"], _encode(facts) if facts else None, now),
            )
        self._insert_event(conn, task_id, "task_failed" if error else "task_succeeded", {
            "task_id": task_id, "trace_id": task["trace_id"], "status": status,
            "error_type": error.code if error else None,
        })
