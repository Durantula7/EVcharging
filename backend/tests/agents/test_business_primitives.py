"""Restricted tool, chart and calendar boundary tests."""
from __future__ import annotations

import asyncio
import math
import sys
import unittest
from pathlib import Path
from typing import Any, Sequence


BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.chart import (  # noqa: E402
    build_table_and_spec,
    legacy_chart,
    sanitize_rows,
    sanitize_value,
)
from app.agents.hive.mysql_ro import (  # noqa: E402
    DataSourceTimeoutError,
    DataSourceUnavailableError,
)
from app.agents.analysis.windows import compute_next_windows  # noqa: E402
from app.agents.tools import (  # noqa: E402
    ForecastLookupTool,
    HBaseLookupTool,
    HiveQueryTool,
    RealtimeStatsTool,
    SqlQueryTool,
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
    def test_sql_query_tool_ast_revalidation_params_and_nan_sanitization(self) -> None:
        ports = FakePorts()
        self.assertIs(HiveQueryTool, SqlQueryTool)
        tool = SqlQueryTool(ports=ports)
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

    def test_sql_query_unavailable_and_timeout_no_fabricated_rows(self) -> None:
        unavail_tool = SqlQueryTool(ports=FakePorts(fail_select=DataSourceUnavailableError("MySQL 1045")))
        res_u = unavail_tool.execute({"sql": "SELECT date, energy_kwh FROM ads_kpi LIMIT 5"})
        self.assertEqual(res_u["status"], "unavailable")
        self.assertEqual(res_u["rows"], [])
        self.assertEqual(res_u["row_count"], 0)
        _assert_no_nan_or_inf(res_u)

        timeout_tool = SqlQueryTool(ports=FakePorts(fail_select=DataSourceTimeoutError("Timeout >10s")))
        res_t = timeout_tool.execute({"sql": "SELECT date, energy_kwh FROM ads_kpi LIMIT 5"})
        self.assertEqual(res_t["status"], "timeout")
        self.assertEqual(res_t["rows"], [])

    def test_hbase_lookup_rejects_an_implicit_mysql_substitution(self) -> None:
        tool = HBaseLookupTool(ports=FakePorts())
        missing_grid = tool.execute({"lookup_type": "grid_latest"})
        self.assertEqual(missing_grid["status"], "missing_scope")
        self.assertIn("grid_id", missing_grid["missing_fields"])

        missing_street = tool.execute({"lookup_type": "street_15min", "district": "杨浦区"})
        self.assertEqual(missing_street["status"], "missing_scope")
        self.assertEqual(set(missing_street["missing_fields"]), {"street", "date"})

        grid = tool.execute({"lookup_type": "grid_latest", "grid_id": "125_120"})
        self.assertEqual(grid["status"], "unavailable")
        self.assertEqual(grid["error_kind"], "source_mismatch")
        self.assertEqual(grid["rows"], [])
        self.assertIn("回退 MySQL", grid["source"])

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


class ForecastCalendarTests(unittest.TestCase):
    def test_next_windows_roll_over_at_midnight_and_preserve_uncovered_targets(self):
        valid_mid, trunc_mid = compute_next_windows("2026-09-06", 95, horizon=4)
        self.assertEqual(valid_mid, [("2026-09-06", 96), ("2026-09-07", 1), ("2026-09-07", 2), ("2026-09-07", 3)])
        self.assertEqual(trunc_mid, [])

        valid_end, trunc_end = compute_next_windows("2026-09-07", 95, horizon=4)
        self.assertEqual(valid_end, [("2026-09-07", 96)])
        self.assertEqual(trunc_end, [("2026-09-08", 1), ("2026-09-08", 2), ("2026-09-08", 3)])
