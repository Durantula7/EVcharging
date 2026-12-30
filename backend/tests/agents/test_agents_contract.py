"""Role C Agent contract tests aligned with 开发与协作指南.md v1.2 §7.1, §8.2, §10.6, §11.1."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class RoleCAgentContractTests(unittest.TestCase):
    def test_bounded_registry_of_four_source_adapters(self) -> None:
        from app.agents.tools import ForecastLookupTool
        from app.agents.tools import HBaseLookupTool
        from app.agents.tools import HiveQueryTool, SqlQueryTool
        from app.agents.orchestrator import AgentOrchestrator
        from app.agents.tools import RealtimeStatsTool
        from app.agents.tools import build_default_tool_registry

        registry = build_default_tool_registry()
        self.assertEqual(
            set(registry.keys()),
            {"sql_query", "hbase_lookup", "realtime_stats", "forecast_lookup"},
        )
        self.assertIsInstance(registry["sql_query"], SqlQueryTool)
        # Legacy import alias stays available without adding a fifth registry entry.
        self.assertIs(HiveQueryTool, SqlQueryTool)
        self.assertIsInstance(registry["hbase_lookup"], HBaseLookupTool)
        self.assertIsInstance(registry["realtime_stats"], RealtimeStatsTool)
        self.assertIsInstance(registry["forecast_lookup"], ForecastLookupTool)
        self.assertFalse(hasattr(AgentOrchestrator(), "tools"))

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
