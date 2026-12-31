"""Read-only P1/P2 acceptance, using local CSV by default.

python -B docs/p2-redesign/experiments/history_ods.py
python -B docs/p2-redesign/experiments/history_ods.py --mysql

The optional MySQL path permits only the configured loopback cpw_app read
account. Neither path calls models or modifies the application database.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from decimal import Decimal, ROUND_HALF_UP
import math
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[3] / "backend"))

from traffic_ods import DATA, DAYS, SLOTS, piled_grids, read_day
from app.agents.guard import validate_sql_ast
from app.agents.query.conditions import standard_spec
from app.agents.semantic.compiler import compile_queryspec
from app.data_sources.path_resolver import resolve_ods_file
from app.services.history import HistoryService

DAY, WEEK = DAYS[-1], [DAYS[0], DAYS[-1]]
YP = "杨浦区"


def source(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        next(rows)
        yield from rows


def memory_projection():
    """Build only the columns under test from the course ODS, never from an export of P2."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA temp_store=MEMORY;
        CREATE TABLE dim_grid(grid_id TEXT PRIMARY KEY,district TEXT,street TEXT,lng REAL,lat REAL);
        CREATE TABLE ads_kpi(date TEXT,pile_count INT,capacity_kw REAL,energy_kwh REAL);
        CREATE TABLE ads_grid_heatmap(date TEXT, grid_id TEXT, energy_kwh REAL, valid_slots INT,
                                      load_ratio REAL, capacity_kw REAL, pile_count INT, avg_charge_load_kw REAL);
        CREATE TABLE dws_panel(date TEXT, slot INT, grid_id TEXT, charge_load_kw REAL, veh_count REAL,
                               missing_power INT, missing_vehicle INT, capacity_kw REAL);
        CREATE INDEX panel_windows ON dws_panel(date, slot);
    """)
    grids = {r[6]: (r[1], r[0], float(r[2]), float(r[3])) for r in source(DATA / "dim/sh_grid_500m.csv")}
    db.executemany("INSERT INTO dim_grid VALUES(?,?,?,?,?)", ((g, *v) for g, v in grids.items()))
    counts, cap = Counter(), Counter()
    for r in source(DATA / "dim/pile_info.csv"):
        counts[r[2]] += 1
        cap[r[2]] += int(r[4])
    piled = piled_grids()
    if set(counts) != piled:
        raise AssertionError("Pile dimensions disagree")
    for day in DAYS:
        print("Reading", day, flush=True)
        # Keep the first grid-slot even if its value is zero. The source has
        # one decimal place in kW. Accumulate integer tenths before integration.
        observed = defaultdict(set)
        energy = Counter()
        power = {}
        for r in source(resolve_ods_file(DATA, "power", day.replace("-", ""))):
            g, s = r[0], int(r[3])
            if g not in grids or s in observed[g]:
                continue
            observed[g].add(s)
            load = float(r[6])
            tenths = round(10 * load)
            if not math.isclose(tenths / 10, load, abs_tol=1e-9):
                raise ValueError("Unexpected source precision")
            energy[g] += tenths
            if g in piled and (day == DAY or s == 73):
                power[g, s] = load
        db.execute("INSERT INTO ads_kpi VALUES(?,?,?,?)",
                   (day, sum(counts.values()), sum(cap.values()), sum(energy.values()) / 40))
        db.executemany("INSERT INTO ads_grid_heatmap VALUES(?,?,?,?,?,?,?,?)", (
            (day, g, energy[g] / 40, len(observed[g]), energy[g] / 960 / cap[g] if cap[g] else None,
             cap[g], counts[g], energy[g] / 960) for g in grids
        ))
        vehicles = read_day(day, piled)[1] if day == DAY else {73: {}}
        # Earlier dates only need the fixed 18:00 historical reference point.
        db.executemany("INSERT INTO dws_panel VALUES(?,?,?,?,?,?,?,?)", (
            (day, s, g, power.get((g, s)), vehicles[s].get(g), int((g, s) not in power), int(g not in vehicles[s]), cap[g])
            for s in (SLOTS if day == DAY else (73,)) for g in piled
        ))
    db.executescript("""
        CREATE TABLE ads_street_daily AS
          SELECT date,district,street,SUM(energy_kwh) AS energy_kwh FROM ads_grid_heatmap
          JOIN dim_grid USING(grid_id) GROUP BY date,district,street;
        PRAGMA query_only=ON;
    """)

    class Memory:
        def fetch_all(self, sql, params=()):
            return [dict(r) for r in db.execute(sql.replace("%s", "?"), params)]

        def close(self):
            db.close()

    return Memory()


def local_readonly():
    from app.config import get_settings
    from app.data_sources.mysql_repo import MySQLRepository
    cfg = get_settings()
    if cfg.mysql_host not in {"localhost", "127.0.0.1", "::1"} or cfg.mysql_database != "cpw_app":
        raise ValueError("Only the local cpw_app database is supported")
    if not cfg.mysql_ro_user or cfg.mysql_ro_user in {"root", cfg.mysql_user}:
        raise ValueError("A separate read-only user is required")
    return MySQLRepository(cfg, readonly=True)


def verify_live_metrics(repo, check):
    """Check complete SQL-side window aggregates, absent from the sparse offline projection."""
    from app.agents.analysis.operators.fault_missing import FaultMissingOperator
    from app.agents.hive.mysql_ro import AgentPorts
    from app.agents.lexicon import ExtractedSlots
    from app.agents.query.strategies import _build_diagnostic_query
    from app.agents.settings import get_agent_settings

    cfg = get_agent_settings()
    for key in ("mysql_host", "mysql_port", "mysql_ro_user", "mysql_database"):
        if getattr(cfg, key) != getattr(repo.settings, key):
            raise ValueError("Read-only target mismatch")
    ports = AgentPorts(cfg)

    def execute(label, sql, params):
        guarded = validate_sql_ast(sql)
        if not guarded.allowed:
            raise AssertionError(guarded.reason)
        rows, elapsed_ms = ports._execute_ro_sync(guarded.rewritten_sql, params, timeout_s=10)
        print(f"{label} {len(rows)} rows, {elapsed_ms:.1f} ms", flush=True)
        return rows

    for label, period, windows, expected in [
        ("REG-C1", {"date": DAY}, 96, [(20761632,), (412834, DAY, 72), (107144, DAY, 17)]),
        ("REG-C2", {"date_range": WEEK}, 672, [(139209436,), (414678, DAYS[3], 73), (73211, DAYS[4], 11)]),
    ]:
        for op, target in zip(("sum", "DESC", "ASC"), expected):
            rank = {} if op == "sum" else dict(intent="ranking", direction=op, top_n=1,
                                               group_by=["date", "slot"] if windows > 96 else ["slot"])
            q = compile_queryspec(standard_spec(dict(metric="veh_count", **period, **rank), DAY))
            rows = execute(label + " " + op, q.sql, q.params)
            check(label + " coverage", (len(rows), rows[0]["_observed_windows"]), (1, windows))
            row = rows[0]
            actual = (row["veh_count"],)
            if rank:
                actual += (str(row.get("date", DAY)), row["slot"])
            check(label + " " + op, actual, target)

    evidence = {}
    params = dict(date=DAY, slot_window=[69, 80], baseline_start=DAYS[1], baseline_end=DAYS[5])
    for key in ("slots", "actual", "baseline", "districts"):
        q = _build_diagnostic_query("fault_" + key, {}, params, ExtractedSlots(), {}, "", "mysql")
        rows = execute("REG-C8 " + key, q["sql"], q["params"]["params"])
        evidence[key] = {"rows": rows, "window": q["window"]}
    facts = FaultMissingOperator().compute(evidence, {})["facts"]
    for key, target in [("piled_missing_rate_pct", 17.53), ("full_grid_missing_rate_pct", 3.12),
                        ("full_observed_missing_rate_pct", 16.86), ("window_deviation_pct", -10.86),
                        ("actual_window_avg_kw", 184043.22), ("baseline_window_avg_kw", 206474.23)]:
        check("REG-C8 " + key, facts.get(key), target)
    check("REG-C8 districts", [(r["district"], r["missing_power_count"]) for r in facts["top_missing_districts"]],
          [("浦东新区", 3400), ("嘉定区", 1092), ("闵行区", 887)])


def verify(repo, mysql):
    def query(metric, **conditions):
        spec = standard_spec(dict(metric=metric, **conditions), DAY)
        compiled = compile_queryspec(spec)
        result = validate_sql_ast(compiled.sql)
        if not result.allowed:
            raise AssertionError(result.reason)
        sql, values = result.rewritten_sql, compiled.params
        if mysql:
            from app.agents.hive.mysql_ro import _bind_sql_params
            sql, values = _bind_sql_params(sql, values)
        return repo.fetch_all(sql, values)

    errors = []
    checks = 0

    def check(label, actual, expected, tolerance=0.000001):
        nonlocal checks
        checks += 1
        if isinstance(expected, (float, int)) and actual is not None:
            ok = math.isclose(float(actual), expected, rel_tol=0, abs_tol=tolerance)
        else:
            ok = actual == expected
        print("PASS" if ok else "FAIL", label, actual, flush=True)
        if not ok:
            errors.append((label, expected))

    history = HistoryService(repo=repo)
    for i, (metric, expected) in enumerate([("pile_count", 56708), ("capacity_kw", 7176144),
                                            ("avg_charge_load_kw", 100607.28467261905)], 1):
        value = query(metric, date_range=WEEK)[0][metric]
        check(f"REV-A{i}", value, expected, .005 if i == 3 else .0001)
    peak = query("peak_load_kw", date=DAY, district=YP)[0]
    check("REV-A4 value", peak["peak_load_kw"], 35399.3, .005)
    check("REV-A4 slot", peak["slot"], 75)
    for label, metric, threshold, expected, dates, scope in [
        ("REV-A5", "veh_count", 1000, 238, dict(date=DAY), "cumulative"),
        ("REV-A6", "energy_kwh", 5000, 238, dict(date_range=WEEK), "cumulative"),
        ("REG-C6", "load_ratio", .01, 233, dict(date_range=WEEK), "any_day"),
    ]:
        row = query(metric, **dates, district=YP, count_of="grid_id", op=">", threshold=threshold, threshold_scope=scope)
        check(label, row[0]["grid_count"], expected)
    point = query("charge_load_kw", district=YP, date=DAY, slot=73)[0]
    check("REG-G1", (str(point["date"]), point["slot"], point["district"]), (DAY, 73, YP))
    check("REG-E1", point["charge_load_kw"], 29803.1, .005)
    panel = history.get_heatmap(DAY, "charge_load_kw", slot=73)["points"]
    check("P1 panel", len(panel), 5000)
    check("P1 Yangpu", math.fsum(p["value"] for p in panel if p["district"] == YP and p["value"] is not None),
          29803.1, .005)
    check("P1 focus", next(p["value"] for p in panel if p["grid_id"] == "125_120"), 138.8, .005)
    street = [float(query("charge_load_kw", date=d, district=YP, street="长海路街道", slot=73)[0]["charge_load_kw"])
              for d in DAYS[1:]]
    check("REG-A1 current", street[-1], 4777, .005)
    check("REG-A1 baseline", math.fsum(street[:-1]) / 5, 5526.2, .005)
    for label, count, criteria, expected in [
        ("REG-H1", 5, dict(district="浦东新区", date=DAY),
         [("张江镇", 41174.03), ("高桥镇", 33063.38), ("三林镇", 29742.85), ("康桥镇", 27354.73), ("高东镇", 25599.28)]),
        ("REG-H2", 10, dict(date_range=WEEK), [("桃浦镇", 495763.03), ("长海路街道", 466909.95)]),
    ]:
        ranking = query("energy_kwh", **criteria, group_by=["district", "street"], intent="ranking", top_n=count)
        check(label + " size", len(ranking), count)
        dates = dict(from_date=WEEK[0], to_date=DAY) if "date_range" in criteria else {}
        points = history.get_heatmap(DAY, "energy_kwh", **dates)["points"]
        check(label + " map size", len(points), 28110)
        sums = Counter()
        for p in points:
            if p["value"] is not None:
                sums[p["district"], p["street"]] += p["value"]
        for n, r in enumerate(ranking):
            key = r["district"], r["street"]
            check(f"{label} map rank {n + 1}", sums[key], float(r["energy_kwh"]), .0051)
            if n < len(expected):
                check(f"{label} name {n + 1}", key[1], expected[n][0])
                # Independently check cents as displayed. Raw map totals are compared above.
                raw = r["energy_kwh"]
                stable = round(raw, 8) if isinstance(raw, float) else raw
                shown = Decimal(str(stable)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                check(f"{label} kWh {n + 1}", shown, Decimal(str(expected[n][1])))
    if mysql:
        verify_live_metrics(repo, check)
    print(f"Checked {checks}, failed {len(errors)}")
    if errors:
        raise AssertionError(f"Failed checks and expected values {errors}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysql", action="store_true", help="Use only the local MySQL read account")
    options = parser.parse_args()
    repository = local_readonly() if options.mysql else memory_projection()
    try:
        verify(repository, options.mysql)
    except Exception as exc:
        if not options.mysql or isinstance(exc, AssertionError):
            raise
        # Avoid printing any credentials, server labels or driver diagnostics.
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        raise SystemExit(f"Local read failed ({type(exc).__name__}, code={code})") from None
    finally:
        repository.close()
