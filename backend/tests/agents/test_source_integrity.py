"""Stage 0 source checks. Only the HBase transport and the input tables are fixtures."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from app.agents.query.strategies import inspect_coverage_node
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import OrderSpec, QuerySpec
from app.data_sources.hbase_repo import HBaseRepository

DAY = "2026-09-07"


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
    assert repo.scan_grid_15min("100_127", DAY, 73) == []


@pytest.mark.parametrize("grid,power,vehicles", [("100_160", 0, 53), ("125_120", 138.8, 165)])
def test_observed_zero_and_nonzero_survive_decoding(grid_store, grid, power, vehicles):
    repo, put = grid_store
    put(grid, charge_load_kw=power, missing_power=0, veh_count=vehicles, missing_vehicle=0)
    row, = repo.scan_grid_15min(grid, DAY, 73)
    assert (row["charge_load_kw"], row["veh_count"]) == (power, vehicles)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Legacy zeros and empty cells ignore missing_power")
@pytest.mark.parametrize("encoded", ["0", ""])
def test_missing_power_masks_dependent_values_but_preserves_vehicles(grid_store, encoded):
    repo, put = grid_store
    put("100_127", charge_load_kw=encoded, energy_kwh=encoded, load_ratio="",
        missing_power=1, veh_count=172, missing_vehicle=0, capacity_kw=100)
    row, = repo.scan_grid_15min("100_127", DAY, 73)
    assert (row["veh_count"], row["capacity_kw"]) == (172, 100)
    assert (row["charge_load_kw"], row["energy_kwh"], row["load_ratio"]) == (None, None, None)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Vehicle and pile flags are ignored")
def test_missing_vehicle_and_pile_do_not_mask_valid_power(grid_store):
    repo, put = grid_store
    put("125_120", charge_load_kw=138.8, missing_power=0, veh_count=0, charging_veh_count=0,
        missing_vehicle=1, pile_occupied=0, missing_pile=1)
    row, = repo.scan_grid_15min("125_120", DAY, 73)
    assert row["charge_load_kw"] == 138.8
    assert (row["veh_count"], row["charging_veh_count"], row["pile_occupied"]) == (None, None, None)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Point coverage counts a missing legacy zero")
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


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Grid curve draws a false zero at missing slots")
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


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Grid daily rankings currently omit unpiled grids")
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
