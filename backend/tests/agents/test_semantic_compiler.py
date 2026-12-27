"""Unit tests for BE-M2: metrics, router, compiler (9 T07 golden SQLs), templates & parser."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sqlglot
from sqlglot import exp

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.guard import validate_sql_ast  # noqa: E402
from app.agents.lexicon import extract_slots  # noqa: E402
from app.agents.llm import LLMClient  # noqa: E402
from app.agents.semantic.compiler import CompiledQuery, compile_queryspec  # noqa: E402
from app.agents.semantic.dsl import FilterSpec, QuerySpec  # noqa: E402
from app.agents.semantic.metrics import METRIC_REGISTRY, REQUIRED_METRIC_KEYS  # noqa: E402
from app.agents.semantic.parser import parse_to_queryspec  # noqa: E402
from app.agents.semantic.router import route_query  # noqa: E402
from app.agents.templates import INTENT_TYPES, match_sql_template  # noqa: E402


def _norm_sql(sql: str) -> str:
    return sqlglot.parse_one(sql, read="mysql").sql(dialect="mysql", identify=True)


class MetricRegistryTests(unittest.TestCase):
    def test_all_16_metrics_and_nullif_ratio_guard(self) -> None:
        self.assertEqual(set(REQUIRED_METRIC_KEYS) - set(METRIC_REGISTRY.keys()), set())
        for key, mdef in METRIC_REGISTRY.items():
            if mdef.ratio_display:
                self.assertIn("NULLIF", mdef.formula.upper(), f"{key} formula must use NULLIF")
                for tbl, expr in {**mdef.table_exprs, **mdef.agg_table_exprs}.items():
                    if "/" in expr:
                        self.assertIn(
                            "NULLIF",
                            expr.upper(),
                            f"{key} on {tbl} must guard division with NULLIF: {expr}",
                        )


class RouterTests(unittest.TestCase):
    def test_coarsest_sufficient_table_selection(self) -> None:
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["pile_count"])).table,
            "dim_pile_info",
        )
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["piled_grid_count"], count_of="grid_id")).table,
            "dim_grid_pile_profile",
        )
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["grid_count"])).table,
            "dim_grid",
        )
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["energy_kwh"], date="2026-09-07")).table,
            "ads_kpi",
        )
        self.assertEqual(
            route_query(
                QuerySpec(intent="aggregate", metrics=["load_ratio"], group_by=["district"], date="2026-09-07")
            ).table,
            "ads_district_supply",
        )
        self.assertEqual(
            route_query(
                QuerySpec(intent="ranking", metrics=["energy_kwh"], group_by=["district", "street"], date="2026-09-07")
            ).table,
            "ads_street_daily",
        )
        self.assertEqual(
            route_query(
                QuerySpec(intent="aggregate", metrics=["avg_charge_load_kw"], group_by=["grid_id"], date="2026-09-07")
            ).table,
            "ads_grid_heatmap",
        )
        dws_route = route_query(
            QuerySpec(
                intent="time",
                metrics=["charge_load_kw"],
                filters=[FilterSpec(field="district", op="=", value="杨浦区")],
                date="2026-09-07",
                slot=73,
            )
        )
        self.assertEqual(dws_route.table, "dws_panel")
        self.assertEqual(dws_route.join_table, "dim_grid")
        self.assertEqual(
            route_query(QuerySpec(intent="ranking", metrics=["gap_score"], group_by=["grid_id"])).table,
            "ads_grid_gap",
        )
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["pile_count"], group_by=["group_key"])).table,
            "ads_pile_structure",
        )
        self.assertEqual(
            route_query(QuerySpec(intent="aggregate", metrics=["missing_rate"])).table,
            "ads_quality",
        )
        miss_dist_route = route_query(
            QuerySpec(
                intent="aggregate",
                metrics=["missing_rate"],
                group_by=["district"],
                filters=[FilterSpec(field="district", op="=", value="杨浦区")],
                date="2026-09-07",
            )
        )
        self.assertEqual(miss_dist_route.table, "dws_panel")
        self.assertEqual(miss_dist_route.join_table, "dim_grid")

        peak_grid_route = route_query(
            QuerySpec(
                intent="aggregate",
                metrics=["peak_load_kw"],
                group_by=["grid_id"],
                filters=[FilterSpec(field="grid_id", op="=", value="125_120")],
                date="2026-09-07",
            )
        )
        self.assertEqual(peak_grid_route.table, "dws_panel")
        self.assertIsNone(peak_grid_route.join_table)

    def test_peak_load_and_missing_rate_scoped_queries_compile_and_pass_guard(self) -> None:
        questions = (
            "杨浦区的峰值负荷是多少？",
            "各区峰值负荷排名",
            "杨浦区的缺测率是多少？",
            "网格 125_120 的峰值负荷是多少？",
        )
        for q in questions:
            slots = extract_slots(q)
            res = asyncio.run(parse_to_queryspec(q, slots, llm_client=LLMClient(enabled=False)))
            self.assertEqual(res.strategy, "template", f"Expected template for: {q}")
            self.assertIsNotNone(res.spec)
            compiled = compile_queryspec(res.spec)  # type: ignore[arg-type]
            self.assertIn("dws_panel", compiled.tables)
            g1 = validate_sql_ast(compiled.sql)
            self.assertTrue(g1.allowed, f"Guard rejected sql for {q}: {g1.reason}")
            g2 = validate_sql_ast(compiled.display_sql)
            self.assertTrue(g2.allowed, f"Guard rejected display_sql for {q}: {g2.reason}")

        miss_compiled = compile_queryspec(
            asyncio.run(
                parse_to_queryspec(
                    "杨浦区的缺测率是多少？",
                    extract_slots("杨浦区的缺测率是多少？"),
                    llm_client=LLMClient(enabled=False),
                )
            ).spec  # type: ignore[arg-type]
        )
        self.assertIn("NULLIF", miss_compiled.sql.upper())
        self.assertEqual(miss_compiled.tables, ["dws_panel", "dim_grid"])

    def test_asc_ranking_avoids_mysql_only_full_group_by_case_when(self) -> None:
        """Ascending aggregated ranking must emit native ORDER BY col ASC without CASE WHEN (prevents MySQL errno=1055)."""
        from app.agents.semantic.dsl import OrderSpec

        spec = QuerySpec(
            intent="ranking",
            metrics=["charge_load_kw"],
            group_by=["grid_id"],
            filters=[FilterSpec(field="grid_id", op="=", value="125_120")],
            date="2026-09-07",
            order=OrderSpec(field="charge_load_kw", direction="ASC"),
            limit=10,
        )
        compiled = compile_queryspec(spec)
        self.assertNotIn("CASE WHEN", compiled.sql.upper())
        self.assertNotIn("CASE WHEN", compiled.display_sql.upper())
        self.assertIn("ORDER BY `charge_load_kw` ASC", compiled.sql)
        guard = validate_sql_ast(compiled.sql)
        self.assertTrue(guard.allowed, guard.reason)
        self.assertNotIn("CASE WHEN", (guard.rewritten_sql or "").upper())

    def test_slot_valley_and_missing_slot_distribution_parse_and_compile(self) -> None:
        """'哪些时段' / '谷值' questions must group by slot instead of collapsing to daily aggregate."""
        q_valley = "网格 125_120 在 2026-09-07 的负荷谷值出现在哪些时段？"
        slots_v = extract_slots(q_valley)
        self.assertTrue(slots_v.time_explicit)
        self.assertFalse(slots_v.metric_ambiguous)
        res_v = asyncio.run(parse_to_queryspec(q_valley, slots_v, llm_client=LLMClient(enabled=False)))
        self.assertEqual(res_v.strategy, "template")
        self.assertIsNotNone(res_v.spec)
        assert res_v.spec is not None
        self.assertEqual(res_v.spec.group_by, ["slot"])
        self.assertEqual(res_v.spec.order.direction if res_v.spec.order else None, "ASC")
        comp_v = compile_queryspec(res_v.spec)
        self.assertIn("GROUP BY `slot`", comp_v.sql)
        self.assertIn("ORDER BY `charge_load_kw` ASC", comp_v.sql)
        self.assertNotIn("CASE WHEN", comp_v.sql.upper())
        self.assertTrue(validate_sql_ast(comp_v.sql).allowed)

        q_missing = "9月7日浦东新区3,400条缺测主要集中在哪些时段？"
        slots_m = extract_slots(q_missing)
        self.assertTrue(slots_m.time_explicit)
        res_m = asyncio.run(parse_to_queryspec(q_missing, slots_m, llm_client=LLMClient(enabled=False)))
        self.assertEqual(res_m.strategy, "template")
        self.assertIsNotNone(res_m.spec)
        assert res_m.spec is not None
        self.assertEqual(res_m.spec.group_by, ["slot"])
        self.assertEqual(res_m.spec.order.direction if res_m.spec.order else None, "DESC")
        comp_m = compile_queryspec(res_m.spec)
        self.assertEqual(comp_m.tables, ["dws_panel", "dim_grid"])
        self.assertIn("GROUP BY `dws_panel`.`slot`", comp_m.sql)
        self.assertIn("ORDER BY `missing_rate` DESC", comp_m.sql)
        self.assertTrue(validate_sql_ast(comp_m.sql).allowed)

        # Ensure whole-day curve remains full 96-slot time intent (no LIMIT 10)
        q_curve = "网格 125_120 在 2026-09-07 全天各时段的充电负荷曲线是怎样的？"
        res_c = asyncio.run(parse_to_queryspec(q_curve, extract_slots(q_curve), llm_client=LLMClient(enabled=False)))
        self.assertIsNotNone(res_c.spec)
        assert res_c.spec is not None
        self.assertEqual(res_c.spec.intent, "time")
        self.assertEqual(res_c.spec.group_by, ["slot"])
        self.assertIsNone(res_c.spec.limit)

        # Ensure spatial ranking mentioning "时段" still groups by district
        q_dist = "晚高峰时段充电负荷最高的5个区"
        res_d = asyncio.run(parse_to_queryspec(q_dist, extract_slots(q_dist), llm_client=LLMClient(enabled=False)))
        self.assertIsNotNone(res_d.spec)
        assert res_d.spec is not None
        self.assertEqual(res_d.spec.group_by, ["district"])
        self.assertEqual(res_d.spec.limit, 5)


class GoldenT07CompilerTests(unittest.TestCase):
    def _compile_question(self, question: str) -> CompiledQuery:
        slots = extract_slots(question)
        res = asyncio.run(parse_to_queryspec(question, slots, llm_client=LLMClient(enabled=False)))
        self.assertEqual(res.strategy, "template", f"Expected template for: {question}")
        self.assertIsNotNone(res.spec)
        return compile_queryspec(res.spec)  # type: ignore[arg-type]

    def test_all_9_t07_golden_sqls_and_guardrail_validation(self) -> None:
        cases = [
            (
                "上海市有多少根充电桩？",
                "SELECT COUNT(*) AS pile_count FROM dim_pile_info",
                {},
            ),
            (
                "有多少个有桩网格？",
                "SELECT COUNT(DISTINCT grid_id) AS piled_grid_count FROM dim_grid_pile_profile WHERE pile_count > :p1",
                {"p1": 0},
            ),
            (
                "充电桩最多的五个区是哪些？",
                "SELECT district, pile_count FROM ads_district_supply WHERE date = :p1 ORDER BY pile_count DESC LIMIT 5",
                {"p1": "2026-09-07"},
            ),
            (
                "日充电量最高的十个街道",
                "SELECT district, street, energy_kwh FROM ads_street_daily WHERE date = :p1 ORDER BY energy_kwh DESC LIMIT 10",
                {"p1": "2026-09-07"},
            ),
            (
                "杨浦区的日均负载率是多少？",
                "SELECT district, load_ratio FROM ads_district_supply WHERE date = :p1 AND district = :p2",
                {"p1": "2026-09-07", "p2": "杨浦区"},
            ),
            (
                "负载率超过1%的网格有多少个？",
                "SELECT COUNT(DISTINCT grid_id) AS grid_count FROM ads_grid_heatmap WHERE date = :p1 AND load_ratio > :p2",
                {"p1": "2026-09-07", "p2": 0.01},
            ),
            (
                "18点全市充电负荷是多少？",
                "SELECT SUM(charge_load_kw) AS charge_load_kw FROM dws_panel WHERE date = :p1 AND slot = :p2",
                {"p1": "2026-09-07", "p2": 73},
            ),
            (
                "哪一天日充电量最高？",
                "SELECT date, energy_kwh FROM ads_kpi ORDER BY energy_kwh DESC LIMIT 1",
                {},
            ),
            (
                "对比浦东新区和杨浦区的充电桩数",
                "SELECT district, pile_count FROM ads_district_supply WHERE date = :p1 AND district IN (:p2, :p3)",
                {"p1": "2026-09-07", "p2": "浦东新区", "p3": "杨浦区"},
            ),
        ]

        for question, expected_sql, expected_params in cases:
            compiled = self._compile_question(question)
            self.assertEqual(_norm_sql(compiled.sql), _norm_sql(expected_sql), f"SQL mismatch for {question}")
            self.assertEqual(compiled.params, expected_params, f"Params mismatch for {question}")
            self.assertIn("`", compiled.sql)
            self.assertNotIn(":p", compiled.display_sql)

            # Both parameterized SQL and literal-inlined display_sql MUST pass AST guard
            g1 = validate_sql_ast(compiled.sql)
            self.assertTrue(g1.allowed, f"Guard rejected sql for {question}: {g1.reason}")
            g2 = validate_sql_ast(compiled.display_sql)
            self.assertTrue(g2.allowed, f"Guard rejected display_sql for {question}: {g2.reason}")

            # templates.match_sql_template must return matching (sql, params_tuple)
            matched = match_sql_template(question)
            self.assertIsNotNone(matched)
            self.assertEqual(matched[0], compiled.sql)
            self.assertEqual(matched[1], tuple(expected_params.values()))

    def test_aggregated_ratio_compilation_uses_nullif_zero_guard(self) -> None:
        # Slot-level district load_ratio joins dws_panel + dim_grid and divides by NULLIF(SUM(capacity_kw), 0)
        spec = QuerySpec(
            intent="time",
            metrics=["load_ratio"],
            group_by=["district"],
            filters=[FilterSpec(field="district", op="=", value="杨浦区")],
            date="2026-09-07",
            slot=73,
        )
        compiled = compile_queryspec(spec)
        self.assertIn("NULLIF", compiled.sql.upper())
        self.assertIn("JOIN", compiled.sql.upper())
        self.assertEqual(compiled.tables, ["dws_panel", "dim_grid"])
        self.assertTrue(validate_sql_ast(compiled.sql).allowed)
        self.assertTrue(validate_sql_ast(compiled.display_sql).allowed)

        # AST contains Nullif node inside Div
        tree = sqlglot.parse_one(compiled.sql, read="mysql")
        self.assertTrue(any(isinstance(n, exp.Nullif) for n in tree.walk()))


class ParserLLMAndFallbackTests(unittest.TestCase):
    def test_intent_types_preserved(self) -> None:
        self.assertEqual(
            INTENT_TYPES,
            ("aggregate", "ranking", "filter", "time", "compare", "navigate"),
        )

    def test_llm_json_mode_low_confidence_and_invalid_fallback(self) -> None:
        async def run() -> None:
            # 1. Ambiguous/complex query triggers LLM JSON mode and validates QuerySpec
            q_complex = "请帮我统计一下各区9月6日的平均利用率表现"
            slots = extract_slots(q_complex)
            mock_llm_payload = {
                "intent": "ranking",
                "metrics": ["load_ratio"],
                "group_by": ["district"],
                "date": "2026-09-06",
                "order": {"field": "load_ratio", "direction": "DESC"},
                "limit": 5,
            }
            with patch("app.agents.semantic.parser.generate_json", new=AsyncMock(return_value=mock_llm_payload)):
                res = await parse_to_queryspec(
                    "未知表达测试",
                    extract_slots("未知表达测试"),
                    llm_client=LLMClient(enabled=True, api_key="sk-test"),
                )
                self.assertEqual(res.strategy, "llm")
                self.assertIsNotNone(res.spec)
                compiled = compile_queryspec(res.spec)  # type: ignore[arg-type]
                self.assertTrue(validate_sql_ast(compiled.sql).allowed)

            # 2. Invalid metric / malicious output from LLM falls back cleanly without raising
            bad_llm_payload = {
                "intent": "aggregate",
                "metrics": ["nonexistent_secret_metric"],
                "date": "2026-09-07",
            }
            with patch("app.agents.semantic.parser.generate_json", new=AsyncMock(return_value=bad_llm_payload)):
                res_bad = await parse_to_queryspec(
                    "无法识别的问题",
                    extract_slots("无法识别的问题"),
                    llm_client=LLMClient(enabled=True, api_key="sk-test"),
                )
                self.assertEqual(res_bad.strategy, "fallback")
                self.assertIsNone(res_bad.spec)

            # 3. Out-of-range date short-circuits cleanly as fallback with reason
            oor_q = "2026-09-08全市充电量"
            res_oor = await parse_to_queryspec(oor_q, extract_slots(oor_q), llm_client=LLMClient(enabled=False))
            self.assertEqual(res_oor.strategy, "fallback")
            self.assertIsNone(res_oor.spec)
            self.assertIn("2026-09-08", res_oor.reason)
            self.assertIsNone(match_sql_template(oor_q))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
