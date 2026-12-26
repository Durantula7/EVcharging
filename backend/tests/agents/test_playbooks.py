"""Comprehensive unit tests for BE-M3: 4 restricted tools, chart builder, and 4 analysis playbooks."""

from __future__ import annotations

import asyncio
import json
import math
import sys
import unittest
from pathlib import Path
from typing import Any, Sequence

import sqlglot
from sqlglot import exp

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.chart import (  # noqa: E402
    build_table_and_spec,
    legacy_chart,
    sanitize_rows,
    sanitize_value,
)
from app.agents.guard import validate_sql_ast  # noqa: E402
from app.agents.hive.mysql_ro import (  # noqa: E402
    DataSourceTimeoutError,
    DataSourceUnavailableError,
)
from app.agents.lexicon import extract_slots  # noqa: E402
from app.agents.playbooks import (  # noqa: E402
    PLAYBOOK_REGISTRY,
    list_playbooks,
    match_playbook,
)
from app.agents.playbooks.data_quality import (  # noqa: E402
    ADS_QUALITY_SQL,
    DISTRICT_MISSING_RANK_SQL,
    SLOT_MISSING_DIST_SQL,
)
from app.agents.playbooks.fault_window import (  # noqa: E402
    BASELINE_CURVE_SQL,
    DISTRICT_DEVIATION_SQL,
    WINDOW_MISSING_SQL,
)
from app.agents.playbooks.realtime_risk import (  # noqa: E402
    OFFLINE_CITY_SLOT_SQL,
    OFFLINE_DISTRICT_SLOT_SQL,
    OFFLINE_GRID_SLOT_SQL,
    compute_next_windows,
)
from app.agents.playbooks.supply_gap import (  # noqa: E402
    DISTRICT_HIGH_GAP_SQL,
    PILED_IDLE_CANDIDATES_SQL,
    TOP_GAP_GRIDS_DISTRICT_SQL,
    TOP_GAP_GRIDS_SQL,
)
from app.agents.tools import (  # noqa: E402
    ForecastLookupTool,
    HBaseLookupTool,
    HiveQueryTool,
    RealtimeStatsTool,
    build_default_tool_registry,
)
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.schemas.chat import ChartSpec, ResultTable  # noqa: E402


def _assert_no_nan_or_inf(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float at {path}: {obj}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan_or_inf(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_nan_or_inf(item, f"{path}[{idx}]")


class FakePorts:
    """In-memory DataSourcePorts double with configurable failure & mismatch modes."""

    def __init__(
        self,
        *,
        fail_select: Exception | None = None,
        fail_hbase: Exception | None = None,
        fail_realtime: Exception | None = None,
        fail_forecast: Exception | None = None,
        rt_date: str = "2026-09-07",
        rt_slot: int = 72,
        rt_load_kw: float = 190.0,
        rt_provisional: bool = False,
        offline_street_slots: list[int] | None = None,
        offline_load_kw: float = 175.0,
    ) -> None:
        self.fail_select = fail_select
        self.fail_hbase = fail_hbase
        self.fail_realtime = fail_realtime
        self.fail_forecast = fail_forecast
        self.rt_date = rt_date
        self.rt_slot = rt_slot
        self.rt_load_kw = rt_load_kw
        self.rt_provisional = rt_provisional
        self.offline_street_slots = offline_street_slots
        self.offline_load_kw = offline_load_kw
        self.select_calls: list[tuple[str, str, Any]] = []
        self.forecast_calls: list[tuple[str, dict[str, Any]]] = []

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        self.select_calls.append((engine, sql, params))
        if self.fail_select is not None:
            raise self.fail_select

        sql_l = sql.lower()
        # Playbook 1: baseline inner-sum-outer-avg query
        if "slot_load_kw" in sql_l and "avg(" in sql_l:
            rows = [
                {"slot": s, "baseline_load_kw": 100000.0 + s * 500.0}
                for s in range(1, 97)
            ]
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel", data_time="2026-09-02..2026-09-06", mode="real", elapsed_ms=4.2)

        # Playbook 1: district deviation in fault window
        if "actual_window_load_kw" in sql_l:
            rows = [
                {"district": "浦东新区", "actual_window_load_kw": 320000.0, "baseline_window_load_kw": 410000.0, "missing_power_count": 2100},
                {"district": "杨浦区", "actual_window_load_kw": 150000.0, "baseline_window_load_kw": 185000.0, "missing_power_count": 980},
                {"district": "闵行区", "actual_window_load_kw": 210000.0, "baseline_window_load_kw": 230000.0, "missing_power_count": 720},
            ]
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel, cpw_app.dim_grid", data_time="2026-09-07", mode="real", elapsed_ms=5.1)

        # Playbook 1: window missing_power count
        if "total_grid_slots" in sql_l:
            rows = [
                {"slot": s, "missing_power_count": 850 + (s - 69) * 5, "total_grid_slots": 5000}
                for s in range(69, 81)
            ]
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel", data_time="2026-09-07", mode="real", elapsed_ms=3.0)

        # Playbook 1: 09-07 96-slot actual curve (via compile_queryspec)
        if "from `dws_panel`" in sql_l or ("from dws_panel" in sql_l and "charge_load_kw" in sql_l and "group by" in sql_l and "missing_power" not in sql_l):
            if "date = :p1 and slot = :p2" in sql_l:
                return PortQueryResult(
                    rows=[{"date": self.rt_date, "slot": self.rt_slot, "charge_load_kw": self.offline_load_kw, "veh_count": 1200, "charging_veh_count": 80, "grid_count": 50}],
                    source="cpw_app.dws_panel",
                    data_time=self.rt_date,
                    mode="real",
                    elapsed_ms=2.0,
                )
            rows = []
            for s in range(1, 97):
                val = 100000.0 + s * 500.0
                if 69 <= s <= 80:
                    val -= 28000.0  # dip in fault window
                rows.append({"slot": s, "charge_load_kw": val})
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel", data_time="2026-09-07", mode="real", elapsed_ms=3.5)

        # Playbook 2: ads_quality 3 missing rates
        if "ads_quality" in sql_l:
            rows = [
                {
                    "date": "2026-09-07",
                    "metric_key": "outage_missing_rate_all",
                    "numerator": 10519,
                    "denominator": 337320,
                    "metric_value": 0.031184,
                    "unit": "ratio",
                    "source_table": "dws_panel",
                    "note": "有桩缺测占全量位置比例",
                },
                {
                    "date": "2026-09-07",
                    "metric_key": "outage_missing_rate_all_observed",
                    "numerator": 56878,
                    "denominator": 337320,
                    "metric_value": 0.168617,
                    "unit": "ratio",
                    "source_table": "dws_panel",
                    "note": "全量网格实际缺测率",
                },
                {
                    "date": "2026-09-07",
                    "metric_key": "outage_missing_rate_piled",
                    "numerator": 10519,
                    "denominator": 60000,
                    "metric_value": 0.175317,
                    "unit": "ratio",
                    "source_table": "dws_panel",
                    "note": "有桩网格缺测率",
                },
            ]
            return PortQueryResult(rows=rows, source="cpw_app.ads_quality", data_time="2026-09-07", mode="real", elapsed_ms=2.1)

        # Playbook 2: district missing ranking
        if "missing_power_count" in sql_l and "dim_grid" in sql_l:
            rows = [
                {"district": "浦东新区", "missing_power_count": 3100, "total_count": 96000, "missing_rate": 0.0323},
                {"district": "杨浦区", "missing_power_count": 1450, "total_count": 48000, "missing_rate": 0.0302},
                {"district": "闵行区", "missing_power_count": 1120, "total_count": 52000, "missing_rate": 0.0215},
            ]
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel, cpw_app.dim_grid", data_time="2026-09-07", mode="real", elapsed_ms=3.3)

        # Playbook 2: slot missing distribution
        if "missing_power_count" in sql_l and "group by slot" in sql_l:
            rows = [
                {
                    "slot": s,
                    "missing_power_count": 880 if 69 <= s <= 80 else 12,
                    "missing_vehicle_count": 5,
                    "missing_pile_count": 2,
                    "total_count": 5000,
                    "missing_rate": (880 / 5000) if 69 <= s <= 80 else (12 / 5000),
                }
                for s in range(1, 97)
            ]
            return PortQueryResult(rows=rows, source="cpw_app.dws_panel", data_time="2026-09-07", mode="real", elapsed_ms=2.9)

        # Playbook 3: piled idle candidates
        if "ads_grid_heatmap" in sql_l and "idle_score" in sql_l:
            rows = [
                {"grid_id": "201_301", "district": "奉贤区", "street": "南桥镇", "idle_score": 98.4, "pile_count": 24, "load_ratio": 0.002},
                {"grid_id": "202_302", "district": "崇明区", "street": "城桥镇", "idle_score": 97.1, "pile_count": 16, "load_ratio": 0.003},
            ]
            return PortQueryResult(rows=rows, source="cpw_app.ads_grid_gap, cpw_app.dim_grid, cpw_app.ads_grid_heatmap", data_time="2026-09-07", mode="real", elapsed_ms=3.2)

        # Playbook 3: district high-gap count
        if "high_gap_grid_count" in sql_l:
            rows = [
                {"district": "浦东新区", "high_gap_grid_count": 42, "avg_gap_score": 71.5},
                {"district": "闵行区", "high_gap_grid_count": 28, "avg_gap_score": 68.4},
                {"district": "杨浦区", "high_gap_grid_count": 19, "avg_gap_score": 66.2},
            ]
            return PortQueryResult(rows=rows, source="cpw_app.ads_grid_gap, cpw_app.dim_grid", data_time="2026-09-07", mode="real", elapsed_ms=2.4)

        # Playbook 3: top N gap grids
        if "ads_grid_gap" in sql_l:
            rows = [
                {
                    "grid_id": f"10{i}_20{i}",
                    "district": "浦东新区" if i % 2 == 0 else "杨浦区",
                    "street": "张江镇" if i % 2 == 0 else "长海路街道",
                    "lng": 121.50 + i * 0.005,
                    "lat": 31.25 + i * 0.005,
                    "gap_score": 92.5 - i * 2.1,
                    "idle_score": 12.0 + i,
                    "demand_score": 88.0 - i * 1.5,
                    "supply_score": 15.0 + i * 2.0,
                    "pressure_score": 84.0 - i * 1.2,
                }
                for i in range(10)
            ]
            return PortQueryResult(rows=rows, source="cpw_app.ads_grid_gap, cpw_app.dim_grid", data_time="2026-09-07", mode="real", elapsed_ms=2.6)

        # Generic select test (including NaN sanitization test)
        if "ads_kpi" in sql_l:
            return PortQueryResult(
                rows=[{"date": "2026-09-07", "energy_kwh": 2465487.45, "load_ratio": float("nan")}],
                source="cpw_app.ads_kpi",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.5,
            )

        return PortQueryResult(rows=[], source="cpw_app", data_time=None, mode="real", elapsed_ms=1.0)

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        if self.fail_hbase is not None:
            raise self.fail_hbase
        return PortQueryResult(
            rows=[
                {
                    "date": "2026-09-07",
                    "grid_id": grid_id,
                    "district": "杨浦区",
                    "street": "长海路街道",
                    "avg_charge_load_kw": 82.4,
                    "load_ratio": 0.08,
                }
            ],
            source="HBase 未启用，回退 MySQL (cpw_app.ads_grid_heatmap)",
            data_time="2026-09-07",
            mode="real",
            elapsed_ms=2.3,
        )

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
    ) -> PortQueryResult:
        if self.fail_hbase is not None:
            raise self.fail_hbase
        if daily:
            return PortQueryResult(
                rows=[{"date": date, "district": district, "street": street, "energy_kwh": 35000.0}],
                source="HBase 未启用，回退 MySQL (cpw_app.ads_street_daily)",
                data_time=date,
                mode="real",
                elapsed_ms=1.8,
            )
        slots = self.offline_street_slots if self.offline_street_slots is not None else [self.rt_slot]
        rows = [
            {
                "date": date,
                "slot": s,
                "charge_load_kw": self.offline_load_kw,
                "veh_count": 320,
                "charging_veh_count": 24,
            }
            for s in slots
        ]
        return PortQueryResult(
            rows=rows,
            source="HBase 未启用，回退 MySQL (cpw_app.dws_panel)",
            data_time=date,
            mode="real",
            elapsed_ms=2.7,
        )

    async def realtime_read(
        self,
        kind: RealtimeReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        if self.fail_realtime is not None:
            raise self.fail_realtime
        if kind == "rules":
            return PortQueryResult(
                rows=[{"rule_id": "R-OVERLOAD", "threshold": 0.05, "unit": "ratio", "level": "p0", "enabled": True}],
                source="cpw_app.rt_rule_config",
                data_time="2026-09-07T17:45:00+08:00",
                mode="real",
                elapsed_ms=1.0,
            )
        return PortQueryResult(
            rows=[
                {
                    "date": self.rt_date,
                    "slot": self.rt_slot,
                    "window_start": f"{self.rt_date} 17:45:00",
                    "window_end": f"{self.rt_date} 18:00:00",
                    "charge_load_kw": self.rt_load_kw,
                    "veh_count": 350,
                    "charging_veh_count": 28,
                    "online_pile_count": 60,
                    "stale": False,
                    "updated_at": f"{self.rt_date} 18:00:01",
                    "provisional": self.rt_provisional,
                }
            ],
            source="cpw_app.rt_grid_15min",
            data_time=f"{self.rt_date} 17:45:00",
            mode="real",
            elapsed_ms=2.0,
        )

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        self.forecast_calls.append((kind, dict(filters or {})))
        if self.fail_forecast is not None:
            raise self.fail_forecast
        flt = filters or {}
        d = str(flt.get("date") or "2026-09-07")
        from_slot = int(flt.get("from_slot") or flt.get("slot") or 73)
        horizon = int(flt.get("horizon") or 4)
        rows = [
            {
                "grid_id": "125_120",
                "district": flt.get("district") or "杨浦区",
                "street": flt.get("street") or "长海路街道",
                "target_date": d,
                "target_slot": from_slot,
                "predicted_charge_load_kw": 130.0,
                "capacity_kw": 100.0,
                "predicted_charging_veh_count": 6.0,
                "pile_count": 10,
                "model_name": "grid_slot_mean",
                "placeholder": False,
                "source_note": "历史同段均值基线",
            },
            {
                "grid_id": "125_121",
                "district": flt.get("district") or "杨浦区",
                "street": flt.get("street") or "长海路街道",
                "target_date": d,
                "target_slot": min(96, from_slot + min(1, max(0, horizon - 1))),
                "predicted_charge_load_kw": 50.0,
                "capacity_kw": 100.0,
                "predicted_charging_veh_count": 9.0,
                "pile_count": 10,
                "model_name": "grid_slot_mean",
                "placeholder": False,
                "source_note": "历史同段均值基线",
            },
            {
                "grid_id": "125_122",
                "district": flt.get("district") or "杨浦区",
                "street": flt.get("street") or "长海路街道",
                "target_date": d,
                "target_slot": min(96, from_slot + min(2, max(0, horizon - 1))),
                "predicted_charge_load_kw": 40.0,
                "capacity_kw": 100.0,
                "predicted_charging_veh_count": 2.0,
                "pile_count": 10,
                "model_name": "grid_slot_mean",
                "placeholder": False,
                "source_note": "历史同段均值基线",
            },
        ]
        return PortQueryResult(
            rows=rows,
            source="cpw_app.dws_panel (grid_slot_mean 历史同段均值基线)",
            data_time=d,
            mode="real",
            elapsed_ms=3.1,
        )


class ToolsContractAndExecutionTests(unittest.TestCase):
    def test_hive_query_tool_ast_revalidation_params_and_nan_sanitization(self) -> None:
        ports = FakePorts()
        tool = HiveQueryTool(ports=ports)
        self.assertEqual(tool.input_schema["properties"]["params"]["type"], ["array", "object"])
        self.assertEqual(tool.source_status(), "ready")

        # Unsafe SQL must be rejected BEFORE calling ports.select
        rejected = tool.execute({"sql": "SELECT * FROM mysql.user"})
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rows"], [])
        self.assertEqual(len(ports.select_calls), 0)

        # Object params + NaN sanitization
        res_obj = tool.execute({"sql": "SELECT date, energy_kwh, load_ratio FROM ads_kpi WHERE date = :p1", "params": {"p1": "2026-09-07"}})
        self.assertEqual(res_obj["status"], "ok")
        self.assertEqual(res_obj["tables"], ["ads_kpi"])
        self.assertIsNone(res_obj["rows"][0]["load_ratio"])
        _assert_no_nan_or_inf(res_obj)

        # Array params + execute() works inside an active event loop
        async def run_inside_loop() -> dict[str, Any]:
            return tool.execute({"sql": "SELECT date, energy_kwh FROM ads_kpi WHERE date = :p1", "params": ["2026-09-07"]})

        res_arr = asyncio.run(run_inside_loop())
        self.assertEqual(res_arr["status"], "ok")
        self.assertEqual(res_arr["row_count"], 1)

    def test_hive_query_unavailable_and_timeout_no_fabricated_rows(self) -> None:
        unavail_tool = HiveQueryTool(ports=FakePorts(fail_select=DataSourceUnavailableError("MySQL 1045")))
        res_u = unavail_tool.execute({"sql": "SELECT date, energy_kwh FROM ads_kpi LIMIT 5"})
        self.assertEqual(res_u["status"], "unavailable")
        self.assertEqual(res_u["rows"], [])
        self.assertEqual(res_u["row_count"], 0)
        _assert_no_nan_or_inf(res_u)

        timeout_tool = HiveQueryTool(ports=FakePorts(fail_select=DataSourceTimeoutError("Timeout >10s")))
        res_t = timeout_tool.execute({"sql": "SELECT date, energy_kwh FROM ads_kpi LIMIT 5"})
        self.assertEqual(res_t["status"], "timeout")
        self.assertEqual(res_t["rows"], [])

    def test_hbase_lookup_scope_validation_and_mysql_fallback_provenance(self) -> None:
        tool = HBaseLookupTool(ports=FakePorts())
        missing_grid = tool.execute({"lookup_type": "grid_latest"})
        self.assertEqual(missing_grid["status"], "missing_scope")
        self.assertIn("grid_id", missing_grid["missing_fields"])

        missing_street = tool.execute({"lookup_type": "street_15min", "district": "杨浦区"})
        self.assertEqual(missing_street["status"], "missing_scope")
        self.assertEqual(set(missing_street["missing_fields"]), {"street", "date"})

        ok_grid = tool.execute({"lookup_type": "grid_latest", "grid_id": "125_120"})
        self.assertEqual(ok_grid["status"], "ok")
        self.assertTrue(ok_grid["fallback_used"])
        self.assertIn("HBase 未启用，回退 MySQL", ok_grid["source"])

    def test_realtime_and_forecast_tools_expanded_schemas_and_thresholds(self) -> None:
        ports = FakePorts()
        rt_tool = RealtimeStatsTool(ports=ports)
        self.assertIn("timeseries", rt_tool.input_schema["properties"]["query"]["enum"])
        rt_res = rt_tool.execute({"query": "overview", "district": "杨浦区"})
        self.assertEqual(rt_res["status"], "ok")
        self.assertEqual(rt_res["date"], "2026-09-07")
        self.assertEqual(rt_res["slot"], 72)
        self.assertTrue(rt_res["connected"])
        self.assertFalse(rt_res["stale"])

        fc_tool = ForecastLookupTool(ports=ports)
        self.assertIn("heatmap", fc_tool.input_schema["properties"]["query"]["enum"])
        self.assertIn("grid", fc_tool.input_schema["properties"]["query"]["enum"])
        fc_res = fc_tool.execute({"query": "alerts", "date": "2026-09-07", "from_slot": 73, "horizon": 4})
        self.assertEqual(fc_res["status"], "ok")
        self.assertEqual(fc_res["model_name"], "grid_slot_mean")
        self.assertEqual(fc_res["baseline_note"], "历史同段均值基线")
        self.assertFalse(fc_res["placeholder"])
        risks_by_grid = {w["grid_id"]: w["risk"] for w in fc_res["warnings"]}
        self.assertEqual(risks_by_grid["125_120"], "overload")  # 130 > 100 * 0.9
        self.assertEqual(risks_by_grid["125_121"], "queue")     # 9 > 10 * 0.8
        self.assertNotIn("125_122", risks_by_grid)

    def test_default_registry_source_status_never_throws(self) -> None:
        registry = build_default_tool_registry()
        for name, tool in registry.items():
            status = tool.source_status()
            self.assertIn(status, ("ready", "unavailable", "placeholder", "mock"), name)


class ChartBuilderTests(unittest.TestCase):
    def test_sanitize_and_build_table_and_legacy_chart(self) -> None:
        self.assertIsNone(sanitize_value(float("nan")))
        self.assertIsNone(sanitize_value(float("inf")))
        self.assertIsNone(sanitize_value(float("-inf")))

        rows = sanitize_rows(
            [
                {"slot": 69, "series": "实际负荷", "charge_load_kw": 120.0},
                {"slot": 69, "series": "基线负荷", "charge_load_kw": float("nan")},
            ]
        )
        self.assertIsNone(rows[1]["charge_load_kw"])

        table, spec = build_table_and_spec(
            rows,
            title="双曲线对比",
            unit="kW",
            mark_hint="line",
            x_field="slot",
            y_field="charge_load_kw",
            color_field="series",
            highlights=[{"field": "slot", "from": 69, "to": 80, "label": "故障窗口 17:00-20:00"}],
        )
        ResultTable.model_validate(table)
        ChartSpec.model_validate(spec)

        ctype, chart = legacy_chart(table, spec)
        self.assertEqual(ctype, "line")
        assert chart is not None
        self.assertEqual(len(chart["series"]), 2)
        self.assertEqual(chart["points"][0]["time_label"], "17:00")
        _assert_no_nan_or_inf(chart)

        # Single & bar_horizontal & none compatibility
        kpi_t, kpi_s = build_table_and_spec([{"grid_id": "125_120", "charge_load_kw": 138.8}], title="单格负荷", unit="kW")
        self.assertEqual(legacy_chart(kpi_t, kpi_s)[0], "single")

        bar_t, bar_s = build_table_and_spec(
            [{"district": "浦东新区", "pile_count": 100}, {"district": "杨浦区", "pile_count": 80}],
            title="区排名",
            unit="根",
        )
        self.assertEqual(legacy_chart(bar_t, bar_s)[0], "bar_horizontal")

        empty_t, empty_s = build_table_and_spec([], title="空结果")
        self.assertEqual(legacy_chart(empty_t, empty_s), ("none", None))


class PlaybooksTests(unittest.TestCase):
    def test_all_playbook_sqls_pass_ast_guard_and_baseline_subquery_shape(self) -> None:
        static_sqls = [
            BASELINE_CURVE_SQL,
            WINDOW_MISSING_SQL,
            DISTRICT_DEVIATION_SQL,
            ADS_QUALITY_SQL,
            SLOT_MISSING_DIST_SQL,
            DISTRICT_MISSING_RANK_SQL,
            TOP_GAP_GRIDS_SQL.format(limit=10),
            TOP_GAP_GRIDS_DISTRICT_SQL.format(limit=10),
            DISTRICT_HIGH_GAP_SQL,
            PILED_IDLE_CANDIDATES_SQL,
            OFFLINE_CITY_SLOT_SQL,
            OFFLINE_DISTRICT_SLOT_SQL,
            OFFLINE_GRID_SLOT_SQL,
        ]
        for sql in static_sqls:
            res = validate_sql_ast(sql)
            self.assertTrue(res.allowed, f"AST guard rejected playbook SQL: {res.reason} | {sql}")

        # Verify inner-sum-outer-avg AST structure of BASELINE_CURVE_SQL
        tree = sqlglot.parse_one(BASELINE_CURVE_SQL, read="mysql")
        subqueries = list(tree.find_all(exp.Subquery))
        self.assertEqual(len(subqueries), 1)
        inner = subqueries[0].this
        self.assertIsInstance(inner, exp.Select)
        self.assertTrue(any(isinstance(n, exp.Sum) for e in inner.expressions for n in e.walk()))
        inner_group_cols = {c.name.lower() for c in inner.args["group"].find_all(exp.Column)}
        self.assertEqual(inner_group_cols, {"date", "slot"})
        self.assertTrue(any(isinstance(n, exp.Avg) for e in tree.expressions for n in e.walk()))

    def test_playbook_1_fault_window(self) -> None:
        self.assertEqual(len(PLAYBOOK_REGISTRY), 4)
        self.assertEqual(len(list_playbooks()), 4)

        q = "9月7日傍晚负荷为何异常"
        pb = match_playbook(q, extract_slots(q))
        self.assertIsNotNone(pb)
        assert pb is not None
        self.assertEqual(pb.playbook_id, "fault_window")

        res = pb.run(q, extract_slots(q), ports=FakePorts())
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.chart_spec["mark"], "line")
        self.assertEqual(res.chart_spec["encoding"]["color"], "series")
        self.assertEqual(res.chart_spec["highlights"][0]["from"], 69)
        self.assertEqual(res.chart_spec["highlights"][0]["to"], 80)
        self.assertEqual(res.facts["fault_window"], [69, 80])
        self.assertGreater(res.facts["window_missing_total"], 0)
        self.assertLess(res.facts["window_deviation_kw"], 0)

        ctype, chart = legacy_chart(res.table, res.chart_spec)
        self.assertEqual(ctype, "line")
        assert chart is not None
        self.assertEqual({s["name"] for s in chart["series"]}, {"实际负荷", "基线负荷"})
        _assert_no_nan_or_inf(res)
        json.dumps(res.table, ensure_ascii=False, allow_nan=False)

    def test_playbook_2_data_quality(self) -> None:
        q = "数据缺测情况如何"
        pb = match_playbook(q, extract_slots(q))
        self.assertIsNotNone(pb)
        assert pb is not None
        self.assertEqual(pb.playbook_id, "data_quality")

        res = pb.run(q, extract_slots(q), ports=FakePorts())
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.chart_spec["mark"], "bar")
        self.assertIn("table", res.chart_spec["alternatives"])
        self.assertEqual(res.chart_spec["highlights"][0]["from"], 69)
        self.assertEqual(res.chart_spec["highlights"][0]["to"], 80)
        self.assertEqual(len(res.facts["quality_metrics"]), 3)
        for qm in res.facts["quality_metrics"]:
            self.assertIsNotNone(qm["numerator"])
            self.assertIsNotNone(qm["denominator"])
        _assert_no_nan_or_inf(res)

    def test_playbook_3_supply_gap(self) -> None:
        q = "哪里最该扩容"
        pb = match_playbook(q, extract_slots(q))
        self.assertIsNotNone(pb)
        assert pb is not None
        self.assertEqual(pb.playbook_id, "supply_gap")

        res = pb.run(q, extract_slots(q), ports=FakePorts())
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.chart_spec["mark"], "bar_horizontal")
        self.assertIn("scatter", res.chart_spec["alternatives"])
        self.assertEqual(len(res.table["rows"]), 10)
        self.assertEqual(res.link["grid_id"], res.table["rows"][0]["grid_id"])
        self.assertTrue(all("demand_score" in r and "supply_score" in r for r in res.table["rows"]))
        self.assertGreater(len(res.facts["idle_candidates"]), 0)
        _assert_no_nan_or_inf(res)

    def test_playbook_4_realtime_risk_aligned_and_mismatched_and_midnight(self) -> None:
        q = "这里最新完整窗口和历史同一时段差多少，下一时段哪些网格可能过载"
        ctx = {"district": "杨浦区", "street": "长海路街道", "date": "2026-09-07"}
        pb = match_playbook(q, extract_slots(q), ctx)
        self.assertIsNotNone(pb)
        assert pb is not None
        self.assertEqual(pb.playbook_id, "realtime_risk")

        # 1. Aligned windows -> delta computed accurately
        aligned_ports = FakePorts(rt_date="2026-09-07", rt_slot=72, rt_load_kw=190.0, offline_street_slots=[72], offline_load_kw=175.0)
        res_ok = pb.run(q, extract_slots(q), ctx, ports=aligned_ports)
        self.assertEqual(res_ok.status, "ok")
        self.assertTrue(res_ok.facts["window_aligned"])
        self.assertAlmostEqual(res_ok.facts["delta_kw"], 15.0)
        self.assertEqual(res_ok.facts["model_name"], "grid_slot_mean")
        self.assertEqual(res_ok.facts["baseline_note"], "历史同段均值基线")
        self.assertGreaterEqual(res_ok.facts["overload_count"], 1)
        self.assertGreaterEqual(res_ok.facts["queue_count"], 1)
        _assert_no_nan_or_inf(res_ok)

        # 2. Mismatched windows (offline missing slot 72, only has slot 71) -> MUST refuse subtraction
        mismatch_ports = FakePorts(rt_date="2026-09-07", rt_slot=72, rt_load_kw=190.0, offline_street_slots=[71], offline_load_kw=175.0)
        res_mismatch = pb.run(q, extract_slots(q), ctx, ports=mismatch_ports)
        self.assertFalse(res_mismatch.facts["window_aligned"])
        self.assertIsNone(res_mismatch.facts["delta_kw"])
        self.assertIsNone(res_mismatch.facts["delta_pct"])
        align_check = next(c for c in res_mismatch.checks if c["name"] == "window_alignment")
        self.assertFalse(align_check["passed"])
        self.assertIn("拒绝相减", res_mismatch.answer)
        _assert_no_nan_or_inf(res_mismatch)

        # 3. Provisional realtime window -> MUST refuse subtraction
        prov_ports = FakePorts(rt_date="2026-09-07", rt_slot=72, rt_load_kw=190.0, rt_provisional=True, offline_street_slots=[72])
        res_prov = pb.run(q, extract_slots(q), ctx, ports=prov_ports)
        self.assertFalse(res_prov.facts["window_aligned"])
        self.assertIsNone(res_prov.facts["delta_kw"])

        # 4. Midnight crossing (09-06 slot 95 -> 09-06 96, 09-07 1, 2, 3) vs boundary truncation (09-07 slot 95 -> 09-07 96 only)
        valid_mid, trunc_mid = compute_next_windows("2026-09-06", 95, horizon=4)
        self.assertEqual(valid_mid, [("2026-09-06", 96), ("2026-09-07", 1), ("2026-09-07", 2), ("2026-09-07", 3)])
        self.assertEqual(trunc_mid, [])

        valid_end, trunc_end = compute_next_windows("2026-09-07", 95, horizon=4)
        self.assertEqual(valid_end, [("2026-09-07", 96)])
        self.assertEqual(trunc_end, [("2026-09-08", 1), ("2026-09-08", 2), ("2026-09-08", 3)])

    def test_playbooks_unavailable_mysql_honest_no_fabricated_rows(self) -> None:
        down_ports = FakePorts(
            fail_select=DataSourceUnavailableError("MySQL connection refused"),
            fail_hbase=DataSourceUnavailableError("MySQL connection refused"),
            fail_realtime=DataSourceUnavailableError("MySQL connection refused"),
            fail_forecast=DataSourceUnavailableError("MySQL connection refused"),
        )
        for pb in PLAYBOOK_REGISTRY.values():
            res = pb.run(pb.trigger_examples[0], extract_slots(pb.trigger_examples[0]), ports=down_ports)
            self.assertEqual(res.status, "unavailable", pb.playbook_id)
            self.assertEqual(res.table["rows"], [], pb.playbook_id)
            self.assertEqual(res.table["row_count"], 0, pb.playbook_id)
            self.assertIn("不可用", res.answer, pb.playbook_id)
            _assert_no_nan_or_inf(res)


if __name__ == "__main__":
    unittest.main()
