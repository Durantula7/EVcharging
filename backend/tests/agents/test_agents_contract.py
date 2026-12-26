"""Role C Agent contract tests aligned with 开发与协作指南.md v1.2 §7.1, §8.2, §10.6, §11.1."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class RoleCAgentContractTests(unittest.TestCase):
    def test_five_subagent_packages_and_four_tools(self) -> None:
        from app.agents.forecast import ForecastLookupTool
        from app.agents.hbase import HBaseLookupTool
        from app.agents.hive import HiveQueryTool
        from app.agents.master import AgentOrchestrator
        from app.agents.realtime import RealtimeStatsTool
        from app.agents.tools import build_default_tool_registry

        registry = build_default_tool_registry()
        self.assertEqual(
            set(registry.keys()),
            {"hive_query", "hbase_lookup", "realtime_stats", "forecast_lookup"},
        )
        self.assertIsInstance(registry["hive_query"], HiveQueryTool)
        self.assertIsInstance(registry["hbase_lookup"], HBaseLookupTool)
        self.assertIsInstance(registry["realtime_stats"], RealtimeStatsTool)
        self.assertIsInstance(registry["forecast_lookup"], ForecastLookupTool)
        self.assertEqual(set(AgentOrchestrator().tools.keys()), set(registry.keys()))

    def test_v12_slot_formula_and_18_whitelist_tables(self) -> None:
        from app.agents.guard import WHITELIST_TABLES, validate_sql_ast
        from app.agents.lexicon import hour_to_slot, percent_to_ratio

        # v1.2 §11.1: 00:00->1, 17:00->69, 17:45->72, 18:00->73, 23:45->96
        self.assertEqual(hour_to_slot(0, 0), 1)
        self.assertEqual(hour_to_slot(17, 0), 69)
        self.assertEqual(hour_to_slot(17, 45), 72)
        self.assertEqual(hour_to_slot(18, 0), 73)
        self.assertEqual(hour_to_slot(18), 73)
        self.assertEqual(hour_to_slot(23, 45), 96)
        with self.assertRaises(ValueError):
            hour_to_slot(24, 0)
        self.assertAlmostEqual(percent_to_ratio(1.0), 0.01, places=6)

        # v1.2 §7.1 exact 18 whitelisted logical tables
        self.assertEqual(len(WHITELIST_TABLES), 18)
        for tbl in ("dim_grid_pile_profile", "dws_panel", "ads_pile_structure", "ads_quality"):
            self.assertIn(tbl, WHITELIST_TABLES)

        self.assertFalse(validate_sql_ast("SELECT * FROM ads_kpi; DROP TABLE ads_kpi;").allowed)
        self.assertFalse(validate_sql_ast("SELECT * FROM mysql.user").allowed)
        self.assertTrue(
            validate_sql_ast(
                "SELECT charge_load_kw FROM cpw_app.dws_panel WHERE grid_id='125_120' AND date='2026-09-07' AND slot=73 LIMIT 1"
            ).allowed
        )
        self.assertTrue(validate_sql_ast("SELECT\n  COUNT(*)\nFROM rt_alert\nWHERE created_at IS NOT NULL").allowed)
        self.assertTrue(validate_sql_ast("SELECT rule_id, updated_at FROM rt_rule_config").allowed)

    def test_chat_turn_response_includes_both_plan_and_trace(self) -> None:
        from app.schemas.chat import (
            ChatLink,
            ChatTurnData,
            ChatTurnRequest,
            ChatTurnResponse,
            PlanStep,
            SourceItem,
            TraceStep,
        )
        from app.schemas.common import Meta

        req = ChatTurnRequest(
            session_id="demo-1",
            message="网格 125_120 在 18 点的充电负荷是多少？",
            context={"date": "2026-09-07", "page": "history", "slot": 73},
        )
        self.assertEqual(req.session_id, "demo-1")

        resp = ChatTurnResponse(
            meta=Meta(source="cpw_app.dws_panel", mode="mock"),
            data=ChatTurnData(
                session_id="demo-1",
                turn_id="t1",
                intent="time",
                answer="该网格在 18:00 的充电负荷为 138.8 kW。",
                chart_type="single",
                chart={"title": "18:00 网格负荷", "unit": "kW", "rows": [{"label": "125_120", "value": 138.8}]},
                sources=[
                    SourceItem(
                        name="cpw_app.dws_panel",
                        source_type="mysql",
                        data_time="2026-09-07T18:00:00+08:00",
                        mode="mock",
                    )
                ],
                plan=[PlanStep(step=1, tool="hive_query", status="ok", summary="查询指定网格的分时负荷")],
                trace=[
                    TraceStep(
                        step=1,
                        tool="hive_query",
                        strategy="template",
                        status="ok",
                        elapsed_ms=12.0,
                        row_count=1,
                        source="cpw_app.dws_panel",
                        summary="命中一条记录",
                    )
                ],
                link=ChatLink(
                    page="history",
                    date="2026-09-07",
                    focus="杨浦区",
                    street="长海路街道",
                    grid_id="125_120",
                    slot=73,
                    metric="charge_load_kw",
                ),
            ),
        )
        dumped = resp.model_dump()
        self.assertEqual(dumped["data"]["plan"][0]["step"], 1)
        self.assertEqual(dumped["data"]["trace"][0]["strategy"], "template")
        self.assertEqual(dumped["data"]["link"]["grid_id"], "125_120")


if __name__ == "__main__":
    unittest.main()
