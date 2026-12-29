"""Focused unit tests for Module 2: semantic parser fixes, SQL binder, and unified stateless Query Sub-Agent."""

from __future__ import annotations

import asyncio
import math
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.lexicon import ExtractedSlots, extract_slots  # noqa: E402
from app.agents.llm import LLMCapability, LLMClient  # noqa: E402
from app.agents.local_ports import DAY, SamplePorts  # noqa: E402
from app.agents.query.graph import build_query_graph, build_unified_query_graph  # noqa: E402
from app.agents.query.sql import bind_generated_sql  # noqa: E402
from app.agents.semantic.compiler import compile_queryspec  # noqa: E402
from app.agents.semantic.parser import parse_rule_based, parse_to_queryspec  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402

EVIDENCE_REQUIRED_KEYS = {
    "evidence_id",
    "task_id",
    "question",
    "expected_source",
    "actual_source",
    "mode",
    "strategy",
    "certified",
    "scope",
    "window",
    "coverage",
    "unit",
    "metric",
    "sql",
    "status",
    "error",
    "limitations",
    "rows",
    "data_time",
    "semantic",
    "trace",
}


def _cfg(ports: Any, *, llm_client: LLMClient | None = None) -> dict[str, Any]:
    return {
        "configurable": {
            "ports": ports,
            "llm_client": llm_client if llm_client is not None else LLMClient(enabled=False),
            "settings": AgentSettings(_env_file=None, llm_enabled=False),
        }
    }


def _assert_evidence_schema(ev: dict[str, Any]) -> None:
    missing = EVIDENCE_REQUIRED_KEYS - set(ev.keys())
    assert not missing, f"EvidenceRecord missing required keys: {missing}"
    assert isinstance(ev["limitations"], list)
    assert isinstance(ev["rows"], list)
    assert isinstance(ev["scope"], dict)
    assert isinstance(ev["window"], dict)
    assert isinstance(ev["coverage"], dict)
    assert isinstance(ev["trace"], dict)


# ---------------------------------------------------------------------------
# 1. Semantic parser bug fixes
# ---------------------------------------------------------------------------


class TestSemanticParserFixes:
    def test_single_district_ranking_without_entity_defaults_to_streets_and_preserves_filter(self) -> None:
        q = "浦东新区充电量前五"
        slots = extract_slots(q)
        spec, conf = parse_rule_based(q, slots)
        assert spec is not None
        assert conf >= 0.7
        assert spec.intent == "ranking"
        assert spec.group_by == ["district", "street"]
        assert spec.limit == 5
        assert any(f.field == "district" and f.op == "=" and f.value == "浦东新区" for f in spec.filters)

        compiled = compile_queryspec(spec)
        assert "ads_street_daily" in compiled.tables
        assert "浦东新区" in compiled.params.values()

    def test_single_district_ranking_with_typo_preserves_filter_and_lowers_confidence(self) -> None:
        q = "浦东新区充电量前五车道"
        slots = extract_slots(q)
        spec, conf = parse_rule_based(q, slots)
        assert spec is not None
        # Must lower rule confidence below 0.65 so LLM semantic / NL2SQL gets a chance
        assert conf < 0.65
        # Even the fallback rule spec MUST default to street grouping WITH district filter
        assert spec.group_by == ["district", "street"]
        assert spec.limit == 5
        assert any(f.field == "district" and f.op == "=" and f.value == "浦东新区" for f in spec.filters)

        async def run() -> None:
            # Offline fallback preserves district='浦东新区'
            res_offline = await parse_to_queryspec(q, slots, llm_client=LLMClient(enabled=False))
            assert res_offline.strategy == "fallback"
            assert res_offline.spec is not None
            assert any(f.field == "district" and f.value == "浦东新区" for f in res_offline.spec.filters)

            # With LLM enabled, parse_to_queryspec does NOT short-circuit to template; it consults LLM
            mock_spec = {
                "intent": "ranking",
                "metrics": ["energy_kwh"],
                "group_by": ["district", "street"],
                "filters": [{"field": "district", "op": "=", "value": "浦东新区"}],
                "date": DAY,
                "order": {"field": "energy_kwh", "direction": "DESC"},
                "limit": 5,
            }
            with patch("app.agents.semantic.parser.generate_json", AsyncMock(return_value=mock_spec)) as gen:
                res_llm = await parse_to_queryspec(q, slots, llm_client=LLMClient(enabled=True, api_key="sk-test"))
                gen.assert_awaited_once()
                assert res_llm.strategy == "llm"
                assert res_llm.spec is not None
                assert any(f.field == "district" and f.value == "浦东新区" for f in res_llm.spec.filters)

        asyncio.run(run())

    def test_date_ranking_preserves_district_and_street_filters(self) -> None:
        q_dist = "浦东新区哪天充电量最高"
        slots_dist = extract_slots(q_dist)
        spec_dist, conf_dist = parse_rule_based(q_dist, slots_dist)
        assert spec_dist is not None and conf_dist >= 0.7
        assert spec_dist.group_by == ["date"]
        assert spec_dist.date is None
        assert spec_dist.limit == 1
        assert any(f.field == "district" and f.value == "浦东新区" for f in spec_dist.filters)
        compiled_dist = compile_queryspec(spec_dist)
        assert compiled_dist.tables == ["ads_district_supply"]
        assert compiled_dist.params == {"p1": "浦东新区"}

        q_street = "杨浦区长海路街道哪天充电量最高"
        spec_st, conf_st = parse_rule_based(q_street, extract_slots(q_street))
        assert spec_st is not None and conf_st >= 0.7
        assert spec_st.group_by == ["date"]
        assert {(f.field, f.value) for f in spec_st.filters} == {
            ("district", "杨浦区"),
            ("street", "长海路街道"),
        }

        # City-wide date ranking still has empty filters (no regression)
        q_city = "哪一天日充电量最高？"
        spec_city, conf_city = parse_rule_based(q_city, extract_slots(q_city))
        assert spec_city is not None and conf_city >= 0.7
        assert spec_city.group_by == ["date"]
        assert spec_city.filters == []

    def test_multi_district_and_explicit_district_ranking_unaffected(self) -> None:
        q = "充电桩最多的五个区是哪些？"
        spec, conf = parse_rule_based(q, extract_slots(q))
        assert spec is not None and conf >= 0.7
        assert spec.group_by == ["district"]
        assert spec.filters == []
        assert spec.limit == 5

    def test_parse_rule_based_never_raises_validation_error_on_non_canonical_metric(self) -> None:
        # Guard across compare / filter / ranking / time / aggregate branches
        cases = (
            ("对比浦东新区和杨浦区", ExtractedSlots(compare_districts=["浦东新区", "杨浦区"], metric="充电量")),
            ("杨浦区超过1%的网格有多少个", ExtractedSlots(district="杨浦区", metric="充电量", op=">", threshold=0.01)),
            ("杨浦区充电量前五街道", ExtractedSlots(district="杨浦区", metric="充电量", top_n=5)),
            ("杨浦区18点数据", ExtractedSlots(district="杨浦区", metric="unknown_garbage", slot=73, time_explicit=True)),
            ("杨浦区数据", ExtractedSlots(district="杨浦区", metric="unknown_garbage")),
        )
        for q, bad_slots in cases:
            spec, conf = parse_rule_based(q, bad_slots)
            assert spec is None
            assert conf <= 0.4


# ---------------------------------------------------------------------------
# 2. SQL binder single-district & date-grouped support
# ---------------------------------------------------------------------------


class TestSqlBinderRefinements:
    def test_single_district_and_date_grouped_queries_pass_without_false_rejection(self) -> None:
        sql_single = (
            "SELECT district, street, energy_kwh FROM ads_street_daily "
            "WHERE district = '浦东新区' AND date = '2026-09-07' ORDER BY energy_kwh DESC LIMIT 5"
        )
        bound, params = bind_generated_sql(
            sql_single,
            {"district": "浦东新区", "metric": "energy_kwh"},
            "浦东新区充电量前五",
        )
        assert "浦东新区" not in bound
        assert set(params.values()) == {"浦东新区", "2026-09-07"}

        sql_in_single = (
            "SELECT street, energy_kwh FROM ads_street_daily "
            "WHERE district IN ('浦东新区') AND date = '2026-09-07' ORDER BY energy_kwh DESC LIMIT 5"
        )
        bound_in, params_in = bind_generated_sql(
            sql_in_single,
            {"district": "浦东新区", "metric": "energy_kwh"},
            "浦东新区充电量前五",
        )
        assert "浦东新区" not in bound_in and "浦东新区" in params_in.values()

        sql_date_group = (
            "SELECT date, energy_kwh FROM ads_district_supply "
            "WHERE district = '浦东新区' ORDER BY energy_kwh DESC LIMIT 1"
        )
        bound_dg, params_dg = bind_generated_sql(
            sql_date_group,
            {"district": "浦东新区", "metric": "energy_kwh"},
            "浦东新区哪天充电量最高",
        )
        assert "浦东新区" not in bound_dg and params_dg == {"v1": "浦东新区"}

        sql_between = (
            "SELECT date, energy_kwh FROM ads_district_supply "
            "WHERE district = '浦东新区' AND date BETWEEN '2026-09-01' AND '2026-09-07' "
            "ORDER BY energy_kwh DESC LIMIT 1"
        )
        bound_bt, params_bt = bind_generated_sql(
            sql_between,
            {"district": "浦东新区", "metric": "energy_kwh"},
            "浦东新区哪天充电量最高",
        )
        assert set(params_bt.values()) == {"浦东新区", "2026-09-01", "2026-09-07"}

    def test_binder_still_rejects_dropped_district_or_oor_date(self) -> None:
        with pytest.raises(ValueError, match="地区"):
            bind_generated_sql(
                "SELECT street, energy_kwh FROM ads_street_daily WHERE date = '2026-09-07' LIMIT 5",
                {"district": "浦东新区", "metric": "energy_kwh"},
                "浦东新区充电量前五",
            )
        with pytest.raises(ValueError, match="日期"):
            bind_generated_sql(
                "SELECT date, energy_kwh FROM ads_district_supply WHERE district = '浦东新区' AND date BETWEEN '2026-09-01' AND '2026-09-08' LIMIT 1",
                {"district": "浦东新区", "metric": "energy_kwh"},
                "浦东新区哪天充电量最高",
            )


# ---------------------------------------------------------------------------
# 3. Unified Stateless Query Sub-Agent Graph
# ---------------------------------------------------------------------------


class TestUnifiedQueryGraph:
    def test_legacy_build_query_graph_still_exported(self) -> None:
        assert build_query_graph() is not None
        assert build_unified_query_graph() is not None

    def test_semantic_fast_path_single_district_and_date_ranking(self) -> None:
        async def run() -> None:
            ports = SamplePorts()
            graph = build_unified_query_graph()

            # Single-district ranking without "街道" keyword
            res1 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_pd_top5",
                        "question": "浦东新区充电量前五",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev1 = res1["evidence"]
            _assert_evidence_schema(ev1)
            assert ev1["strategy"] == "semantic"
            assert ev1["certified"] is True
            assert ev1["status"] == "ok"
            assert ev1["rows"]
            assert all(r["district"] == "浦东新区" for r in ev1["rows"])

            # Single-district date ranking
            res2 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_pd_day",
                        "question": "浦东新区哪天充电量最高",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev2 = res2["evidence"]
            _assert_evidence_schema(ev2)
            assert ev2["strategy"] == "semantic"
            assert ev2["certified"] is True
            assert ev2["status"] == "ok"
            assert len(ev2["rows"]) == 1
            assert ev2["scope"] == {"district": "浦东新区"}
            assert "浦东新区" in (ev2["sql"] or "")

            # Typo offline fallback still preserves district='浦东新区'
            res3 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_pd_typo",
                        "question": "浦东新区充电量前五车道",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev3 = res3["evidence"]
            _assert_evidence_schema(ev3)
            assert ev3["strategy"] == "fallback"
            assert ev3["certified"] is False
            assert ev3["status"] == "ok"
            assert all(r["district"] == "浦东新区" for r in ev3["rows"])

            # Chinese metric alias in extra_params ("充电量") normalizes to "energy_kwh" instead of crashing
            res4 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_yp_zh_metric",
                        "question": "杨浦区充电量前五街道",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {"district": "杨浦区", "metric": "充电量", "top_n": 5},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev4 = res4["evidence"]
            _assert_evidence_schema(ev4)
            assert ev4["status"] == "ok"
            assert ev4["metric"] == "energy_kwh"
            assert ev4["unit"] == "kWh"
            assert ev4["rows"] and all(r["district"] == "杨浦区" for r in ev4["rows"])

            # Chinese metric alias also supplies metric when omitted in question text
            res4b = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_yp_zh_metric_only",
                        "question": "杨浦区前五街道",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {"district": "杨浦区", "metric": "充电量", "top_n": 5},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev4b = res4b["evidence"]
            assert ev4b["status"] == "ok"
            assert ev4b["metric"] == "energy_kwh"
            assert all(r["district"] == "杨浦区" for r in ev4b["rows"])

            # Explicit invalid conditions must not be dropped in favor of text or defaults.
            ports.calls.clear()
            res5 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_yp_garbage_metric",
                        "question": "杨浦区充电量前五街道",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {"district": "杨浦区", "metric": "unknown_garbage", "top_n": 5},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev5 = res5["evidence"]
            _assert_evidence_schema(ev5)
            assert ev5["status"] == "insufficient"
            assert ev5["rows"] == [] and not ports.calls

            # Unrecognized garbage metric with no metric in question degrades cleanly without ValidationError
            res5b = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_yp_garbage_only",
                        "question": "杨浦区前五街道",
                        "source_hint": "auto",
                        "window_ref": None,
                        "extra_params": {"district": "杨浦区", "metric": "unknown_garbage"},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev5b = res5b["evidence"]
            _assert_evidence_schema(ev5b)
            assert ev5b["status"] == "insufficient"
            assert ev5b["rows"] == [] and not ports.calls

            # String scope ("全市") & non-numeric top_n/slot in extra_params never crash
            res6 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_city_str_scope",
                        "question": "全市有多少根充电桩",
                        "source_hint": "auto",
                        "window_ref": "not-a-dict",  # type: ignore[typeddict-item]
                        "extra_params": {"scope": "全市", "metric": "pile_count", "top_n": "invalid", "slot": "bad"},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev6 = res6["evidence"]
            _assert_evidence_schema(ev6)
            assert ev6["status"] == "insufficient"
            assert ev6["rows"] == [] and not ports.calls

            # District string scope ("杨浦区") & HH:MM slot string ("18:00") normalize cleanly
            res7 = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_dist_str_scope",
                        "question": "充电负荷是多少",
                        "source_hint": "auto",
                        "extra_params": {"scope": "杨浦区", "metric": "charge_load_kw", "slot": "18:00"},
                    },
                    "turn_id": "t1",
                },
                config=_cfg(ports),
            )
            ev7 = res7["evidence"]
            _assert_evidence_schema(ev7)
            assert ev7["status"] == "ok"
            assert ev7["scope"] == {"district": "杨浦区"}
            assert ev7["window"].get("slot") == 73

        asyncio.run(run())

    def test_hbase_street_curve_96_slot_gap_handling_and_require_hbase(self) -> None:
        async def run() -> None:
            graph = build_unified_query_graph()

            # Missing slot 71 -> filled as None (never 0) with explicit limitation
            ports_gap = SamplePorts("missing_slot")
            res = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_curve",
                        "question": "杨浦区长海路街道 2026-09-07 全天充电负荷曲线",
                        "source_hint": "hbase",
                        "window_ref": None,
                        "extra_params": {"date": DAY},
                    },
                    "turn_id": "t2",
                },
                config=_cfg(ports_gap),
            )
            ev = res["evidence"]
            _assert_evidence_schema(ev)
            assert ev["strategy"] == "tool_lookup"
            assert ev["certified"] is True
            assert ev["status"] == "ok"
            assert len(ev["rows"]) == 96
            assert ev["rows"][70]["slot"] == 71
            assert ev["rows"][70]["charge_load_kw"] is None
            assert ev["coverage"]["rows"] == 95
            assert ev["coverage"]["图表时段数"] == 96
            assert ev["coverage"]["无负荷记录的时段"] == [71]
            assert any("无负荷记录" in note for note in ev["limitations"])

            # Duplicate slot -> rejected as insufficient
            ports_dup = SamplePorts("duplicate")
            res_dup = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_curve_dup",
                        "question": "杨浦区长海路街道 2026-09-07 全天充电负荷曲线",
                        "source_hint": "hbase",
                        "window_ref": None,
                        "extra_params": {"date": DAY},
                    },
                    "turn_id": "t2",
                },
                config=_cfg(ports_dup),
            )
            assert res_dup["evidence"]["status"] == "insufficient"
            assert res_dup["evidence"]["rows"] == []

            # Grid snapshot honors require_hbase vs MySQL fallback
            class FallbackOnlyPorts(SamplePorts):
                mode = "real"

                async def grid_get(self, grid_id: str) -> dict[str, Any]:
                    out = await super().grid_get(grid_id)
                    out["mode"] = "real"
                    out["source"] = "HBase 未启用，回退 MySQL (cpw_app.ads_grid_heatmap)"
                    return out

            fb_ports = FallbackOnlyPorts()
            res_fb_ok = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_grid_fb",
                        "question": "点查网格 125_120 最新快照",
                        "source_hint": "auto",
                        "extra_params": {"require_hbase": False},
                    },
                    "turn_id": "t2",
                },
                config=_cfg(fb_ports),
            )
            assert res_fb_ok["evidence"]["status"] == "ok"
            assert len(res_fb_ok["evidence"]["rows"]) == 1

            res_fb_strict = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_grid_strict",
                        "question": "点查网格 125_120 最新快照",
                        "source_hint": "hbase",
                        "extra_params": {"require_hbase": True},
                    },
                    "turn_id": "t2",
                },
                config=_cfg(fb_ports),
            )
            assert res_fb_strict["evidence"]["status"] == "unavailable"
            assert res_fb_strict["evidence"]["rows"] == []

        asyncio.run(run())

    def test_realtime_completed_window_load_energy_pending_and_stale(self) -> None:
        async def run() -> None:
            graph = build_unified_query_graph()
            scope = {"district": "杨浦区", "street": "长海路街道"}

            # Normal completed window (charge_load_kw)
            ports = SamplePorts()
            res_load = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_rt_load",
                        "question": "长海路街道最新完整窗口充电负荷",
                        "source_hint": "realtime",
                        "extra_params": {"scope": scope, "metric": "charge_load_kw"},
                    },
                    "turn_id": "t3",
                },
                config=_cfg(ports),
            )
            ev = res_load["evidence"]
            _assert_evidence_schema(ev)
            assert ev["status"] == "ok"
            assert ev["certified"] is True
            assert ev["unit"] == "kW"
            assert ev["window"]["slot"] == 79
            assert ev["window"]["completed"] is True
            assert ev["coverage"]["grid_count"] == 40
            assert ev["coverage"]["observed_count"] == 37
            load_val = ev["rows"][0]["charge_load_kw"]

            # Completed window requesting energy_kwh derives load * 0.25
            res_energy = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_rt_energy",
                        "question": "长海路街道最新完整窗口充电量",
                        "source_hint": "realtime",
                        "extra_params": {"scope": scope, "metric": "energy_kwh"},
                    },
                    "turn_id": "t3",
                },
                config=_cfg(ports),
            )
            ev_e = res_energy["evidence"]
            assert ev_e["status"] == "ok"
            assert ev_e["unit"] == "kWh"
            assert ev_e["metric"] == "energy_kwh"
            assert math.isclose(ev_e["rows"][0]["energy_kwh"], load_val * 0.25, rel_tol=1e-4)

            # Pending (incomplete) window rejected
            res_pending = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_rt_pending",
                        "question": "长海路街道最新完整窗口充电负荷",
                        "source_hint": "realtime",
                        "extra_params": {"scope": scope},
                    },
                    "turn_id": "t3",
                },
                config=_cfg(SamplePorts("pending")),
            )
            assert res_pending["evidence"]["status"] == "insufficient"
            assert res_pending["evidence"]["rows"] == []

            # Stale window succeeds with explicit stale notice
            res_stale = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "q_rt_stale",
                        "question": "长海路街道最新完整窗口充电负荷",
                        "source_hint": "realtime",
                        "extra_params": {"scope": scope},
                    },
                    "turn_id": "t3",
                },
                config=_cfg(SamplePorts("stale")),
            )
            assert res_stale["evidence"]["status"] == "ok"
            assert res_stale["evidence"]["window"]["stale"] is True
            assert any("过期" in note for note in res_stale["evidence"]["limitations"])

        asyncio.run(run())

    def test_multi_day_history_summary_and_grid_details_for_load_and_energy(self) -> None:
        async def run() -> None:
            ports = SamplePorts()
            graph = build_unified_query_graph()
            scope = {"district": "杨浦区", "street": "长海路街道"}
            window_ref = {"date": DAY, "slot": 79}

            # 1. Summary for charge_load_kw
            res_load = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "hist_load",
                        "question": "长海路街道过去5天同时段充电负荷汇总",
                        "source_hint": "hive",
                        "window_ref": window_ref,
                        "extra_params": {"days": 5, "scope": scope, "metric": "charge_load_kw"},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            ev_load = res_load["evidence"]
            _assert_evidence_schema(ev_load)
            assert ev_load["status"] == "ok"
            assert ev_load["unit"] == "kW"
            assert ev_load["metric"] == "charge_load_kw"
            assert len(ev_load["rows"]) == 6
            assert [r["observed_count"] for r in ev_load["rows"]] == [39, 39, 39, 40, 40, 37]

            # 2. Summary for energy_kwh (same-slot 15min energy = load * 0.25)
            res_energy = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "hist_energy",
                        "question": "长海路街道过去5天同时段充电量汇总",
                        "source_hint": "hive",
                        "window_ref": window_ref,
                        "extra_params": {"days": 5, "scope": scope, "metric": "energy_kwh"},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            ev_energy = res_energy["evidence"]
            _assert_evidence_schema(ev_energy)
            assert ev_energy["status"] == "ok"
            assert ev_energy["unit"] == "kWh"
            assert ev_energy["metric"] == "energy_kwh"
            assert len(ev_energy["rows"]) == 6
            for r_l, r_e in zip(ev_load["rows"], ev_energy["rows"], strict=True):
                assert math.isclose(r_e["energy_kwh"], r_l["charge_load_kw"] * 0.25, rel_tol=1e-5)

            # 3. Grid-level details for charge_load_kw AND energy_kwh
            res_det_load = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "det_load",
                        "question": "长海路街道过去5天同时段各网格负荷明细",
                        "source_hint": "hive",
                        "window_ref": window_ref,
                        "extra_params": {"days": 5, "details_only": True, "scope": scope, "metric": "charge_load_kw"},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            ev_det_l = res_det_load["evidence"]
            assert ev_det_l["status"] == "ok"
            assert len(ev_det_l["rows"]) == 240
            assert all("grid_id" in r and "missing_power" in r for r in ev_det_l["rows"])

            res_det_energy = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "det_energy",
                        "question": "长海路街道过去5天同时段各网格充电量明细",
                        "source_hint": "hive",
                        "window_ref": window_ref,
                        "extra_params": {"days": 5, "details_only": True, "scope": scope, "metric": "energy_kwh"},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            ev_det_e = res_det_energy["evidence"]
            assert ev_det_e["status"] == "ok"
            assert ev_det_e["unit"] == "kWh"
            assert len(ev_det_e["rows"]) == 240
            non_null_pair = next(
                (rl, re_)
                for rl, re_ in zip(ev_det_l["rows"], ev_det_e["rows"], strict=True)
                if rl["charge_load_kw"] is not None
            )
            assert math.isclose(non_null_pair[1]["energy_kwh"], non_null_pair[0]["charge_load_kw"] * 0.25, rel_tol=1e-5)

            # 4. Also verify another valid metric: veh_count
            res_veh = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "hist_veh",
                        "question": "长海路街道过去5天同时段车流量汇总",
                        "source_hint": "hive",
                        "window_ref": window_ref,
                        "extra_params": {"days": 5, "scope": scope, "metric": "veh_count"},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            assert res_veh["evidence"]["status"] == "ok"
            assert res_veh["evidence"]["unit"] == "辆"
            assert len(res_veh["evidence"]["rows"]) == 6
            assert all(r["veh_count"] > 0 for r in res_veh["evidence"]["rows"])

            # 5. Out-of-range start_date short-circuits without hitting DB
            ports.calls.clear()
            res_oor = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "hist_oor",
                        "question": "长海路街道过去5天同时段充电负荷汇总",
                        "source_hint": "hive",
                        "window_ref": {"date": "2026-09-03", "slot": 79},
                        "extra_params": {"days": 5, "scope": scope},
                    },
                    "turn_id": "t4",
                },
                config=_cfg(ports),
            )
            assert res_oor["evidence"]["status"] == "out_of_range"
            assert not ports.calls

        asyncio.run(run())

    def test_forecast_published_lookup_dual_risk_fields_and_guards(self) -> None:
        class QueueRichForecastPorts(SamplePorts):
            async def forecast_read(self, kind: str, filters: dict[str, Any] | None = None) -> dict[str, Any]:
                out = await super().forecast_read(kind, filters)
                for row in out["rows"]:
                    row["predicted_charging_veh_count"] = 6.5
                    row["pile_count"] = 6
                    row["queue_threshold"] = 0.8
                return out

        async def run() -> None:
            graph = build_unified_query_graph()
            scope = {"district": "杨浦区", "street": "长海路街道"}
            window_ref = {"date": DAY, "slot": 79, "window_end": "2026-09-07T19:45:00+08:00"}

            # Published lookup preserves load + charging_veh + pile_count + capacity + both thresholds & strips actual_kw
            ports = QueueRichForecastPorts()
            res = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "fc_pub",
                        "question": "长海路街道下一时段预测负荷与排队风险数据",
                        "source_hint": "forecast",
                        "window_ref": window_ref,
                        "extra_params": {"horizon": 1, "scope": scope},
                    },
                    "turn_id": "t5",
                },
                config=_cfg(ports),
            )
            ev = res["evidence"]
            _assert_evidence_schema(ev)
            assert ev["status"] == "ok"
            assert ev["certified"] is True
            assert ev["window"]["target_slots"] == [80]
            assert ev["coverage"]["has_queue_fields"] is True
            assert ev["coverage"]["overload_threshold"] == 0.9
            assert ev["coverage"]["queue_threshold"] == 0.8
            assert ev["rows"]
            row0 = ev["rows"][0]
            assert "actual_kw" not in row0 and "error_kw" not in row0
            assert row0["predicted_charge_load_kw"] is not None
            assert row0["predicted_charging_veh_count"] == 6.5
            assert row0["pile_count"] == 6
            assert row0["capacity_kw"] > 0

            # Midnight overflow rejected without querying forecast port
            ports.calls.clear()
            res_mid = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "fc_mid",
                        "question": "长海路街道下一时段预测风险",
                        "source_hint": "forecast",
                        "window_ref": {"date": DAY, "slot": 96, "window_end": "2026-09-08T00:00:00+08:00"},
                        "extra_params": {"horizon": 1, "scope": scope},
                    },
                    "turn_id": "t5",
                },
                config=_cfg(ports),
            )
            assert res_mid["evidence"]["status"] == "out_of_range"
            assert not ports.calls

            # Placeholder forecast rejected as insufficient
            class PlaceholderPorts(SamplePorts):
                async def forecast_read(self, kind: str, filters: dict[str, Any] | None = None) -> dict[str, Any]:
                    out = await super().forecast_read(kind, filters)
                    out["placeholder"] = True
                    return out

            res_ph = await graph.ainvoke(
                {
                    "task": {
                        "task_id": "fc_ph",
                        "question": "长海路街道下一时段预测风险",
                        "source_hint": "forecast",
                        "window_ref": window_ref,
                        "extra_params": {"horizon": 1, "scope": scope},
                    },
                    "turn_id": "t5",
                },
                config=_cfg(PlaceholderPorts()),
            )
            assert res_ph["evidence"]["status"] == "insufficient"
            assert res_ph["evidence"]["rows"] == []

        asyncio.run(run())

    def test_model_sql_six_gate_ast_and_shared_budget(self) -> None:
        async def run() -> None:
            ports = SamplePorts()
            graph = build_unified_query_graph()
            llm = LLMClient(enabled=True, api_key="sk-test")
            cap = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="mock")
            valid_sql = (
                "SELECT build_year, SUM(rated_power_kw) AS total_power_kw "
                "FROM dim_pile_info WHERE build_year > 0 "
                "GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 5"
            )

            # An AST failure consumes the same shared allowance as repair.
            with patch("app.agents.query.strategies.probe_json_mode", AsyncMock(return_value=cap)), \
                 patch(
                     "app.agents.query.strategies.generate_json",
                     AsyncMock(side_effect=[{"sql": "SELECT nonexistent_col FROM dim_pile_info"}, {"sql": valid_sql}]),
                 ) as mock_gen:
                res = await graph.ainvoke(
                    {
                        "task": {
                            "task_id": "q_build_year",
                            "question": "哪个建成年份的充电桩总额定功率最大",
                            "source_hint": "auto",
                            "extra_params": {},
                        },
                        "turn_id": "t6",
                    },
                    config=_cfg(ports, llm_client=llm),
                )
                assert [c.kwargs["purpose"] for c in mock_gen.await_args_list] == ["sql"]
                assert "nonexistent_col" in res["error"]
                ev = res["evidence"]
                _assert_evidence_schema(ev)
                assert ev["status"] == "insufficient"
                assert ev["strategy"] == "model_sql"
                assert ev["certified"] is False
                assert res["repair_attempts"] == 0
                assert not ev["rows"] and not ports.calls

            # A DB error remains visible until a new turn with a fresh allowance.
            class FirstFailDbPorts(SamplePorts):
                def __init__(self) -> None:
                    super().__init__()
                    self._failed_once = False

                async def select(self, engine: str, sql: str, params: Any = (), *, timeout_s: int = 10, limit: int = 500):
                    if not self._failed_once:
                        self._failed_once = True
                        from app.agents.hive.mysql_ro import SqlExecutionError

                        raise SqlExecutionError("MySQL SQL 执行错误（errno=1055）: ONLY_FULL_GROUP_BY")
                    return await super().select(engine, sql, params, timeout_s=timeout_s, limit=limit)

            db_ports = FirstFailDbPorts()
            with patch("app.agents.query.strategies.probe_json_mode", AsyncMock(return_value=cap)), \
                 patch(
                     "app.agents.query.strategies.generate_json",
                     AsyncMock(side_effect=[{"sql": valid_sql}, {"sql": valid_sql}]),
                 ) as mock_gen2:
                res_db = await graph.ainvoke(
                    {
                        "task": {
                            "task_id": "q_db_repair",
                            "question": "哪个建成年份的充电桩总额定功率最大",
                            "source_hint": "auto",
                            "extra_params": {},
                        },
                        "turn_id": "t6",
                    },
                    config=_cfg(db_ports, llm_client=llm),
                )
                assert [c.kwargs["purpose"] for c in mock_gen2.await_args_list] == ["sql"]
                assert "1055" in res_db["error"]
                assert res_db["evidence"]["status"] == "insufficient"
                assert res_db["repair_attempts"] == 0
                next_turn = await graph.ainvoke(
                    {"task": {"task_id": "q", "question": "哪个建成年份的充电桩总额定功率最大"}, "turn_id": "t7"},
                    config=_cfg(db_ports, llm_client=llm),
                )
                assert next_turn["evidence"]["status"] == "ok"
                assert "build_year" in next_turn["evidence"]["rows"][0]

            # Malicious SQL blocked by the AST guard with no retry or DB calls.
            ports.calls.clear()
            with patch("app.agents.query.strategies.probe_json_mode", AsyncMock(return_value=cap)), \
                 patch(
                     "app.agents.query.strategies.generate_json",
                     AsyncMock(side_effect=[{"sql": "SELECT * FROM mysql.user"}, {"sql": "DROP TABLE dim_grid"}]),
                 ) as mock_gen3:
                res_bad = await graph.ainvoke(
                    {
                        "task": {
                            "task_id": "q_bad",
                            "question": "统计各运营商V2G占比",
                            "source_hint": "auto",
                            "extra_params": {},
                        },
                        "turn_id": "t6",
                    },
                    config=_cfg(ports, llm_client=llm),
                )
                assert mock_gen3.await_count == 1
                assert res_bad["evidence"]["status"] == "insufficient"
                assert res_bad["evidence"]["rows"] == []
                assert res_bad["repair_attempts"] == 0
                assert not ports.calls

        asyncio.run(run())
