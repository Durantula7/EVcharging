"""Replay the conversational checklist against isolated sessions and instrumented ports."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.agents.local_ports import SamplePorts
from app.agents.hive.mysql_ro import DataSourceTimeoutError


class ControlledPorts(SamplePorts):
    """Alter data availability only. The planner receives no scenario information."""

    def __init__(self, source: str):
        super().__init__("forecast_timeout" if source == "forecast_timeout" else "normal")
        self.source = source
        if source == "same_keys":
            # Compute the intersection from the underlying sample, including observed zeros.
            db = self.db
            db.execute("PRAGMA query_only=OFF")
            db.execute("""DELETE FROM dws_panel WHERE slot=79 AND date>='2026-09-02' AND grid_id IN (
              SELECT grid_id FROM dim_grid WHERE street='长海路街道'
            ) AND grid_id NOT IN (
              SELECT grid_id FROM dws_panel WHERE slot=79 AND date>='2026-09-02'
              AND missing_power=0 AND charge_load_kw IS NOT NULL GROUP BY grid_id HAVING count(DISTINCT date)=6
            )""")
            db.commit()
            db.execute("PRAGMA query_only=ON")

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        result = await super().select(engine, sql, params, timeout_s=timeout_s, limit=limit)
        rows = result["rows"]
        if self.source == "details_unavailable" and rows and "grid_id" in rows[0]:
            raise DataSourceTimeoutError("同期网格明细不可用")
        if self.source == "same_keys" and rows and "observed_count" in rows[0]:
            keys = [frozenset(r[0] for r in self.db.execute("""
                SELECT grid_id FROM dws_panel JOIN dim_grid USING(grid_id)
                WHERE street='长海路街道' AND date=? AND slot=79 AND missing_power=0 AND charge_load_kw IS NOT NULL
            """, (row["date"],))) for row in rows]
            result["verified_same_keys"] = bool(keys[0]) and len(set(keys)) == 1
        return result

    async def street_scan(self, district, street, date, *, daily=False, slot=None):
        if self.source == "no_hbase":
            await self._record("hbase", district=district, street=street, date=date)
            raise DataSourceTimeoutError("HBase 未接入")
        return await super().street_scan(district, street, date, daily=daily, slot=slot)


class MysqlTotals:
    """Exercise the real MySQL port with only the authorized aggregate projections."""

    version = "cpw_app"

    def __init__(self, settings):
        from app.agents.hive.mysql_ro import AgentPorts
        self.real = AgentPorts(settings=settings)
        self.calls = []

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        import sqlglot
        from sqlglot import exp

        parsed = sqlglot.parse_one(sql, read="mysql")
        tables = {t.name for t in parsed.find_all(exp.Table)}
        if engine != "mysql" or not tables or tables - {"ads_kpi", "ads_district_supply", "ads_street_daily"}:
            raise ValueError("联调仅允许已授权的 MySQL 汇总表")
        self.calls.append(dict(port=engine, sql=sql, params=params))
        result = await self.real.select(engine, sql, params, timeout_s=timeout_s, limit=limit)
        rows = result["rows"]
        if len(rows) > 5 or any(set(row) - {"date", "district", "street", "energy_kwh"} for row in rows):
            raise ValueError("结果超出授权汇总范围")
        return result


async def replay(cases, path, online, concurrency, mysql=False):
    from app.agents.llm import close_llm_client_pool, probe_json_mode, LLMClient
    from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
    from app.agents.settings import AgentSettings
    from app.agents.semantic.dimensions import StreetCache
    from scripts.p2_replay import REFERENCE
    from unittest.mock import patch

    settings = AgentSettings(**({} if online else {"llm_enabled": False}))
    if online:
        available = await probe_json_mode(LLMClient.from_settings(settings))
        if not available.json_mode_supported:
            raise RuntimeError(available.detail)
    limit = asyncio.Semaphore(concurrency)
    path.parent.mkdir(parents=True, exist_ok=True)

    async def run(case, file):
        async with limit:
            sid = uuid4().hex
            source = case["source"]
            if mysql:
                if source != "snapshot":
                    raise ValueError("仅允许项目快照对应的汇总题")
                ports = MysqlTotals(settings)
                source = "mysql"
            elif source == "snapshot":
                from scripts.p2_snapshot import make_snapshot_ports
                ports = make_snapshot_ports()
                if online:
                    # This checklist only needs city/day or district/street totals.
                    # Do not make raw grid data available in any model turn.
                    import sqlite3

                    def aggregates_only(action, table, column, database, trigger):
                        if action == sqlite3.SQLITE_READ and table not in {
                            "ads_kpi", "ads_street_daily", "ads_district_supply"
                        }:
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK

                    ports.db.set_authorizer(aggregates_only)
            else:
                ports = ControlledPorts(source)
            cache = StreetCache()
            agent = AgentOrchestrator(ports=ports, settings=settings, street_cache=cache)
            for turn_index, question in enumerate(case["messages"], 1):
                if case["id"] == "M05" and turn_index == 13:
                    agent = AgentOrchestrator(ports=ports, settings=settings, street_cache=StreetCache())
                cache = agent.street_cache
                ports.calls.clear()
                progress = []
                start = time.perf_counter()
                first = None
                with patch.object(cache, "refresh", wraps=cache.refresh) as refresh:
                    async for event in agent.stream_turn(ChatTurnRequest(contract_version=2,session_id=sid, message=question)):
                        if event["type"] == "progress":
                            progress.append(event["progress"])
                        if first is None and ((event.get("output") or {}).get("status") == "ok" or event["type"] == "final"):
                            first = round((time.perf_counter() - start) * 1000)
                elapsed = round((time.perf_counter() - start) * 1000)
                data = event.get("data", {})
                result = dict(case=case["id"], turn=turn_index, source=source, version=getattr(ports, "version", "SamplePorts"),
                              question=question, progress=progress,
                              calls=list(ports.calls), cache_refresh=refresh.call_count, first_ms=first,
                              ms=elapsed, usage=data.get("usage"),
                              meta=event.get("meta"), error=event.get("error"), data=data)
                if source == "sample":
                    result["reference"] = [[list(r) for r in ports.db.execute(sql)] for sql in REFERENCE]
                print(json.dumps(result, ensure_ascii=False, default=str), file=file, flush=True)
                print(case["id"], elapsed, question[:28], str(data.get("answer") or event.get("error"))[:100], flush=True)
            if not mysql:
                ports.db.close()

    with path.open("w", encoding="utf-8") as file:
        await asyncio.gather(*(run(case, file) for case in cases))
    await close_llm_client_pool()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online", action="store_true")
    parser.add_argument("--include-snapshot", action="store_true",
                        help="Also include local historical aggregates in online verification")
    parser.add_argument("--mysql-aggregates", action="store_true",
                        help="Use real read-only MySQL instead of snapshot for aggregate questions only")
    scenarios = parser.add_mutually_exclusive_group()
    scenarios.add_argument("--switch", action="store_true", help="Run the separate discussion / lookup / rewrite check")
    scenarios.add_argument("--continuity", action="store_true", help="Run multi-turn and agent routing scenarios on sample data")
    scenarios.add_argument("--extended", action="store_true", help="Run extended P2 sessions")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--cases", nargs="*")
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()
    checklist = "continuity.json" if args.continuity else "acceptance-40.json"
    if args.extended:
        checklist = "extended-questions.json"
    cases = json.loads((ROOT / "docs/p2-react" / checklist).read_text("utf-8"))["cases"]
    if args.switch:
        cases = [dict(id="switch", source="discussion", messages=[
            "假设 8 月 31 日充电量下降了 10%，有哪些可能原因？先别查。",
            "那就查这天上海的实际电量", "把刚才可能的原因缩成两句",
        ])]
    if args.mysql_aggregates:
        cases = [case for case in cases if case["source"] == "snapshot"]
    if args.online and not args.include_snapshot:
        cases = [case for case in cases if case["source"] != "snapshot"]
    if args.cases:
        cases = [case for case in cases if case["id"] in args.cases]
    if not cases:
        parser.error("没有符合筛选条件的验收场景，在线汇总题需显式启用 --include-snapshot")
    with tempfile.TemporaryDirectory() as folder:
        os.environ["CHAT_HISTORY_DB_PATH"] = str(Path(folder) / "acceptance.db")
        asyncio.run(replay(cases, args.out, args.online, max(1, args.concurrency), args.mysql_aggregates))
