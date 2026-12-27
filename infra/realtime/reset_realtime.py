#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Reset realtime replay state before a fresh 2026-09-07 00:00 replay.

Run from the repo root (used automatically by ``start.ps1 -WithRealtime``):
    .\\.venv\\Scripts\\python.exe -B infra\\realtime\\reset_realtime.py [--reset-rules]

What it clears (MySQL ``cpw_app`` realtime state only; historical/offline tables are untouched):
  - rt_grid_15min, rt_grid_15min_partial, rt_pile_15min, rt_alert, rt_stream_state
  - rt_rule_config is PRESERVED by default because p1 thresholds are user-adjustable dashboard
    configuration, not replay progress. Pass ``--reset-rules`` to restore the v1.2 seed defaults
    (R-OVERLOAD 5%, R-CITY-PEAK 230000 kW, R-MISSING 5%, R-UTIL-LOW 1.43% disabled).

Kafka topics and Flink checkpoints are intentionally NOT handled here: the caller cancels the
old Flink job and rotates/deletes the consumer group so new readers start from latest offsets.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

RESET_TABLES: tuple[str, ...] = (
    "rt_grid_15min",
    "rt_grid_15min_partial",
    "rt_pile_15min",
    "rt_alert",
    "rt_stream_state",
)

# (rule_id, threshold, unit, level, enabled, adjustable) — mirrors sql/serving/02_seed_rt_rules.sql
RULE_DEFAULTS: tuple[tuple[str, float, str, str, int, int], ...] = (
    ("R-OVERLOAD", 0.05, "ratio", "p0", 1, 0),
    ("R-CITY-PEAK", 230000.0, "kW", "p1", 1, 1),
    ("R-MISSING", 0.05, "ratio", "p1", 1, 1),
    ("R-UTIL-LOW", 0.0143, "ratio", "p2", 0, 1),
)


def reset_realtime_state(repo: Any, *, reset_rules: bool = False) -> dict[str, Any]:
    """Delete realtime run state (rules preserved unless reset_rules); returns before/after counts."""
    before = {
        t: int((repo.fetch_one(f"SELECT COUNT(*) AS n FROM {t}") or {"n": 0})["n"])
        for t in RESET_TABLES
    }
    for t in RESET_TABLES:
        repo.execute(f"DELETE FROM {t}")
    if reset_rules:
        for rule_id, threshold, unit, level, enabled, adjustable in RULE_DEFAULTS:
            repo.execute(
                "INSERT INTO rt_rule_config"
                " (rule_id, threshold, unit, level, enabled, adjustable, comparison, updated_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,'>',NOW())"
                " ON DUPLICATE KEY UPDATE threshold=VALUES(threshold), unit=VALUES(unit),"
                " level=VALUES(level), enabled=VALUES(enabled), adjustable=VALUES(adjustable),"
                " comparison=VALUES(comparison), updated_at=NOW()",
                (rule_id, threshold, unit, level, enabled, adjustable),
            )
    after = {
        t: int((repo.fetch_one(f"SELECT COUNT(*) AS n FROM {t}") or {"n": 0})["n"])
        for t in RESET_TABLES
    }
    rules = repo.fetch_all(
        "SELECT rule_id, threshold, enabled FROM rt_rule_config ORDER BY rule_id"
    )
    return {"deleted": before, "remaining": after, "reset_rules": reset_rules, "rules": rules}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--reset-rules", action="store_true",
        help="同时把 rt_rule_config 恢复为种子默认值（默认保留大屏调整过的 p1 阈值与开关）",
    )
    args = ap.parse_args()

    from app.data_sources.mysql_repo import MySQLRepository

    repo = MySQLRepository(readonly=False)
    try:
        summary = reset_realtime_state(repo, reset_rules=args.reset_rules)
    finally:
        repo.close()
    summary["rules"] = [
        {"rule_id": r["rule_id"], "threshold": r["threshold"], "enabled": int(r["enabled"])}
        for r in summary["rules"]
    ]
    print(json.dumps(summary, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
