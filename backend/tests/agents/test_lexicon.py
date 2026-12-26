"""Unit tests for BE-M2: lexicon, 16 districts, 226 streets, StreetCache, and context retrieval."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.context import TableMeta, retrieve_relevant_tables  # noqa: E402
from app.agents.hive.mysql_ro import DataSourceUnavailableError  # noqa: E402
from app.agents.lexicon import (  # noqa: E402
    MAX_TOP_N,
    SHANGHAI_DISTRICTS,
    extract_slots,
    hour_to_slot,
    percent_to_ratio,
)
from app.agents.semantic.dimensions import (  # noqa: E402
    DISTRICT_ALIASES,
    STATIC_STREET_TO_DISTRICT,
    StreetCache,
    normalize_district,
)


class _FakeStreetPorts:
    def __init__(self, rows: list[dict[str, str]] | None = None, fail: bool = False) -> None:
        self._rows = rows or []
        self._fail = fail
        self.calls = 0

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        self.calls += 1
        if self._fail:
            raise DataSourceUnavailableError("db offline")
        return {
            "rows": self._rows,
            "source": "cpw_app.dim_grid",
            "data_time": None,
            "mode": "real",
            "elapsed_ms": 1.0,
        }


class LexiconSlotTests(unittest.TestCase):
    def test_slot_formula_and_percent_conversion(self) -> None:
        self.assertEqual(hour_to_slot(0, 0), 1)
        self.assertEqual(hour_to_slot(17, 0), 69)
        self.assertEqual(hour_to_slot(17, 45), 72)
        self.assertEqual(hour_to_slot(18, 0), 73)
        self.assertEqual(hour_to_slot(23, 45), 96)
        with self.assertRaises(ValueError):
            hour_to_slot(24, 0)
        with self.assertRaises(ValueError):
            hour_to_slot(12, 60)

        self.assertAlmostEqual(percent_to_ratio(1.0), 0.01, places=6)
        self.assertAlmostEqual(percent_to_ratio(2.5), 0.025, places=6)

    def test_time_extraction_variants(self) -> None:
        self.assertEqual(extract_slots("18点全市充电负荷是多少？").slot, 73)
        self.assertEqual(extract_slots("17:45杨浦区负荷").slot, 72)
        self.assertEqual(extract_slots("17点00分负荷").slot, 69)
        self.assertEqual(extract_slots("23:45的曲线").slot, 96)
        self.assertEqual(extract_slots("00:00负荷").slot, 1)
        self.assertEqual(extract_slots("查询 slot 73 负荷").slot, 73)
        self.assertEqual(extract_slots("17点半负荷").slot, 71)

        s_win = extract_slots("9月7日傍晚负荷为何异常")
        self.assertIsNone(s_win.slot)
        self.assertEqual(s_win.slot_window, (69, 80))
        self.assertTrue(s_win.time_explicit)

        s_rng = extract_slots("17:00-20:00故障窗口")
        self.assertEqual(s_rng.slot_window, (69, 80))

    def test_districts_and_aliases(self) -> None:
        self.assertEqual(len(SHANGHAI_DISTRICTS), 16)
        for alias, canonical in DISTRICT_ALIASES.items():
            self.assertIn(canonical, SHANGHAI_DISTRICTS)
            self.assertEqual(normalize_district(alias), canonical)

        s_alias = extract_slots("杨浦的日均负载率是多少？")
        self.assertEqual(s_alias.district, "杨浦区")

        s_cmp = extract_slots("对比浦东和杨浦的充电桩数")
        self.assertEqual(s_cmp.district, "浦东新区")
        self.assertEqual(s_cmp.compare_districts, ["浦东新区", "杨浦区"])

    def test_226_streets_static_and_cache_refresh_and_disambiguation(self) -> None:
        self.assertEqual(len(STATIC_STREET_TO_DISTRICT), 226)
        for street, district in STATIC_STREET_TO_DISTRICT.items():
            self.assertIn(district, SHANGHAI_DISTRICTS, f"Invalid district for {street}")

        s1 = extract_slots("长海路街道 9月7日充电负荷曲线")
        self.assertEqual(s1.street, "长海路街道")
        self.assertEqual(s1.district, "杨浦区")

        s2 = extract_slots("张江镇有多少充电桩？")
        self.assertEqual(s2.street, "张江镇")
        self.assertEqual(s2.district, "浦东新区")

        # Ambiguous short stem "虹桥" (matches 虹桥街道 in 长宁区 and 虹桥镇 in 闵行区)
        s_amb = extract_slots("虹桥充电量")
        self.assertIsNone(s_amb.street)
        self.assertEqual(set(s_amb.street_candidates), {"长宁区", "闵行区"})

        # Disambiguated when district is provided
        s_dis = extract_slots("长宁区虹桥充电量")
        self.assertEqual(s_dis.street, "虹桥街道")
        self.assertEqual(s_dis.district, "长宁区")

        # StreetCache lazy refresh & duplicate-street disambiguation from DB
        async def run_cache() -> None:
            cache_fail = StreetCache()
            ok_fail = await cache_fail.refresh(_FakeStreetPorts(fail=True))
            self.assertFalse(ok_fail)
            self.assertEqual(cache_fail.street_count, 226)

            ports_ok = _FakeStreetPorts(
                rows=[
                    {"street": "重名街道", "district": "浦东新区"},
                    {"street": "重名街道", "district": "闵行区"},
                    {"street": "长海路街道", "district": "杨浦区"},
                ]
            )
            cache_ok = StreetCache()
            ok = await cache_ok.refresh(ports_ok)
            self.assertTrue(ok)
            self.assertTrue(cache_ok.loaded_from_db)
            self.assertEqual(set(cache_ok.get_districts("重名街道")), {"浦东新区", "闵行区"})

            dup_slots = extract_slots("重名街道充电量", street_cache=cache_ok)
            self.assertEqual(dup_slots.street, "重名街道")
            self.assertEqual(set(dup_slots.street_candidates), {"浦东新区", "闵行区"})
            self.assertIsNone(dup_slots.district)

        asyncio.run(run_cache())

    def test_dates_and_out_of_range_detection(self) -> None:
        self.assertEqual(extract_slots("9月7日全市电量").data_date, "2026-09-07")
        self.assertEqual(extract_slots("09-01全市电量").data_date, "2026-09-01")
        self.assertEqual(extract_slots("2026-09-06充电负荷").data_date, "2026-09-06")

        oor1 = extract_slots("9月8日全市电量")
        self.assertIsNone(oor1.data_date)
        self.assertEqual(oor1.date_out_of_range, "2026-09-08")

        oor2 = extract_slots("2026-08-31全市电量")
        self.assertIsNone(oor2.data_date)
        self.assertEqual(oor2.date_out_of_range, "2026-08-31")

    def test_topn_clamping_percent_grid_id_and_ambiguous_load(self) -> None:
        self.assertEqual(MAX_TOP_N, 20)
        self.assertEqual(extract_slots("充电桩最多的五个区是哪些？").top_n, 5)
        self.assertEqual(extract_slots("日充电量最高的十个街道").top_n, 10)
        self.assertEqual(extract_slots("top 8 街道").top_n, 8)
        self.assertEqual(extract_slots("前25个网格").top_n, 20)

        s_pct = extract_slots("负载率超过1%的网格有多少个？")
        self.assertAlmostEqual(s_pct.threshold or 0.0, 0.01, places=6)
        self.assertEqual(s_pct.op, ">")
        self.assertEqual(s_pct.count_of, "grid_id")
        self.assertEqual(s_pct.metric, "load_ratio")

        s_grid = extract_slots("网格 125_120 在 18 点的充电负荷是多少？")
        self.assertEqual(s_grid.grid_id, "125_120")
        self.assertEqual(s_grid.slot, 73)
        self.assertEqual(s_grid.metric, "charge_load_kw")
        self.assertFalse(s_grid.metric_ambiguous)

        s_amb_load = extract_slots("杨浦区的负荷是多少？")
        self.assertTrue(s_amb_load.metric_ambiguous)
        self.assertFalse(extract_slots("杨浦区的日均负载率是多少？").metric_ambiguous)


class ContextRetrievalTests(unittest.TestCase):
    def test_retrieve_relevant_tables_returns_4_to_6_tables_with_notes(self) -> None:
        t_slot = retrieve_relevant_tables("18点全市充电负荷是多少？", top_k=5)
        self.assertEqual(len(t_slot), 5)
        self.assertTrue(all(isinstance(t, TableMeta) for t in t_slot))
        self.assertTrue(all(t.metric_notes and t.key_columns for t in t_slot))
        self.assertEqual(t_slot[0].name, "dws_panel")

        t_gap = retrieve_relevant_tables("哪里最该扩容，供需缺口最大？", top_k=4)
        self.assertEqual(len(t_gap), 4)
        self.assertIn("ads_grid_gap", [t.name for t in t_gap])

        t_fc = retrieve_relevant_tables("未来四个时段哪些网格可能过载或排队？", top_k=6)
        self.assertEqual(len(t_fc), 6)
        self.assertIn("ads_forecast", [t.name for t in t_fc])

        t_qual = retrieve_relevant_tables("数据缺测情况如何，分子分母是多少？", top_k=5)
        self.assertIn("ads_quality", [t.name for t in t_qual])


if __name__ == "__main__":
    unittest.main()
