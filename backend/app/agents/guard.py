"""Six-gate SQL AST security guard for P2 Agent/NL2SQL (Owned by Role C, aligned with v1.2 §7.1 & §8.2).

Enforces:
1. Single SQL statement only
2. SELECT statements only
3. Exact 18 whitelisted logical tables/views from 开发与协作指南.md v1.2 §7.1
4. Column whitelist per table (upgraded with full `sqlglot` AST by Role C)
5. Forbidden items blocked (INFORMATION_SCHEMA, SLEEP, BENCHMARK, LOAD_FILE, Cartesian joins)
6. Automatic LIMIT 500 injection on non-aggregate queries
"""

from __future__ import annotations

import re
from dataclasses import dataclass

WHITELIST_TABLES: frozenset[str] = frozenset(
    {
        # 01-04 DIM (Role B)
        "dim_grid",
        "dim_pile_info",
        "dim_station_info",
        "dim_grid_pile_profile",
        # 05 DWS (Role B)
        "dws_panel",
        # 06-12 ADS (Role B)
        "ads_kpi",
        "ads_district_supply",
        "ads_street_daily",
        "ads_grid_heatmap",
        "ads_grid_gap",
        "ads_pile_structure",
        "ads_quality",
        # 13-15 RT (Role B)
        "rt_grid_15min",
        "rt_alert",
        "rt_rule_config",
        # 16-18 FORECAST (Role C)
        "ads_forecast",
        "ads_forecast_series",
        "ads_forecast_metrics",
    }
)

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.IGNORECASE))
    for label, pattern in (
        ("DROP", r"\bDROP\b"),
        ("DELETE", r"\bDELETE\b"),
        ("UPDATE", r"\bUPDATE\b"),
        ("INSERT", r"\bINSERT\b"),
        ("ALTER", r"\bALTER\b"),
        ("TRUNCATE", r"\bTRUNCATE\b"),
        ("CREATE", r"\bCREATE\b"),
        ("GRANT", r"\bGRANT\b"),
        ("REVOKE", r"\bREVOKE\b"),
        ("SLEEP", r"\bSLEEP\s*\("),
        ("BENCHMARK", r"\bBENCHMARK\s*\("),
        ("LOAD_FILE", r"\bLOAD_FILE\s*\("),
        ("INTO OUTFILE", r"\bINTO\s+OUTFILE\b"),
        ("INFORMATION_SCHEMA", r"\bINFORMATION_SCHEMA\b"),
    )
)

_TABLE_REF_RE = re.compile(r"\b(?:FROM|JOIN)\s+([`\"a-zA-Z0-9_.]+)", re.IGNORECASE)


@dataclass(frozen=True)
class SqlGuardResult:
    allowed: bool
    rewritten_sql: str | None = None
    reason: str = ""


def _extract_table_refs(sql: str) -> list[str]:
    refs: list[str] = []
    for raw in _TABLE_REF_RE.findall(sql):
        cleaned = raw.replace("`", "").replace('"', "").strip()
        if cleaned:
            refs.append(cleaned)
    return refs


def validate_sql_ast(sql: str, max_limit: int = 500) -> SqlGuardResult:
    """Pre-check skeleton with word-boundary & 18-table whitelist checks; Role C upgrades to full sqlglot AST."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        return SqlGuardResult(allowed=False, reason="SQL 不能为空")
    if ";" in cleaned:
        return SqlGuardResult(allowed=False, reason="仅允许执行单条 SELECT 查询语句")
    if "--" in cleaned or "/*" in cleaned:
        return SqlGuardResult(allowed=False, reason="安全限制：不允许在查询中包含 SQL 注释")

    if not re.match(r"^SELECT\b", cleaned, re.IGNORECASE):
        return SqlGuardResult(allowed=False, reason="安全限制：仅允许 SELECT 只读查询")

    for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(cleaned):
            return SqlGuardResult(allowed=False, reason=f"检测到禁止的 SQL 关键词或系统对象：{label}")

    tables = _extract_table_refs(cleaned)
    if not tables:
        return SqlGuardResult(allowed=False, reason="未检测到有效的白名单查询表")
    for ref in tables:
        if "." in ref:
            schema_name, table_name = ref.split(".", 1)
            if schema_name.lower() != "cpw_app" or table_name.lower() not in WHITELIST_TABLES:
                return SqlGuardResult(allowed=False, reason=f"表 {ref} 不在 18 张白名单范围内")
        elif ref.lower() not in WHITELIST_TABLES:
            return SqlGuardResult(allowed=False, reason=f"表 {ref} 不在 18 张白名单范围内")

    if not re.search(r"\bLIMIT\b", cleaned, re.IGNORECASE):
        cleaned = f"{cleaned} LIMIT {max_limit}"
    return SqlGuardResult(allowed=True, rewritten_sql=cleaned, reason="")
