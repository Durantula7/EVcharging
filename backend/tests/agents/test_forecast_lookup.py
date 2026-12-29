"""Forecast lookups use the backtest service and keep observations separate."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.hive.mysql_ro import AgentPorts  # noqa: E402
from app.agents.tools import ForecastLookupTool  # noqa: E402


class ForecastLookupTests(unittest.TestCase):
    def lookup(self, rows, **params):
        service = SimpleNamespace(agent_rows=Mock(return_value=rows))
        ports = AgentPorts()
        with (
            patch.dict(sys.modules, {"app.services.forecast.service": service}),
            patch.object(ports, "_execute_ro_sync", return_value=([{"grid_id": "125_120"}], 0.1)),
        ):
            result = ForecastLookupTool(ports=ports).execute({"date": "2026-09-07", **params})
        service.agent_rows.assert_called_once()
        return result, service.agent_rows.call_args.args[1]

    def test_service_risk_and_thresholds_override_defaults_and_end_at_midnight(self):
        cell = {
            "grid_id": "125_120", "slot": 95, "model_name": "ridge_direct",
            "predicted_charge_load_kw": 95.0, "capacity_kw": 100.0,
            "predicted_charging_veh_count": 7, "pile_count": 10,
            "overload_threshold": 0.98, "queue_threshold": 0.65, "risk": "queue",
        }
        result, params = self.lookup(
            [cell, {**cell, "slot": 96, "risk": "missing", "model_name": "grid_slot_mean"}],
            query="alerts", from_slot=95, horizon=4,
        )
        self.assertEqual((params["from_slot"], params["horizon"]), (95, 2))
        self.assertEqual(result["source"], "cpw_app.ads_forecast")
        self.assertEqual(result["target_slots"], [95, 96])
        self.assertEqual(result["model_name"], "ridge_direct / grid_slot_mean")
        self.assertEqual([w["rule_id"] for w in result["warnings"]], ["F-QUEUE"])
        self.assertEqual(result["queue_threshold"], 0.65)
        self.assertEqual(result["overload_threshold"], 0.98)
        self.assertEqual(result["rows"][1]["risk"], "missing")

    def test_signed_error_does_not_treat_zero_as_missing_or_missing_as_zero(self):
        rows = [
            {"slot": 73, "predicted_kw": 0, "actual_kw": 12},
            {"slot": 74, "predicted_kw": 8, "actual_kw": 0},
            {"slot": 75, "predicted_kw": 2, "actual_kw": None},
        ]
        result, _ = self.lookup(rows, query="series")
        self.assertEqual(result["source"], "cpw_app.ads_forecast_series")
        self.assertEqual([r["error_kw"] for r in result["rows"]], [-12.0, 8.0, None])
        result, _ = self.lookup(rows, query="series", slot=74)
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["rows"][0]["slot"], 74)

    def test_empty_grid_does_not_fabricate_a_baseline(self):
        result, params = self.lookup([], query="grid", slot=73, grid_id="125_120")
        self.assertEqual(params["horizon"], 1)
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["model_name"], "unknown")

    def test_training_day_can_never_be_its_own_baseline(self):
        ports = AgentPorts()
        with patch.object(ports, "_run_guarded_sql", new_callable=AsyncMock) as read:
            with self.assertRaises(ValueError):
                asyncio.run(ports._compute_grid_slot_mean_baseline("series", "2026-09-04", {}))
            read.assert_not_awaited()

    def test_fallback_series_averages_each_grid_before_summing_to_city(self):
        ports = AgentPorts()
        with patch.object(ports, "_execute_ro_sync", side_effect=[
            ([], 0.1), ([{"slot": 73, "predicted_kw": 120}], 0.2),
        ]) as read:
            result = asyncio.run(ports.forecast_read("series", {"date": "2026-09-07"}))
        sql, parameters = read.call_args.args
        self.assertIn("GROUP BY p.grid_id, p.slot", sql)
        self.assertIn("SUM(sub.slot_load_kw)", sql)
        self.assertEqual(parameters, {"p1": "2026-09-02", "p2": "2026-09-04"})
        self.assertIn("历史同段均值基线", result["source"])

    def test_rules_report_the_persisted_values(self):
        result, _ = self.lookup([
            {"rule_id": "F-OVERLOAD", "threshold": 0.97, "enabled": False},
            {"rule_id": "F-QUEUE", "threshold": 0.57, "enabled": True},
        ], query="rules")
        self.assertEqual(result["source"], "cpw_app.forecast_rules")
        self.assertEqual(result["overload_threshold"], 0.97)
        self.assertEqual(result["queue_threshold"], 0.57)
        self.assertFalse(result["rows"][0]["enabled"])


class ForecastQuestionTests(unittest.IsolatedAsyncioTestCase):
    async def ask(self, message, rows, source):
        import os
        import tempfile
        from app.agents.orchestrator import AgentOrchestrator
        from app.agents.settings import AgentSettings
        from app.agents.storage import reset_chat_history_store
        from app.schemas.chat import ChatTurnRequest

        forecast_read = AsyncMock(return_value={
            "rows": rows, "source": source, "data_time": "2026-09-07", "mode": "real", "elapsed_ms": 1,
        })
        ports = SimpleNamespace(forecast_read=forecast_read)
        with tempfile.TemporaryDirectory() as tmpdir:
            prev = os.environ.get("CHAT_HISTORY_DB_PATH")
            os.environ["CHAT_HISTORY_DB_PATH"] = str(Path(tmpdir) / "fc.db")
            reset_chat_history_store()
            try:
                orc = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
                resp = await orc.handle_turn(ChatTurnRequest(contract_version=2,session_id="fc-test", message=message))
                data = resp.data.model_dump()
            finally:
                reset_chat_history_store()
                if prev is None:
                    os.environ.pop("CHAT_HISTORY_DB_PATH", None)
                else:
                    os.environ["CHAT_HISTORY_DB_PATH"] = prev

        self.assertEqual(data["status"], "answered")
        card, = data["outputs"]
        self.assertEqual(card["status"], "ok")
        self.assertEqual(card["sources"][0]["name"], source)
        self.assertEqual(card["link"]["page"], "forecast")
        self.assertEqual(data["usage"]["reads"], 1)
        forecast_read.assert_awaited_once()
        return card, forecast_read.await_args.args

    async def test_compare_predictions_to_actuals_without_district_clarification(self):
        data, (kind, filters) = await self.ask(
            "对比9月7日18点全市预测负荷和实际负荷",
            [{"slot": 73, "model_name": "ridge_direct", "predicted_kw": 110, "actual_kw": 125}],
            "cpw_app.ads_forecast_series",
        )
        self.assertEqual(kind, "series")
        self.assertEqual(filters["slot"], 73)
        self.assertIn("18:00", data["answer"])
        self.assertIn("-15.00 kW", data["answer"])

    async def test_uppercase_metrics_use_the_evaluation_table(self):
        data, (kind, _) = await self.ask(
            "全市 WAPE、MAE、RMSE 是多少？",
            [{"model_name": "ridge_direct", "wape": 0.15, "mae_kw": 13, "rmse_kw": 17,
              "baseline_wape": 0.20, "valid_count": 1274}],
            "cpw_app.ads_forecast_metrics",
        )
        self.assertEqual(kind, "overview")
        self.assertIn("WAPE 15.00%", data["answer"])
        self.assertIn("20.00%", data["answer"])

    async def test_grid_series_retains_scope_and_ignores_unobserved_slots(self):
        data, (kind, filters) = await self.ask(
            "网格125_120预测与实际负荷曲线",
            [{"slot": 72, "model_name": "ridge_direct", "predicted_kw": 105, "actual_kw": None},
             {"slot": 73, "model_name": "ridge_direct", "predicted_kw": 110, "actual_kw": 0}],
            "cpw_app.ads_forecast",
        )
        self.assertEqual(kind, "series")
        self.assertEqual((filters["scope"], filters["id"]), ("grid", "125_120"))
        self.assertEqual(data["chart_type"], "line")
        self.assertIn("1 个有效时段", data["answer"])
        self.assertIn("+110.00 kW", data["answer"])

    async def test_forecast_rule_query_does_not_route_to_realtime(self):
        data, (kind, _) = await self.ask(
            "预测告警规则阈值是多少？",
            [{"rule_id": "F-OVERLOAD", "threshold": 0.72, "enabled": False}],
            "cpw_app.forecast_rules",
        )
        self.assertEqual(kind, "rules")
        self.assertIn("72.00%", data["answer"])
        self.assertIn("停用", data["answer"])
