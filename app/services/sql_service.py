"""Parse generated SQLite queries and enforce a top-level row limit."""

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from app.core.errors import ServiceError

MAX_ROWS = 500
MAX_SQL_BYTES = 16_384


@dataclass(frozen=True)
class PreparedQuery:
    sql: str
    max_rows: int
    capped: bool


class SQLService:
    def prepare(self, sql: str | None, max_rows: int = MAX_ROWS) -> PreparedQuery:
        if not isinstance(sql, str) or not sql.strip():
            raise ServiceError("INVALID_SQL", "SQL 为空。")
        if len(sql.encode("utf-8")) > MAX_SQL_BYTES:
            raise ServiceError("INVALID_SQL", "SQL 超过长度限制。")
        if type(max_rows) is not int or max_rows < 1:
            raise ServiceError("INVALID_ARGUMENT", "max_rows 必须是正整数。")
        try:
            statements = sqlglot.parse(sql, read="sqlite")
        except (sqlglot.errors.SqlglotError, RecursionError, ValueError):
            raise ServiceError("INVALID_SQL", "SQL 语法无法解析。") from None
        if len(statements) != 1:
            raise ServiceError("FORBIDDEN_SQL", "每次只允许提交一条只读查询。")
        tree = statements[0]
        if not isinstance(tree, (exp.Select, exp.SetOperation)):
            raise ServiceError("FORBIDDEN_SQL", "只允许 SELECT 查询，可包含 CTE 和集合运算。")
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier) or table.catalog:
                raise ServiceError("FORBIDDEN_SQL", "只允许查询已授权的业务表。")
            if table.db and table.db.casefold() != "main":
                raise ServiceError("FORBIDDEN_SQL", "只允许查询当前业务数据库。")

        limit = tree.args.get("limit")
        expression = limit.expression if limit else None
        max_rows = min(max_rows, MAX_ROWS)
        if expression is None or isinstance(expression, exp.Var) and expression.name == "ALL":
            capped = True
        elif expression.is_int:
            capped = not 0 <= int(expression.name) <= max_rows
        elif isinstance(expression, exp.Neg) and expression.this.is_int:
            capped = int(expression.this.name) != 0
        else:
            raise ServiceError("INVALID_SQL", "LIMIT 必须使用整数常量。")
        if capped:
            tree = tree.limit(max_rows, copy=False)
        return PreparedQuery(tree.sql(dialect="sqlite", comments=False), max_rows, capped)
