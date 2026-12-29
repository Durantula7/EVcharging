"""Tests for P0 Forecast Missing-Table (MySQL 1146) historical same-slot mean auto-fallback."""

from __future__ import annotations

import asyncio
import math
import sys
import unittest
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymysql

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.hive.mysql_ro import (  # noqa: E402
    AgentPorts,
    DataSourceUnavailableError,
    MissingTableError,
)
from app.agents.business import run_business  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.agents.tools import ForecastLookupTool  # noqa: E402
from app.data_sources.mysql_repo import (  # noqa: E402
    FORECAST_MISSING_TABLE_NOTE,
    FORECAST_MISSING_TABLE_SOURCE,
    MySQLRepository,
    is_forecast_table_sql,
    is_mysql_missing_table_error,
)
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)


def _assert_no_nan_or_inf(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float at {path}: {obj}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan_or_inf(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_nan_or_inf(item, f"{path}[{idx}]")


class _Fake1146Ports:
    """Custom DataSourcePorts whose `forecast_read` raises MySQL 1146, while `select` serves historical `dws_panel`."""

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        sql_l = sql.lower()
        if "actual_kw" in sql_l:
            return PortQueryResult(
                rows=[
                    {"slot": 72, "predicted_kw": 180000.0, "actual_kw": 200000.0},
                    {"slot": 73, "predicted_kw": 190000.0, "actual_kw": 180000.0},
                ],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=2.0,
            )
        if "predicted_kw" in sql_l:
            return PortQueryResult(
                rows=[
                    {"slot": 72, "predicted_kw": 180000.0},
                    {"slot": 73, "predicted_kw": 190000.0},
                ],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=2.0,
            )
        if "predicted_charge_load_kw" in sql_l:
            return PortQueryResult(
                rows=[
                    {
                        "target_slot": 73,
                        "grid_id": "125_120",
                        "district": "杨浦区",
                        "street": "长海路街道",
                        "lng": 121.516325,
                        "lat": 31.324477,
                        "predicted_charge_load_kw": 135.0,
                        "predicted_charging_veh_count": 5.0,
                        "capacity_kw": 100.0,
                        "pile_count": 10,
                    },
                    {
                        "target_slot": 74,
                        "grid_id": "125_121",
                        "district": "杨浦区",
                        "street": "长海路街道",
                        "lng": 121.518,
                        "lat": 31.325,
                        "predicted_charge_load_kw": 45.0,
                        "predicted_charging_veh_count": 9.0,
                        "capacity_kw": 100.0,
                        "pile_count": 10,
                    },
                ],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=3.0,
            )
        return PortQueryResult(
            rows=[{"date": "2026-09-07", "slot": 72, "charge_load_kw": 175.0, "veh_count": 200, "charging_veh_count": 20, "grid_count": 50}],
            source="cpw_app.dws_panel",
            data_time="2026-09-07",
            mode="real",
            elapsed_ms=1.5,
        )

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        return PortQueryResult(rows=[], source="cpw_app.ads_grid_heatmap", data_time="2026-09-07", mode="real", elapsed_ms=1.0)

    async def street_scan(self, district: str, street: str, date: str, *, daily: bool = False) -> PortQueryResult:
        return PortQueryResult(
            rows=[{"date": date, "slot": 72, "charge_load_kw": 175.0}],
            source="HBase 未启用，回退 MySQL (cpw_app.dws_panel)",
            data_time=date,
            mode="real",
            elapsed_ms=1.5,
        )

    async def realtime_read(self, kind: RealtimeReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        return PortQueryResult(
            rows=[
                {
                    "date": "2026-09-07",
                    "slot": 72,
                    "window_start": "2026-09-07 17:45:00",
                    "window_end": "2026-09-07 18:00:00",
                    "charge_load_kw": 195.0,
                    "veh_count": 240,
                    "charging_veh_count": 25,
                    "online_pile_count": 50,
                    "stale": False,
                    "updated_at": "2026-09-07 18:00:01",
                }
            ],
            source="cpw_app.rt_grid_15min",
            data_time="2026-09-07 17:45:00",
            mode="real",
            elapsed_ms=1.5,
        )

    async def forecast_read(self, kind: ForecastReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        err = pymysql.err.ProgrammingError(1146, "Table 'cpw_app.ads_forecast' doesn't exist")
        raise DataSourceUnavailableError(f"MySQL 数据表不存在（errno=1146）: {err}") from err


class Forecast1146DetectionTests(unittest.TestCase):
    def test_is_mysql_missing_table_error_and_sql_matcher(self) -> None:
        raw_1146 = pymysql.err.ProgrammingError(1146, "Table 'cpw_app.ads_forecast' doesn't exist")
        self.assertTrue(is_mysql_missing_table_error(raw_1146))

        wrapped = DataSourceUnavailableError("MySQL 只读数据源连接失败（ProgrammingError）")
        wrapped.__cause__ = raw_1146
        self.assertTrue(is_mysql_missing_table_error(wrapped))

        text_only = RuntimeError("Error (1146): Table 'cpw_app.ads_forecast_metrics' doesn't exist")
        self.assertTrue(is_mysql_missing_table_error(text_only))

        self.assertFalse(is_mysql_missing_table_error(pymysql.err.OperationalError(1045, "Access denied")))
        self.assertFalse(is_mysql_missing_table_error(pymysql.err.OperationalError(2003, "Can't connect")))
        self.assertFalse(is_mysql_missing_table_error(pymysql.err.OperationalError(3024, "Query timeout")))

        self.assertTrue(is_forecast_table_sql("SELECT * FROM ads_forecast WHERE slot = 73"))
        self.assertTrue(is_forecast_table_sql("SELECT * FROM cpw_app.ads_forecast_series LIMIT 10"))
        self.assertTrue(is_forecast_table_sql("SELECT * FROM `ads_forecast_metrics` WHERE date = %s"))
        self.assertFalse(is_forecast_table_sql("SELECT * FROM dws_panel WHERE date = %s"))


class AgentPortsAndRepo1146FallbackTests(unittest.TestCase):
    def test_agent_ports_forecast_read_auto_fallbacks_on_mysql_1146(self) -> None:
        cfg = AgentSettings(_env_file=None)
        ports = AgentPorts(settings=cfg)
        executed_sqls: list[str] = []

        def fake_exec(sql: str, params=(), *, timeout_s: int = 10):
            executed_sqls.append(sql)
            sql_l = sql.lower()
            if "from ads_forecast" in sql_l:
                cause = pymysql.err.ProgrammingError(1146, "Table 'cpw_app.ads_forecast' doesn't exist")
                raise MissingTableError(f"MySQL 数据表不存在（errno=1146）: {cause}") from cause
            if "actual_kw" in sql_l:
                return [
                    {"slot": 72, "predicted_kw": 180000.0, "actual_kw": 200000.0},
                    {"slot": 73, "predicted_kw": 190000.0, "actual_kw": 180000.0},
                ], 2.0
            if "predicted_kw" in sql_l:
                return [
                    {"slot": 1, "predicted_kw": 26500.0},
                    {"slot": 73, "predicted_kw": 188000.0},
                ], 2.2
            return [
                {
                    "target_slot": 73,
                    "grid_id": "125_120",
                    "district": "杨浦区",
                    "street": "长海路街道",
                    "lng": 121.516325,
                    "lat": 31.324477,
                    "predicted_charge_load_kw": 135.0,
                    "predicted_charging_veh_count": 4.2,
                    "capacity_kw": 100.0,
                    "pile_count": 10,
                }
            ], 3.1

        async def run() -> None:
            with patch.object(ports, "_execute_ro_sync", side_effect=fake_exec):
                # 1. alerts / heatmap / grid -> ads_forecast 1146 -> grid_slot_mean baseline
                res_alerts = await ports.forecast_read("alerts", {"date": "2026-09-07", "from_slot": 73, "horizon": 4})
                self.assertEqual(res_alerts["mode"], "placeholder")
                self.assertEqual(res_alerts["source"], FORECAST_MISSING_TABLE_SOURCE)
                self.assertEqual(len(res_alerts["rows"]), 1)
                r0 = res_alerts["rows"][0]
                self.assertEqual(r0["model_name"], "grid_slot_mean")
                self.assertTrue(r0["placeholder"])
                self.assertEqual(r0["source_note"], FORECAST_MISSING_TABLE_NOTE)
                self.assertAlmostEqual(r0["predicted_charge_load_kw"], 135.0)

                # 2. series -> ads_forecast_series 1146 -> 96-slot historical curve
                res_series = await ports.forecast_read("series", {"date": "2026-09-07"})
                self.assertEqual(res_series["mode"], "placeholder")
                self.assertEqual(res_series["source"], FORECAST_MISSING_TABLE_SOURCE)
                self.assertEqual(len(res_series["rows"]), 2)
                self.assertEqual(res_series["rows"][0]["model_name"], "grid_slot_mean")
                self.assertTrue(res_series["rows"][0]["placeholder"])
                self.assertEqual(res_series["rows"][0]["source_note"], FORECAST_MISSING_TABLE_NOTE)

                # 3. overview -> ads_forecast_metrics 1146 -> real baseline WAPE/MAE/RMSE
                res_ov = await ports.forecast_read("overview", {"date": "2026-09-07"})
                self.assertEqual(res_ov["mode"], "placeholder")
                self.assertEqual(res_ov["source"], FORECAST_MISSING_TABLE_SOURCE)
                self.assertEqual(len(res_ov["rows"]), 1)
                ov = res_ov["rows"][0]
                self.assertEqual(ov["model_name"], "grid_slot_mean")
                self.assertTrue(ov["placeholder"])
                self.assertEqual(ov["source_note"], FORECAST_MISSING_TABLE_NOTE)
                self.assertEqual(ov["valid_count"], 2)
                self.assertAlmostEqual(ov["wape"], 30000.0 / 380000.0, places=5)
                self.assertAlmostEqual(ov["mae_kw"], 15000.0, places=2)

        asyncio.run(run())
        self.assertTrue(any("ads_forecast" in s for s in executed_sqls))
        self.assertTrue(any("dws_panel" in s for s in executed_sqls))

    def test_agent_ports_non_1146_error_still_raises(self) -> None:
        cfg = AgentSettings(_env_file=None)
        ports = AgentPorts(settings=cfg)
        with patch.object(
            ports,
            "_execute_ro_sync",
            side_effect=DataSourceUnavailableError("MySQL 只读数据源不可用（errno=1045）"),
        ):
            with self.assertRaises(DataSourceUnavailableError):
                asyncio.run(ports.forecast_read("alerts", {"date": "2026-09-07", "slot": 73}))

    def test_mysql_repo_fetch_all_auto_fallbacks_on_forecast_1146(self) -> None:
        repo = MySQLRepository(readonly=True)
        seen_sqls: list[str] = []

        class _FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql: str, params=()):
                seen_sqls.append(sql)
                if "ads_forecast" in sql.lower():
                    raise pymysql.err.ProgrammingError(1146, "Table 'cpw_app.ads_forecast' doesn't exist")
                self._rows = [
                    {
                        "target_slot": 73,
                        "grid_id": "125_120",
                        "district": "杨浦区",
                        "street": "长海路街道",
                        "lng": 121.516325,
                        "lat": 31.324477,
                        "predicted_charge_load_kw": 103.67,
                        "predicted_charging_veh_count": 7.0,
                        "capacity_kw": 1969.0,
                        "pile_count": 18,
                    }
                ]

            def fetchall(self):
                return self._rows

        class _FakeConn:
            def cursor(self):
                return _FakeCursor()

        @contextmanager
        def fake_connect(*, use_root: bool = False, autocommit: bool = True):
            yield _FakeConn()

        with patch.object(repo, "_connect", side_effect=fake_connect):
            rows = repo.fetch_all("SELECT * FROM ads_forecast WHERE data_date = %s", ("2026-09-07",))

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model_name"], "grid_slot_mean")
        self.assertTrue(rows[0]["placeholder"])
        self.assertEqual(rows[0]["source"], FORECAST_MISSING_TABLE_SOURCE)
        self.assertEqual(rows[0]["source_note"], FORECAST_MISSING_TABLE_NOTE)
        self.assertAlmostEqual(rows[0]["predicted_charge_load_kw"], 103.67)
        self.assertTrue(any("dws_panel" in s for s in seen_sqls))


class ForecastToolAndBusiness1146Tests(unittest.TestCase):
    def test_forecast_lookup_tool_degrades_on_1146_and_evaluates_warnings(self) -> None:
        tool = ForecastLookupTool(ports=_Fake1146Ports())

        res_alerts = tool.execute({"query": "alerts", "date": "2026-09-07", "from_slot": 73, "horizon": 4})
        self.assertEqual(res_alerts["status"], "ok")
        self.assertEqual(res_alerts["model_name"], "grid_slot_mean")
        self.assertTrue(res_alerts["placeholder"])
        self.assertEqual(res_alerts["mode"], "placeholder")
        self.assertEqual(res_alerts["source"], FORECAST_MISSING_TABLE_SOURCE)
        self.assertEqual(res_alerts["baseline_note"], FORECAST_MISSING_TABLE_NOTE)
        self.assertEqual(res_alerts["row_count"], 2)
        risks = {w["grid_id"]: w["risk"] for w in res_alerts["warnings"]}
        self.assertEqual(risks["125_120"], "overload")
        self.assertEqual(risks["125_121"], "queue")
        _assert_no_nan_or_inf(res_alerts)

        res_ov = tool.execute({"query": "overview", "date": "2026-09-07"})
        self.assertEqual(res_ov["status"], "ok")
        self.assertEqual(res_ov["model_name"], "grid_slot_mean")
        self.assertTrue(res_ov["placeholder"])
        self.assertEqual(res_ov["baseline_note"], FORECAST_MISSING_TABLE_NOTE)
        self.assertAlmostEqual(res_ov["rows"][0]["mae_kw"], 15000.0)
        _assert_no_nan_or_inf(res_ov)

    def test_missing_forecast_table_never_turns_a_placeholder_into_published_risk(self) -> None:
        from app.agents.local_ports import SamplePorts
        from app.agents.tools import build_default_tool_registry

        ports = SamplePorts()
        ports.forecast_read = _Fake1146Ports().forecast_read
        config = dict(turn_id="fallback", ports=ports, tools=build_default_tool_registry(ports),
                      settings=AgentSettings(_env_file=None, llm_enabled=False))
        try:
            items = asyncio.run(run_business(
                "analyze_forecast_risk", dict(objective="下一段过载风险", scope={"street": "长海路街道"}), config,
            ))
        finally:
            ports.db.close()
        item = items[0]
        self.assertEqual(item["evidence"]["latest"]["status"], "ok")
        self.assertNotEqual(item["evidence"]["forecast"]["status"], "ok")
        self.assertNotEqual(item["finding"]["status"], "ok")
        self.assertNotIn("overload_count", item["finding"]["facts"])
        _assert_no_nan_or_inf(item["finding"])


if __name__ == "__main__":
    unittest.main()
