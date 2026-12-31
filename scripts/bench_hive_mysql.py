"""Reproducible Hive vs MySQL benchmark over the same read-only query suite.

The harness measures real engine reads with generous benchmark-only timeouts; it
is not the user-facing query budget and never runs both engines concurrently.
Warm up each engine, repeat sequentially (alternating order), and report median
and P95 for the same SQL semantics and the same data range.

Examples:
    python scripts/bench_hive_mysql.py
    python scripts/bench_hive_mysql.py --start 2026-09-01 --end 2026-09-07 --runs 3
    python scripts/bench_hive_mysql.py --start 2026-01-01 --end 2026-09-07 --timeout 180
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

import pymysql  # noqa: E402
from pymysql.cursors import DictCursor  # noqa: E402

from app.agents.guard import validate_sql_ast  # noqa: E402
from app.agents.hive.mysql_ro import _bind_sql_params  # noqa: E402
from app.agents.hive.warehouse import HiveSessionPool, hive_sql, read_hive  # noqa: E402
from app.agents.settings import get_agent_settings  # noqa: E402


@dataclass(frozen=True)
class BenchQuery:
    id: str
    description: str
    sql: str
    params: dict[str, Any]
    limit: int = 20


SUITE: tuple[BenchQuery, ...] = (
    BenchQuery(
        "city_total",
        "全市车流量区间合计（仅有效车流观测）",
        "SELECT SUM(CASE WHEN missing_vehicle = 0 THEN veh_count ELSE 0 END) AS total_veh "
        "FROM dws_panel WHERE date BETWEEN :start AND :end",
        {"start": "2026-09-01", "end": "2026-09-07"},
        limit=1,
    ),
    BenchQuery(
        "slot_totals",
        "区间逐日逐时段车流量（先聚合后取少量展示行）",
        "SELECT date, slot, SUM(CASE WHEN missing_vehicle = 0 THEN veh_count ELSE 0 END) AS total_veh "
        "FROM dws_panel WHERE date BETWEEN :start AND :end "
        "GROUP BY date, slot ORDER BY date, slot LIMIT 10",
        {"start": "2026-09-01", "end": "2026-09-07"},
    ),
    BenchQuery(
        "district_daily",
        "区间分区逐日负荷（dws_panel JOIN dim_grid）",
        "SELECT g.district, p.date, SUM(p.charge_load_kw) AS load_kw, COUNT(*) AS n "
        "FROM dws_panel p JOIN dim_grid g ON p.grid_id = g.grid_id "
        "WHERE p.date BETWEEN :start AND :end "
        "GROUP BY g.district, p.date ORDER BY p.date, g.district LIMIT 10",
        {"start": "2026-09-01", "end": "2026-09-07"},
    ),
    BenchQuery(
        "grid_slot_groups",
        "区间网格×时段均值（高基数聚合）",
        "SELECT grid_id, slot, AVG(charge_load_kw) AS avg_kw FROM dws_panel "
        "WHERE date BETWEEN :start AND :end GROUP BY grid_id, slot LIMIT 10",
        {"start": "2026-09-01", "end": "2026-09-07"},
    ),
    BenchQuery(
        "quality_daily",
        "区间逐日缺测与记录数",
        "SELECT date, SUM(missing_power) AS missing_power, COUNT(*) AS rows_n "
        "FROM dws_panel WHERE date BETWEEN :start AND :end "
        "GROUP BY date ORDER BY date LIMIT 10",
        {"start": "2026-09-01", "end": "2026-09-07"},
    ),
    BenchQuery(
        "grid_curve",
        "单网格区间逐时段曲线（窄范围明细）",
        "SELECT p.date, p.slot, p.charge_load_kw FROM dws_panel p "
        "WHERE p.grid_id = :grid_id AND p.date BETWEEN :start AND :end "
        "ORDER BY p.date, p.slot LIMIT 20",
        {"start": "2026-09-01", "end": "2026-09-07", "grid_id": "125_120"},
    ),
)


def _ms(seconds: float) -> float:
    return round(seconds * 1000.0, 2)


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def read_mysql(settings: Any, query: BenchQuery, timeout_s: float) -> tuple[list[dict[str, Any]], float, float]:
    """One read-only MySQL execution with a benchmark-only MAX_EXECUTION_TIME."""
    guard = validate_sql_ast(query.sql, max_limit=query.limit)
    if not guard.allowed or not guard.rewritten_sql:
        raise PermissionError(guard.reason or "SQL 未通过只读 AST 校验")
    bound_sql, bound_params = _bind_sql_params(guard.rewritten_sql, query.params)
    started = time.perf_counter()
    conn = pymysql.connect(
        host=settings.mysql_host, port=int(settings.mysql_port),
        user=settings.mysql_ro_user, password=settings.mysql_ro_password,
        database=settings.mysql_database, connect_timeout=min(timeout_s, 10),
        read_timeout=timeout_s + 5, write_timeout=timeout_s + 5, charset="utf8mb4",
        cursorclass=DictCursor, autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout_s * 1000)}")
            read_started = time.perf_counter()
            cur.execute(bound_sql, bound_params or None)
            rows = [dict(row) for row in cur.fetchall()]
            read_elapsed = _ms(time.perf_counter() - read_started)
        return rows, read_elapsed, _ms(time.perf_counter() - started)
    finally:
        conn.close()


def read_hive_bench(settings: Any, query: BenchQuery, timeout_s: float,
                    pool: HiveSessionPool) -> tuple[list[dict[str, Any]], float, float]:
    rendered = hive_sql(query.sql, query.params, query.limit)
    bound_sql, bound_values = _bind_sql_params(rendered, query.params)
    started = time.perf_counter()
    rows, elapsed_ms = read_hive(settings, bound_sql, bound_values, timeout_s, query.limit, pool)
    return rows, float(elapsed_ms), _ms(time.perf_counter() - started)


def _values_equal(left: Any, right: Any) -> bool:
    numeric = (int, float, Decimal)
    if isinstance(left, numeric) and not isinstance(left, bool) and isinstance(right, numeric) and not isinstance(right, bool):
        return math.isclose(float(left), float(right), rel_tol=1e-5, abs_tol=1e-3)
    if isinstance(left, date) or isinstance(right, date):
        return str(left) == str(right)
    return left == right


def _rows_equal(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(left, right, strict=True):
        if set(a) != set(b):
            return False
        if any(not _values_equal(a[key], b[key]) for key in a):
            return False
    return True


def summarize(samples: dict[str, list[float]], errors: dict[str, list[str]],
              walls: dict[str, list[float]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for engine in ("mysql", "hive"):
        values = samples.get(engine, [])
        result[engine] = {
            "samples_ms": values,
            "median_ms": round(statistics.median(values), 2) if values else None,
            "p95_ms": _p95(values),
            "wall_median_ms": round(statistics.median(walls.get(engine, [])), 2)
            if walls.get(engine) else None,
            "errors": errors.get(engine, []),
        }
    return result


def _verdict(summary: dict[str, Any], matched: bool) -> str:
    mysql = summary["mysql"]["median_ms"]
    hive = summary["hive"]["median_ms"]
    if mysql is None or hive is None or not matched:
        return "inconclusive"
    if hive < mysql:
        return "hive"
    if mysql < hive:
        return "mysql"
    return "tie"


def run_suite(*, start: str, end: str, warmups: int, runs: int, timeout_s: float,
              query_ids: set[str] | None = None) -> dict[str, Any]:
    if start > end:
        raise ValueError("start 不能晚于 end")
    date.fromisoformat(start)
    date.fromisoformat(end)
    settings = get_agent_settings()
    pool = HiveSessionPool(settings)
    report: dict[str, Any] = {
        "range": [start, end], "warmups": warmups, "runs": runs,
        "benchmark_timeout_sec": timeout_s, "sequential": True,
        "note": "Benchmark-only timeouts; engines run sequentially, never concurrently.",
        "queries": [],
    }
    try:
        for template in SUITE:
            if query_ids and template.id not in query_ids:
                continue
            params = dict(template.params)
            if "start" in params:
                params["start"] = start
            if "end" in params:
                params["end"] = end
            query = BenchQuery(template.id, template.description, template.sql, params, template.limit)
            samples: dict[str, list[float]] = {"mysql": [], "hive": []}
            walls: dict[str, list[float]] = {"mysql": [], "hive": []}
            errors: dict[str, list[str]] = {"mysql": [], "hive": []}
            warmup_results: dict[str, list[float]] = {"mysql": [], "hive": []}
            warmup_errors: dict[str, list[str]] = {"mysql": [], "hive": []}
            seen_rows: dict[str, list[list[dict[str, Any]]]] = {"mysql": [], "hive": []}

            def execute(engine: str, *, measure: bool = True) -> None:
                target_errors = errors if measure else warmup_errors
                try:
                    if engine == "mysql":
                        rows, elapsed, wall = read_mysql(settings, query, timeout_s)
                    else:
                        rows, elapsed, wall = read_hive_bench(settings, query, timeout_s, pool)
                    if measure:
                        samples[engine].append(round(elapsed, 2))
                        walls[engine].append(round(wall, 2))
                        seen_rows[engine].append(rows)
                    else:
                        warmup_results[engine].append(round(elapsed, 2))
                except Exception as exc:  # keep the rest of the matrix measurable
                    target_errors[engine].append(f"{type(exc).__name__}: {str(exc)[:200]}")

            # Warm-up runs establish sessions/connections and are never included
            # in median/P95 statistics.
            for _ in range(max(0, warmups)):
                execute("mysql", measure=False)
                execute("hive", measure=False)
            for run_index in range(max(1, runs)):
                order = ("mysql", "hive") if run_index % 2 == 0 else ("hive", "mysql")
                for engine in order:
                    execute(engine, measure=True)

            matched = bool(seen_rows["mysql"] and seen_rows["hive"]
                           and _rows_equal(seen_rows["mysql"][0], seen_rows["hive"][0]))
            summary = summarize(samples, errors, walls)
            winner = _verdict(summary, matched)
            item = {
                "id": query.id, "description": query.description, "sql": query.sql,
                "params": query.params, "limit": query.limit, "matched": matched,
                "winner": winner, "engines": summary,
                "warmup_ms": warmup_results, "warmup_errors": warmup_errors,
            }
            report["queries"].append(item)
            print(f"[{query.id}] MySQL={summary['mysql']['median_ms']}ms "
                  f"Hive={summary['hive']['median_ms']}ms winner={winner} "
                  f"matched={matched}", flush=True)
            for engine in ("mysql", "hive"):
                if summary[engine]["errors"]:
                    print(f"  {engine} errors: {summary[engine]['errors']}", flush=True)
                if warmup_errors[engine]:
                    print(f"  {engine} warmup errors: {warmup_errors[engine]}", flush=True)
    finally:
        pool.close()
    report["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="2026-09-01", help="first date YYYY-MM-DD")
    parser.add_argument("--end", default="2026-09-07", help="last date YYYY-MM-DD")
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=90.0, help="benchmark-only per-read timeout")
    parser.add_argument("--queries", default="", help="comma-separated query ids (default: full suite)")
    parser.add_argument("--output", default=str(ROOT / "tmp" / "benchmarks" / "hive_vs_mysql.json"))
    args = parser.parse_args()
    ids = {part.strip() for part in args.queries.split(",") if part.strip()} or None
    unknown = ids - {query.id for query in SUITE} if ids else set()
    if unknown:
        parser.error(f"unknown query ids: {', '.join(sorted(unknown))}")
    report = run_suite(start=args.start, end=args.end, warmups=args.warmups, runs=args.runs,
                       timeout_s=args.timeout, query_ids=ids)
    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"saved: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
