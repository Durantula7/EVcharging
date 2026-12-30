r"""Read-only P3/P4 checks against the configured course MySQL snapshot.

At repository root run
    .\.venv\Scripts\python.exe -B docs\p2-redesign\experiments\live_read.py

Use --require-full-replay after a tagged 96-window run has ended. No model,
chat history, DDL, writes, broker or external HTTP endpoint is used. A port
read counts the business operation, not its internal metadata SQL statements.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "backend"))

from app.agents.business.actions import run_business
from app.agents.hive.mysql_ro import AgentPorts
from app.agents.settings import AgentSettings
from app.agents.tools import build_default_tool_registry
from app.data_sources.mysql_repo import MySQLRepository
from app.services.realtime.stream import STATE_SQL, StreamCursor

DAY = "2026-09-07"
STREET = dict(district="杨浦区", street="长海路街道")
LOAD = "compare_realtime_load"
FC = "analyze_forecast_risk"


class Reads(AgentPorts):
    def __init__(self):
        super().__init__(AgentSettings(llm_enabled=False, hbase_enabled=False, hive_enabled=False))
        self.calls = []

    async def realtime_read(self, kind, filters=None):
        self.calls.append("realtime")
        return await super().realtime_read(kind, filters)

    async def forecast_read(self, kind, filters=None):
        self.calls.append("forecast")
        return await super().forecast_read(kind, filters)

    async def select(self, engine, *args, **kwargs):
        assert engine == "mysql"
        self.calls.append(engine)
        return await super().select(engine, *args, **kwargs)


def close(value, expected):
    return value is not None and math.isclose(value, expected, rel_tol=0., abs_tol=.005)


async def main(require_full):
    db = MySQLRepository(readonly=True)
    ports = Reads()
    reports = []
    cursor = StreamCursor.read(db.fetch_all(STATE_SQL))
    print(json.dumps(dict(run_id=cursor.run_id, finished=cursor.finished, heartbeat=cursor.updated,
                          tagged_windows=len(cursor.final) if cursor.run_id else None), default=str))

    async def case(label, name, **params):
        ports.calls.clear()
        cfg = dict(ports=ports, tools=build_default_tool_registry(ports), settings=ports.settings,
                   turn_id=label, window_cache={})
        args = dict(objective=label, source={"exclude": ["hive", "hbase"]}, **params)
        parts = await run_business(name, args, cfg)
        part = parts[-1]
        ev = part["evidence"]
        out = part["finding"] or next(iter(ev.values()))
        window = next(iter(ev.values()), {}).get("window", {})
        report = dict(case=label, status=out["status"], reads=list(ports.calls), slot=window.get("slot"),
                      state=window.get("stream_state"), stale=window.get("stale"), run_id=window.get("run_id"),
                      error=out.get("error") or None)
        reports.append(report)
        return report, out

    live, actual = await case("latest", LOAD, scope=STREET, window_mode="latest")
    live["ok"] = live["reads"] == ["realtime"] and live["state"] in ("running", "completed", "stale")
    if actual["status"] == "ok":
        live["kw"] = actual["facts"]["current_value"]
        live["ok"] &= live["stale"] == (live["state"] == "stale")
    else:
        live["ok"] = False

    for slot in (6, 73, 96):
        row, result = await case(f"fixed_{slot}", LOAD, scope=dict(date=DAY, slot=slot),
                                 metric="veh_count", window_mode="fixed")
        if result["status"] == "empty" and live["status"] == "ok" and slot > live["slot"]:
            row.update(ok=not require_full and row["reads"] == ["realtime"], skipped="not reached")
            continue
        row["ok"] = row["status"] == "ok" and row["slot"] == slot and row["reads"] == ["realtime"]
        if row["ok"]:
            rt = result["rows"][0]
            off = db.fetch_one(
                "SELECT SUM(veh_count) veh, COUNT(veh_count) n, SUM(charge_load_kw) kw, "
                "SUM(charging_veh_count) charging FROM dws_panel WHERE date=%s AND slot=%s", (DAY, slot))
            row.update(vehicles=rt["veh_count"], valid=result["facts"]["observed_count"],
                       kw=rt["charge_load_kw"], charging=rt["charging_veh_count"])
            row["ok"] &= (row["valid"] == off["n"] and close(row["kw"], off["kw"])
                          and abs(row["vehicles"] - off["veh"]) < .0001
                          and abs(row["charging"] - off["charging"]) < .0001)

    if live["status"] == "ok" and not live["stale"]:
        for policy in ("daily", "common"):
            row, result = await case(policy, LOAD, scope=STREET, window_mode="latest", sample_policy=policy)
            facts = result["facts"]
            row.update({k: facts.get(k) for k in ("current_value", "baseline_value", "change_pct", "common_count")})
            row["ok"] = result["status"] == "ok" and row["reads"] == (
                ["realtime", "mysql"] + (["mysql"] if policy == "common" else []))

    for exp, scope, expected in (
        ("rolling", STREET, (37, 40, 5980.37, 6574.63, 4777.)),
        ("blind", STREET, (37, 40, 5934.15, 6523.82, 4777.)),
        ("rolling", {"district": "浦东新区"}, (1327, 1606, 26530.93, 32438.14, 22408.8)),
    ):
        row, result = await case("point_" + exp + scope["district"], FC, method="series", experiment=exp,
                                 scope=dict(scope, date=DAY, slot=73))
        point = (result["rows"] or [{}])[0]
        values = [point.get(k) for k in ("valid_count", "expected_count", "paired_predicted_kw",
                                        "forecast_total_kw", "actual_kw")]
        row.update(values=values, batch=point.get("batch_id"), model=point.get("model_name"))
        row["ok"] = (row["reads"] == ["forecast"] and point.get("experiment") == exp
                     and bool(row["batch"]) and all(close(a, b) for a, b in zip(values, expected)))

    for exp, scope, expected in (("blind", STREET, [3760, 3840]), ("rolling", {}, [462735, 480000])):
        row, result = await case("curve_" + exp, FC, method="series", experiment=exp, scope=dict(scope, date=DAY))
        row["paired"] = [result["coverage"].get(k) for k in ("valid_count", "expected_count")]
        row["ok"] = len(result["rows"]) == 96 and row["paired"] == expected and row["reads"] == ["forecast"]

    for exp in ("rolling", "blind"):
        row, result = await case("risk_" + exp, FC, method="risk", experiment=exp,
                                 scope=dict(STREET, date=DAY, slot=73))
        facts = result["facts"]
        row.update({k: facts.get(k) for k in ("model_experiment", "grid_count", "overload_count",
                                               "queue_count", "overload_threshold", "queue_threshold")})
        row["ok"] = (row["reads"] == ["forecast"] and facts.get("target_slots") == [73]
                     and row["model_experiment"] == exp and row["grid_count"] == 40
                     and row["overload_count"] == 0 and row["queue_count"] == 1
                     and row["overload_threshold"] == .9 and row["queue_threshold"] == .8)

    after = StreamCursor.read(db.fetch_all(STATE_SQL))
    db.close()
    for item in reports:
        print(json.dumps(item, ensure_ascii=False, default=str))
    ok = all(r["ok"] for r in reports) and cursor.run_id == after.run_id
    if require_full:
        ok &= bool(cursor.run_id and cursor.finished and len(cursor.final) == 96 and live["slot"] == 96)
    print(json.dumps(dict(ok=ok, cases=len(reports), skipped=[r["case"] for r in reports if r.get("skipped")],
                          require_full_replay=require_full)))
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-full-replay", action="store_true")
    raise SystemExit(asyncio.run(main(parser.parse_args().require_full_replay)))
