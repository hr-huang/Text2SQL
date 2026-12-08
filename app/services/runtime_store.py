"""Short SQLite transactions for conversations, task status and replayable events."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4

from app.core.errors import ServiceError

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    datasource_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    question TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('RUNNING', 'INTERRUPTED', 'SUCCEEDED', 'FAILED')),
    attempt INTEGER NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    idempotency_key TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_task_per_session ON tasks(session_id)
WHERE status IN ('RUNNING', 'INTERRUPTED');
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
            conn.executescript(SCHEMA)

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
        session_id: str | None = None, idempotency_key: str | None = None,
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
                "SELECT task_id FROM tasks WHERE session_id = ? AND status IN ('RUNNING', 'INTERRUPTED')",
                (session_id,),
            ).fetchone()
            if active:
                exc = ServiceError("SESSION_BUSY", "当前会话有尚未完成的任务。")
                exc.task_id = active["task_id"]
                raise exc
            task_id, trace_id = str(uuid4()), str(uuid4())
            conn.execute(
                """INSERT INTO tasks (task_id, trace_id, session_id, question, status, attempt,
                                      idempotency_key, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'RUNNING', 1, ?, ?, ?)""",
                (task_id, trace_id, session_id, question, idempotency_key, now, now),
            )
            conn.execute(
                """INSERT INTO messages (session_id, task_id, role, content, created_at)
                   VALUES (?, ?, 'user', ?, ?)""",
                (session_id, task_id, question, now),
            )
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
            rows = conn.execute("SELECT task_id, trace_id FROM tasks WHERE status = 'RUNNING'").fetchall()
            conn.execute(
                """UPDATE tasks SET status = 'INTERRUPTED', error_code = 'INTERRUPTED',
                   error_message = '进程已中断，可尝试恢复。', updated_at = ? WHERE status = 'RUNNING'""",
                (time(),),
            )
            for row in rows:
                self._insert_event(conn, row["task_id"], "task_interrupted", {
                    "task_id": row["task_id"], "trace_id": row["trace_id"], "error_type": "INTERRUPTED",
                })

    def resume(self, task_id: str, owner_token: str) -> tuple[dict, bool]:
        with self.connection(write=True) as conn:
            task = self._read_task(conn, task_id, owner_token)
            if task["status"] != "INTERRUPTED":
                return task, False
            conn.execute(
                """UPDATE tasks SET status = 'RUNNING', attempt = attempt + 1, updated_at = ?,
                   error_code = NULL, error_message = NULL WHERE task_id = ?""",
                (time(), task_id),
            )
            return self._read_task(conn, task_id), True

    def finish(
        self, task_id: str, *, result: dict | None = None, facts: dict | None = None,
        error: ServiceError | None = None,
    ) -> dict:
        now = time()
        status = "FAILED" if error else "SUCCEEDED"
        with self.connection(write=True) as conn:
            task = self._read_task(conn, task_id)
            if task["status"] != "RUNNING":
                return task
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
            return self._read_task(conn, task_id)
