"""Six-gate SQL AST security guard for P2 Agent/NL2SQL (Owned by Role C).

Enforces:
1. Single SQL statement only
2. SELECT statements only
3. 18 whitelisted `cpw_app` tables only
4. Column whitelist per table
5. Forbidden items blocked (INFORMATION_SCHEMA, SLEEP, BENCHMARK, LOAD_FILE, Cartesian joins)
6. Automatic LIMIT 500 injection on non-aggregate queries
"""

from __future__ import annotations

from dataclasses import dataclass

WHITELIST_TABLES: frozenset[str] = frozenset(
    {
        # DIM (4)
        "dim_grid",
        "dim_street",
        "dim_pile_info",
        "dim_station_info",
        # ADS (8)
        "ads_kpi",
        "ads_district_supply",
        "ads_street_daily",
        "ads_street_15min",
        "ads_grid_heatmap",
        "ads_grid_latest",
        "ads_grid_gap",
        "ads_quality_audit",
        # RT (3)
        "rt_grid_15min",
        "rt_alert",
        "rt_rule_config",
        # FORECAST (3)
        "ads_forecast",
        "ads_forecast_series",
        "ads_forecast_metrics",
    }
)

FORBIDDEN_KEYWORDS: tuple[str, ...] = (
    "DROP",
    "DELETE",
    "UPDATE",
    "INSERT",
    "ALTER",
    "TRUNCATE",
    "CREATE",
    "GRANT",
    "REVOKE",
    "SLEEP",
    "BENCHMARK",
    "LOAD_FILE",
    "INTO OUTFILE",
    "INFORMATION_SCHEMA",
)


@dataclass(frozen=True)
class SqlGuardResult:
    allowed: bool
    rewritten_sql: str | None = None
    reason: str = ""


def validate_sql_ast(sql: str, max_limit: int = 500) -> SqlGuardResult:
    """Pre-check skeleton; Role C will upgrade Gate 1-6 to full `sqlglot` AST inspection in Phase 5."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        return SqlGuardResult(allowed=False, reason="SQL 不能为空")
    if ";" in cleaned:
        return SqlGuardResult(allowed=False, reason="仅允许执行单条 SELECT 查询语句")

    upper = cleaned.upper()
    if not upper.startswith("SELECT "):
        return SqlGuardResult(allowed=False, reason="安全限制：仅允许 SELECT 只读查询")

    for kw in FORBIDDEN_KEYWORDS:
        if kw in upper:
            return SqlGuardResult(allowed=False, reason=f"检测到禁止的 SQL 关键词或系统对象：{kw}")

    if "LIMIT" not in upper:
        cleaned = f"{cleaned} LIMIT {max_limit}"
    return SqlGuardResult(allowed=True, rewritten_sql=cleaned, reason="")
