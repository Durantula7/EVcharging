"""Source integrity checks with stub HBase transport and in-memory SQL tables."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agents.data_agent import run_data
from app.agents.local_ports import SamplePorts
from app.agents.query.strategies import inspect_coverage_node
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import OrderSpec, QuerySpec
from app.agents.semantic.metrics import requires_all_grid_traffic
from app.data_sources.hbase_repo import HBaseRepository
from infra.etl.load_hbase import _grid_15min_cells

DAY = "2026-09-07"


def test_loader_clears_stale_cells_and_keeps_zero():
    key, cells = _grid_15min_cells(dict(
        grid_id="100_160", date=DAY, slot=73, charge_load_kw=0, energy_kwh=0, missing_power=0,
        veh_count=53, charging_veh_count=0, missing_vehicle=0, pile_occupied=None, missing_pile=1,
    ))
    assert key == b"100_160|2026-09-07|73"
    assert cells["d:charge_load_kw"] == cells["d:energy_kwh"] == cells["d:charging_veh_count"] == "0"
    assert cells["d:veh_count"] == "53" and cells["d:pile_occupied"] == ""
    assert cells["d:missing_power"] == "0" and cells["d:missing_pile"] == "1"


@pytest.fixture
def grid_store(monkeypatch):
    """Read the legacy zero encoding and the new empty encoding through the real decoder."""
    rows = {}

    class Table:
        def row(self, key):
            return rows.get(key, {})

        def scan(self, *, row_prefix):
            return ((key, row) for key, row in rows.items() if key.startswith(row_prefix))

    def put(grid, slot=73, **fields):
        record = {"grid_id": grid, "date": DAY, "slot": slot, **fields}
        rows[f"{grid}|{DAY}|{slot:02d}".encode()] = {
            f"d:{k}".encode(): str(v).encode() for k, v in record.items()
        }

    repo = HBaseRepository(enabled=True)
    monkeypatch.setattr(repo, "_table", lambda name: Table())
    return repo, put


def test_absent_row_is_not_an_observed_zero(grid_store):
    repo, _ = grid_store
    rows = repo.scan_grid_15min("100_127", DAY, 73)
    assert rows == []
    ev = inspect_coverage_node({"goal": "grid_15min", "tool_name": "hbase_lookup", "rows": rows}, {})["evidence"]
    assert ev["coverage"]["missing_key"] and not ev["coverage"].get("missing_point")
    assert "装载" in ev["error"]


def test_unknown_quality_is_not_a_confirmed_gap_or_a_valid_reading(grid_store):
    repo, put = grid_store
    put("100_127", charge_load_kw=0, veh_count=172, missing_vehicle=0)
    rows = repo.scan_grid_15min("100_127", DAY, 73)
    assert rows[0]["charge_load_kw"] is None and rows[0]["veh_count"] == 172
    ev = inspect_coverage_node({
        "strategy": "tool_lookup", "goal": "grid_15min", "metric": "charge_load_kw",
        "tool_name": "hbase_lookup", "scope": {"grid_id": "100_127"},
        "window": {"date": DAY, "slot": 73}, "rows": rows,
    }, {})["evidence"]
    assert ev["status"] == "insufficient" and "标记" in ev["error"]
    assert not ev["coverage"].get("missing_point")


@pytest.mark.parametrize("grid,power,vehicles", [("100_160", 0, 53), ("125_120", 138.8, 165)])
def test_observed_zero_and_nonzero_survive_decoding(grid_store, grid, power, vehicles):
    repo, put = grid_store
    put(grid, charge_load_kw=power, missing_power=0, veh_count=vehicles, missing_vehicle=0)
    row, = repo.scan_grid_15min(grid, DAY, 73)
    assert (row["charge_load_kw"], row["veh_count"]) == (power, vehicles)


@pytest.mark.parametrize("encoded", ["0", ""])
def test_missing_power_masks_dependent_values_but_preserves_vehicles(grid_store, encoded):
    repo, put = grid_store
    put("100_127", charge_load_kw=encoded, energy_kwh=encoded, load_ratio="",
        missing_power=1, veh_count=172, missing_vehicle=0, capacity_kw=100)
    row, = repo.scan_grid_15min("100_127", DAY, 73)
    assert (row["veh_count"], row["capacity_kw"]) == (172, 100)
    assert (row["charge_load_kw"], row["energy_kwh"], row["load_ratio"]) == (None, None, None)


def test_missing_vehicle_and_pile_do_not_mask_valid_power(grid_store):
    repo, put = grid_store
    put("125_120", charge_load_kw=138.8, missing_power=0, veh_count=0, charging_veh_count=0,
        missing_vehicle=1, pile_occupied=0, missing_pile=1)
    row, = repo.scan_grid_15min("125_120", DAY, 73)
    assert row["charge_load_kw"] == 138.8
    assert (row["veh_count"], row["charging_veh_count"], row["pile_occupied"]) == (None, None, None)


def test_missing_power_point_is_not_an_observation(grid_store):
    repo, put = grid_store
    put("100_127", charge_load_kw=0, missing_power=1, veh_count=172, missing_vehicle=0)
    rows = repo.scan_grid_15min("100_127", DAY, 73)
    evidence = inspect_coverage_node({
        "strategy": "tool_lookup", "goal": "grid_15min", "metric": "charge_load_kw",
        "tool_name": "hbase_lookup", "scope": {"grid_id": "100_127"},
        "window": {"date": DAY, "slot": 73}, "rows": rows,
    }, {})["evidence"]
    assert evidence["status"] == "empty"
    assert evidence["coverage"]["missing_point"] is True
    assert evidence["coverage"].get("observed_count", 0) == 0


def test_grid_curve_keeps_real_zero_and_gap_separate(grid_store):
    repo, put = grid_store
    for slot in range(1, 97):
        put("100_127", slot, charge_load_kw=0 if slot in (72, 73) else 10, missing_power=int(slot == 73))
    rows = repo.scan_grid_15min("100_127", DAY)
    evidence = inspect_coverage_node({
        "strategy": "tool_lookup", "goal": "grid_curve", "metric": "charge_load_kw",
        "tool_name": "hbase_lookup", "scope": {"grid_id": "100_127"},
        "window": {"date": DAY}, "rows": rows,
    }, {})["evidence"]
    assert len(evidence["rows"]) == 96
    assert [r["charge_load_kw"] for r in evidence["rows"][71:74]] == [0, None, 10]
    assert evidence["coverage"]["missing_count"] == 1


@pytest.mark.parametrize("metric", ["avg_veh_count", "avg_charging_veh_count"])
def test_daily_grid_ranking_includes_grids_without_piles(metric):
    # The unpiled grid leads both rankings but has no 15-minute panel records.
    compiled = compile_queryspec(QuerySpec(
        intent="ranking", metrics=[metric], group_by=["grid_id"], date=DAY,
        order=OrderSpec(field=metric, direction="DESC"), limit=1,
    ))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE dws_panel(date, slot, grid_id, veh_count, charging_veh_count, missing_vehicle);
            INSERT INTO dws_panel VALUES ('2026-09-07', 73, '125_120', 10, 1, 0);
            CREATE TABLE ads_grid_heatmap(date, grid_id, avg_veh_count, avg_charging_veh_count, pile_count);
            INSERT INTO ads_grid_heatmap VALUES ('2026-09-07', '125_120', 10, 1, 18),
                                                ('2026-09-07', '135_166', 30, 5, 0);
        """)
        db.row_factory = sqlite3.Row
        winner, = db.execute(compiled.sql, compiled.params).fetchall()
        assert winner["grid_id"] == "135_166"
        assert winner[metric] == (30 if metric == "avg_veh_count" else 5)


@pytest.mark.parametrize("text", [
    "统计包含无桩网格在内的全市累计车流",
    "9月7日18点，28,110个网格共有多少充电车辆？",
    "全量网格的车流分时曲线",
])
def test_explicit_full_population_cannot_use_piled_panel(text):
    with closing((ports := SamplePorts()).db):
        decision = AsyncMock()
        ev, = asyncio.run(run_data({"objective": text}, {"ports": ports, "decide": decision}))
        decision.assert_not_awaited()
        assert not ports.calls and not ev["rows"] and "无桩" in ev["error"]


@pytest.mark.parametrize("text", [
    "9月7日全市车流量", "全部网格日均车流量排名", "不含无桩网格的车流总量", "全网格日均充电车数前十",
])
def test_supported_population_is_not_rejected(text):
    assert not requires_all_grid_traffic(text)


def test_traffic_counts_only_observed_cells_including_zero():
    with closing((ports := SamplePorts()).db) as db:
        db.execute("PRAGMA query_only=OFF")
        db.execute("UPDATE dws_panel SET missing_vehicle=1 WHERE date=? AND slot=73 AND grid_id='100_122'", (DAY,))
        db.execute("UPDATE dws_panel SET veh_count=0 WHERE date=? AND slot=73 AND grid_id='101_122'", (DAY,))
        db.execute("PRAGMA query_only=ON")
        plan = {"tool": "query_standard_metric", "arguments": {"metric": "veh_count", "date": DAY}}
        ev, = asyncio.run(run_data({"objective": "9月7日全市车流总量"}, {
            "ports": ports, "decide": AsyncMock(return_value=plan),
        }))
        assert ev["status"] == "ok", ev["error"]
        assert ev["semantic"]["population_scope"] == "piled_grids"
        assert ev["rows"] == [{"veh_count": 1785 * 96 - 10 - 11}]
        assert ev["coverage"]["observed_grid_slots"] == 51 * 96 - 1
        assert ev["coverage"]["total_grid_slots"] == 51 * 96


def test_repository_warms_connection_and_caches_table_handles(monkeypatch):
    import sys

    class FakeTable:
        def __init__(self, name):
            self.name = name
            self.rows = []

        def row(self, key):
            self.rows.append(key)
            return {}

    class FakeConnection:
        def __init__(self, *args, **kwargs):
            self.opened = False
            self.closed = False
            self.calls = []
            self.table_calls = 0

        def open(self):
            self.opened = True

        def tables(self):
            self.calls.append("tables")
            return [b"cpw:street_15min", b"cpw:grid_latest"]

        def table(self, name):
            self.table_calls += 1
            return FakeTable(name)

        def close(self):
            self.closed = True

    conn = FakeConnection()
    monkeypatch.setitem(sys.modules, "happybase", SimpleNamespace(Connection=lambda *a, **k: conn))
    repo = HBaseRepository(enabled=True, namespace="cpw")
    repo.warm()
    assert conn.opened is True and conn.calls == ["tables"] and conn.table_calls == 1
    assert repo.connected is True
    first, second = repo._table("street_15min"), repo._table("street_15min")
    assert first is second and conn.table_calls == 1
    assert first.rows == [b"__cpw_connection_warmup__"]
    repo.close()
    assert conn.closed is True and repo._tables == {} and repo.connected is False
