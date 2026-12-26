"""MySQL 18-table read-only schema & v1.2 §11.2/§11.7 baseline probe CLI.

Usage:
    python -m app.agents.hive.probe [--json ../tmp/probe.json]

Never crashes with unhandled tracebacks when MySQL is unreachable or rejects
credentials (e.g. errno 1045); emits a clean structured availability report instead.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.settings import AgentSettings, get_agent_settings
from app.schemas.common import shanghai_now_iso

_DATE_COLUMN_BY_TABLE: dict[str, str] = {
    "dws_panel": "date",
    "ads_kpi": "date",
    "ads_district_supply": "date",
    "ads_street_daily": "date",
    "ads_grid_heatmap": "date",
    "ads_grid_gap": "date",
    "ads_pile_structure": "date",
    "ads_quality": "date",
    "rt_grid_15min": "window_start",
    "rt_alert": "window_start",
    "ads_forecast": "data_date",
    "ads_forecast_series": "date",
    "ads_forecast_metrics": "date",
}


def _to_json_scalar(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return val


def _approx_equal(actual: float | None, expected: float, tol: float = 0.5) -> bool:
    if actual is None:
        return False
    return abs(float(actual) - expected) <= tol


def run_probe(settings: AgentSettings | None = None) -> dict[str, Any]:
    """Run read-only MySQL connectivity, grants, 18-table diff, and baseline verification."""
    cfg = settings or get_agent_settings()
    report: dict[str, Any] = {
        "probed_at": shanghai_now_iso(),
        "target": {
            "host": cfg.mysql_host,
            "port": int(cfg.mysql_port),
            "database": cfg.mysql_database,
            "user": cfg.mysql_ro_user,
        },
        "connected": False,
        "status": "unavailable",
        "error": None,
        "read_only_verified": False,
        "grants": [],
        "tables": {},
        "missing_tables": [],
        "column_diffs": {},
        "baselines": {},
    }

    conn = None
    try:
        conn = pymysql.connect(
            host=cfg.mysql_host,
            port=int(cfg.mysql_port),
            user=cfg.mysql_ro_user,
            password=cfg.mysql_ro_password,
            database=cfg.mysql_database,
            connect_timeout=max(1, int(cfg.mysql_connect_timeout_sec)),
            read_timeout=10,
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )
        report["connected"] = True

        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")

            # 1. Check SHOW GRANTS
            try:
                cur.execute("SHOW GRANTS FOR CURRENT_USER()")
                grants_rows = cur.fetchall()
                grants = [str(next(iter(r.values()))) for r in grants_rows]
                report["grants"] = grants
                joined = " ".join(g.upper() for g in grants)
                has_select = "SELECT" in joined or "ALL PRIVILEGES" in joined
                has_write = any(
                    kw in joined for kw in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "ALL PRIVILEGES")
                )
                report["read_only_verified"] = bool(has_select and not has_write)
            except Exception as exc:
                report["grants_error"] = f"{type(exc).__name__}: {exc}"

            # 2. Check existing tables & columns via INFORMATION_SCHEMA
            cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = %s "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION",
                (cfg.mysql_database,),
            )
            actual_cols_by_table: dict[str, set[str]] = {}
            for row in cur.fetchall():
                tname = str(row["TABLE_NAME"]).lower()
                cname = str(row["COLUMN_NAME"]).lower()
                actual_cols_by_table.setdefault(tname, set()).add(cname)

            for table_name, entry in TABLE_CATALOG.items():
                actual_cols = actual_cols_by_table.get(table_name)
                if actual_cols is None:
                    report["missing_tables"].append(table_name)
                    report["tables"][table_name] = {
                        "exists": False,
                        "row_count": 0,
                        "date_range": None,
                    }
                    continue

                expected_cols = set(entry.columns)
                missing_cols = sorted(expected_cols - actual_cols)
                extra_cols = sorted(actual_cols - expected_cols)
                if missing_cols or extra_cols:
                    report["column_diffs"][table_name] = {
                        "missing_columns": missing_cols,
                        "extra_columns": extra_cols,
                    }

                cur.execute(f"SELECT COUNT(*) AS cnt FROM `{table_name}`")
                cnt = int(cur.fetchone()["cnt"])

                date_range = None
                date_col = _DATE_COLUMN_BY_TABLE.get(table_name)
                if date_col and date_col in actual_cols and cnt > 0:
                    cur.execute(
                        f"SELECT MIN(`{date_col}`) AS min_d, MAX(`{date_col}`) AS max_d FROM `{table_name}`"
                    )
                    dr = cur.fetchone()
                    date_range = {
                        "column": date_col,
                        "min": _to_json_scalar(dr["min_d"]),
                        "max": _to_json_scalar(dr["max_d"]),
                    }

                report["tables"][table_name] = {
                    "exists": True,
                    "row_count": cnt,
                    "date_range": date_range,
                }

            # 3. Verify v1.2 §11.2 & §11.7 baseline figures when tables exist
            baselines: dict[str, Any] = {}
            if "dim_grid" not in report["missing_tables"]:
                cur.execute("SELECT COUNT(*) AS cnt FROM dim_grid")
                v = int(cur.fetchone()["cnt"])
                baselines["grid_count"] = {"expected": 28110, "actual": v, "passed": v == 28110}

            if "dim_grid_pile_profile" not in report["missing_tables"]:
                cur.execute(
                    "SELECT COUNT(DISTINCT grid_id) AS cnt FROM dim_grid_pile_profile WHERE pile_count > 0"
                )
                v = int(cur.fetchone()["cnt"])
                baselines["piled_grid_count"] = {"expected": 5000, "actual": v, "passed": v == 5000}

            if "dim_pile_info" not in report["missing_tables"]:
                cur.execute(
                    "SELECT COUNT(*) AS cnt, SUM(rated_power_kw) AS cap FROM dim_pile_info"
                )
                row = cur.fetchone()
                pile_cnt = int(row["cnt"])
                cap_kw = _to_json_scalar(row["cap"])
                baselines["pile_count"] = {
                    "expected": 56708,
                    "actual": pile_cnt,
                    "passed": pile_cnt == 56708,
                }
                baselines["capacity_kw"] = {
                    "expected": 7176144.0,
                    "actual": cap_kw,
                    "passed": _approx_equal(cap_kw, 7176144.0, tol=1.0),
                }

            if "ads_kpi" not in report["missing_tables"]:
                cur.execute(
                    "SELECT energy_kwh, peak_slot, peak_load_kw FROM ads_kpi WHERE date = '2026-09-07' LIMIT 1"
                )
                row = cur.fetchone()
                if row:
                    ekwh = _to_json_scalar(row["energy_kwh"])
                    pslot = int(row["peak_slot"]) if row["peak_slot"] is not None else None
                    pload = _to_json_scalar(row["peak_load_kw"])
                    baselines["ads_kpi_0907_energy_kwh"] = {
                        "expected": 2465487.45,
                        "actual": ekwh,
                        "passed": _approx_equal(ekwh, 2465487.45, tol=1.0),
                    }
                    baselines["ads_kpi_0907_peak_slot"] = {
                        "expected": 72,
                        "actual": pslot,
                        "passed": pslot == 72,
                    }
                    baselines["ads_kpi_0907_peak_load_kw"] = {
                        "expected": 204550.6,
                        "actual": pload,
                        "passed": _approx_equal(pload, 204550.6, tol=1.0),
                    }
                else:
                    baselines["ads_kpi_0907"] = {"expected": "row", "actual": None, "passed": False}

            if "dws_panel" not in report["missing_tables"]:
                cur.execute(
                    "SELECT charge_load_kw FROM dws_panel "
                    "WHERE date = '2026-09-07' AND grid_id = '125_120' AND slot = 73 LIMIT 1"
                )
                row = cur.fetchone()
                val = _to_json_scalar(row["charge_load_kw"]) if row else None
                baselines["grid_125_120_slot_73_kw"] = {
                    "expected": 138.8,
                    "actual": val,
                    "passed": _approx_equal(val, 138.8, tol=0.5),
                }

            report["baselines"] = baselines
            all_tables_ok = not report["missing_tables"] and not report["column_diffs"]
            all_baselines_ok = bool(baselines) and all(b.get("passed") for b in baselines.values())
            report["status"] = "ok" if (all_tables_ok and all_baselines_ok) else "partial"

    except pymysql.err.OperationalError as exc:
        errno = exc.args[0] if exc.args else None
        report["status"] = "unavailable"
        report["error"] = {
            "type": type(exc).__name__,
            "errno": errno,
            "message": str(exc),
        }
    except Exception as exc:
        report["status"] = "unavailable"
        report["error"] = {
            "type": type(exc).__name__,
            "errno": None,
            "message": str(exc),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe MySQL 18-table read-only schema & v1.2 baselines.")
    parser.add_argument("--json", dest="json_path", default=None, help="Optional output path for JSON report.")
    args = parser.parse_args(argv)

    report = run_probe()
    if args.json_path:
        out_path = Path(args.json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "status": report["status"],
        "connected": report["connected"],
        "read_only_verified": report["read_only_verified"],
        "missing_tables_count": len(report["missing_tables"]),
        "column_diffs_count": len(report["column_diffs"]),
        "error": report["error"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
