"""Decision rules shared by the single-query graph and serial subqueries."""

import os

import sqlglot
from sqlglot import exp

from app.core.errors import ServiceError

ROUTE_VARIANTS = ("legacy_nodes", "no_reflection", "conditional_review", "optimized", "simple_optimized")


def route_variant(state: dict) -> str:
    variant = state.get("route_variant") or os.getenv("TEXT2SQL_ROUTE_VARIANT", "simple_optimized")
    if variant not in ROUTE_VARIANTS:
        raise ServiceError("INVALID_CONFIG", "未知的 Review / Reflection 路由配置。")
    return variant


def review_reason(state: dict) -> str | None:
    variant = route_variant(state)
    if variant in {"legacy_nodes", "no_reflection"}:
        return "configured_always"
    if variant == "simple_optimized" and state.get("complexity") != "simple":
        return "medium_or_complex"
    if state.get("complexity") == "complex":
        return "complex_query"
    sql = state.get("validated_sql")
    if sql:
        syntax = sqlglot.parse_one(sql, read="sqlite")
        joins = list(syntax.find_all(exp.Join))
        if len(joins) >= 2 or (joins and syntax.find(exp.AggFunc)):
            return "aggregate_join"
        if syntax.find(exp.SetOperation) or syntax.find(exp.Window):
            return "advanced_query"
    if any(metric in state["question"] for metric in ("退货率", "转化率", "复购率", "毛利率")):
        return "business_metric"
    return None


def uses_reflection(state: dict, *, subquery: bool = False) -> bool:
    variant = route_variant(state)
    return variant in {"legacy_nodes", "conditional_review"} or (
        variant == "simple_optimized" and not subquery and state.get("complexity") != "simple"
    )
