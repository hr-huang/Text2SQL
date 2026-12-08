"""The single path for planning and executing business SQL against SQLite."""

from contextlib import closing, contextmanager
import json
import os
import sqlite3
from time import monotonic
from typing import Any

from app.core.errors import ServiceError
from app.services.datasources import get_datasource, load_catalog
from app.services.sql_service import MAX_ROWS, MAX_SQL_BYTES, SQLService

MAX_RESULT_BYTES = 1_048_576
BLOCKED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile", "fts3_tokenizer"})
REPAIRABLE_SQL_ERRORS = frozenset({"INVALID_SQL"})


def _authorizer(columns: dict[str, frozenset[str]]):
    def authorize(action, first, second, database, _trigger):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (second or "").casefold() not in BLOCKED_FUNCTIONS:
            return sqlite3.SQLITE_OK
        # SQLite reports table-only checks (including COUNT(*)) with no
        # database name and an empty column. Named columns still require main.
        if action == sqlite3.SQLITE_READ and (database == "main" or (database is None and second == "")):
            allowed = columns.get((first or "").casefold())
            if allowed is not None and (not second or second.casefold() in allowed):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _safe_sqlite_error(exc: sqlite3.Error) -> ServiceError:
    error_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if error_code in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM):
        return ServiceError("FORBIDDEN_SQL", "SQL 访问了未授权的表、字段或操作。")
    if error_code in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return ServiceError("TOOL_TIMEOUT", "SQL 查询超过时间限制或数据库暂不可读。")
    message = str(exc)
    for prefix in ("no such column: ", "no such table: ", "ambiguous column name: "):
        if message.startswith(prefix):
            name = message[len(prefix):].strip()
            if len(name) < 130 and all(c.isalnum() or c in "._" for c in name):
                return ServiceError("INVALID_SQL", f"{prefix}{name}")
    if error_code in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_MISMATCH, sqlite3.SQLITE_TOOBIG):
        return ServiceError("INVALID_SQL", "SQLite 无法执行此查询，请检查字段、函数或表达式。")
    return ServiceError("DATASOURCE_UNAVAILABLE", "暂时无法读取业务数据库。")


class DBService:
    @contextmanager
    def _connect(self, datasource_id: str, timeout: float | None = None):
        path = get_datasource(datasource_id).database
        catalog = load_catalog(datasource_id)
        if not path.is_file():
            raise ServiceError("DATASOURCE_UNAVAILABLE", "业务数据库还未初始化。")
        configured = float(os.getenv("TEXT2SQL_SQL_TIMEOUT", "5"))
        seconds = min(configured, timeout) if timeout is not None else configured
        if seconds <= 0:
            raise ServiceError("TOOL_TIMEOUT", "SQL 查询已无可用时间。")
        deadline = monotonic() + seconds
        try:
            with closing(sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=min(seconds, 0.5)
            )) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_RESULT_BYTES)
                connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_BYTES * 2)
                connection.set_authorizer(_authorizer(catalog.allowed_columns))
                connection.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
                yield connection
        except sqlite3.Error as exc:
            raise _safe_sqlite_error(exc) from None

    def validate_sql(
        self, datasource_id: str, sql: str | None, timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            get_datasource(datasource_id)
            query = SQLService().prepare(sql)
            with self._connect(datasource_id, timeout) as connection:
                connection.execute("EXPLAIN QUERY PLAN " + query.sql).close()
        except ServiceError as exc:
            return {
                "valid": False, "normalized_sql": None, "warnings": [],
                "error_code": exc.code, "error": str(exc),
            }
        # Execute the original once through the same preparation policy so its
        # truncation metadata still reflects the user's requested limit.
        return {
            "valid": True, "normalized_sql": query.sql, "warnings": [],
            "error_code": None, "error": None,
        }

    def execute_readonly_sql(
        self,
        datasource_id: str,
        sql: str,
        max_rows: int = MAX_ROWS,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            get_datasource(datasource_id)
            query = SQLService().prepare(sql, max_rows)
            rows = []
            remaining_bytes = MAX_RESULT_BYTES
            truncated = False
            with self._connect(datasource_id, timeout) as connection:
                with closing(connection.execute(query.sql)) as cursor:
                    for row in cursor:
                        record = {
                            key: value.hex() if isinstance(value, bytes) else value
                            for key, value in dict(row).items()
                        }
                        remaining_bytes -= len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                        if len(rows) >= query.max_rows or remaining_bytes < 0:
                            truncated = True
                            break
                        rows.append(record)
            return {
                "success": True, "rows": rows, "row_count": len(rows),
                "truncated": truncated or (query.capped and len(rows) == query.max_rows),
                "error_code": None, "error": None, "validated_sql": query.sql,
            }
        except ServiceError as exc:
            return {
                "success": False, "rows": [], "row_count": 0, "truncated": False,
                "error_code": exc.code, "error": str(exc), "validated_sql": None,
            }
