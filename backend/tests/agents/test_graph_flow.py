"""Comprehensive tests for BE-M4: LangGraph supervisor state machine, memory & AgentOrchestrator."""

from __future__ import annotations

import asyncio
import json
import math
import sys
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from app.agents.graph.memory import SessionMemoryIndex, lineage, make_thread_id  # noqa: E402
from app.agents.hive.mysql_ro import DataSourceUnavailableError  # noqa: E402
from app.agents.llm import FALLBACK_NOTICE, LLMCapability, LLMClient  # noqa: E402
from app.agents.orchestrator import (  # noqa: E402
    AgentOrchestrator,
    ChatTurnError,
    get_default_orchestrator,
    reset_default_orchestrator,
)
from app.agents.settings import AgentSettings  # noqa: E402
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.schemas.chat import ChatResume, ChatTurnRequest  # noqa: E402


def _assert_no_nan_or_inf(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float at {path}: {obj}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan_or_inf(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_nan_or_inf(item, f"{path}[{idx}]")


class GraphFakePorts:
    """In-memory DataSourcePorts double covering T07, §8.2, playbooks, NaN, delay, and outages."""

    def __init__(
        self,
        *,
        fail_select: Exception | None = None,
        fail_hbase: Exception | None = None,
        fail_realtime: Exception | None = None,
        fail_forecast: Exception | None = None,
        delay_sec: float = 0.0,
        rt_date: str = "2026-09-07",
        rt_slot: int = 72,
        rt_load_kw: float = 190.0,
        offline_street_slots: list[int] | None = None,
        offline_load_kw: float = 175.0,
    ) -> None:
        self.fail_select = fail_select
        self.fail_hbase = fail_hbase
        self.fail_realtime = fail_realtime
        self.fail_forecast = fail_forecast
        self.delay_sec = delay_sec
        self.rt_date = rt_date
        self.rt_slot = rt_slot
        self.rt_load_kw = rt_load_kw
        self.offline_street_slots = offline_street_slots
        self.offline_load_kw = offline_load_kw
        self.select_calls: list[tuple[str, str, Any]] = []
        self.street_scan_calls: list[tuple[str, str, str, bool]] = []

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        self.select_calls.append((engine, sql, params))
        if self.fail_select is not None:
            raise self.fail_select

        sql_l = sql.lower()
        if "from `dim_pile_info`" in sql_l:
            return PortQueryResult(rows=[{"pile_count": 56708}], source="cpw_app.dim_pile_info", data_time=None, mode="real", elapsed_ms=1.2)
        if "from `dim_grid_pile_profile`" in sql_l:
            return PortQueryResult(rows=[{"piled_grid_count": 5000}], source="cpw_app.dim_grid_pile_profile", data_time=None, mode="real", elapsed_ms=1.4)
        if "from `ads_district_supply`" in sql_l:
            if "in (" in sql_l:
                return PortQueryResult(
                    rows=[
                        {"district": "浦东新区", "pile_count": 14200},
                        {"district": "杨浦区", "pile_count": 4100},
                    ],
                    source="cpw_app.ads_district_supply",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=2.0,
                )
            if "load_ratio" in sql_l:
                return PortQueryResult(
                    rows=[{"district": "杨浦区", "load_ratio": 0.0156}],
                    source="cpw_app.ads_district_supply",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=1.5,
                )
            if "avg_charge_load_kw" in sql_l or "energy_kwh / 24" in sql_l:
                return PortQueryResult(
                    rows=[{"district": "杨浦区", "avg_charge_load_kw": 7820.5}],
                    source="cpw_app.ads_district_supply",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=1.5,
                )
            return PortQueryResult(
                rows=[
                    {"district": "浦东新区", "pile_count": 14200},
                    {"district": "闵行区", "pile_count": 7800},
                    {"district": "嘉定区", "pile_count": 5300},
                    {"district": "杨浦区", "pile_count": 4100},
                    {"district": "松江区", "pile_count": 3900},
                ],
                source="cpw_app.ads_district_supply",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=2.1,
            )
        if "from `ads_street_daily`" in sql_l:
            return PortQueryResult(
                rows=[
                    {"district": "杨浦区", "street": f"街道{i}", "energy_kwh": 35000.0 - i * 1000.0}
                    for i in range(10)
                ],
                source="cpw_app.ads_street_daily",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=2.2,
            )
        if "from `ads_grid_heatmap`" in sql_l:
            return PortQueryResult(
                rows=[{"grid_count": 2134}],
                source="cpw_app.ads_grid_heatmap",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.8,
            )
        if "from `ads_kpi`" in sql_l:
            return PortQueryResult(
                rows=[{"date": "2026-09-07", "energy_kwh": 2465487.45}],
                source="cpw_app.ads_kpi",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.4,
            )
        if "from `dws_panel`" in sql_l or "from dws_panel" in sql_l:
            if "avg_charge_load_kw" in sql_l or "charge_load_kw" in sql_l:
                if "group by" in sql_l and "`slot`" in sql_l:
                    return PortQueryResult(
                        rows=[{"slot": s, "charge_load_kw": 8000.0 + s * 20.0} for s in range(1, 97)],
                        source="cpw_app.dws_panel",
                        data_time="2026-09-07",
                        mode="real",
                        elapsed_ms=2.8,
                    )
                return PortQueryResult(
                    rows=[{"charge_load_kw": 170906.0, "nan_probe": float("nan")}],
                    source="cpw_app.dws_panel",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=2.0,
                )
        if "from `dim_grid`" in sql_l or "from dim_grid" in sql_l:
            return PortQueryResult(
                rows=[{"district": "浦东新区", "grid_count": 3200}, {"district": "杨浦区", "grid_count": 420}],
                source="cpw_app.dim_grid",
                data_time=None,
                mode="real",
                elapsed_ms=1.6,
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
            elapsed_ms=2.0,
        )

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
    ) -> PortQueryResult:
        self.street_scan_calls.append((district, street, date, daily))
        if self.fail_hbase is not None:
            raise self.fail_hbase
        slots = self.offline_street_slots if self.offline_street_slots is not None else [71, 72, 73]
        rows = [
            {
                "date": date,
                "slot": s,
                "charge_load_kw": self.offline_load_kw if s == self.rt_slot else 160.0 + s,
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
            elapsed_ms=2.5,
        )

    async def realtime_read(
        self,
        kind: RealtimeReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        if self.fail_realtime is not None:
            raise self.fail_realtime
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
                    "provisional": False,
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
        if self.fail_forecast is not None:
            raise self.fail_forecast
        flt = filters or {}
        d = str(flt.get("date") or "2026-09-07")
        from_slot = int(flt.get("from_slot") or flt.get("slot") or 73)
        return PortQueryResult(
            rows=[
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
                    "target_slot": min(96, from_slot + 1),
                    "predicted_charge_load_kw": 50.0,
                    "capacity_kw": 100.0,
                    "predicted_charging_veh_count": 9.0,
                    "pile_count": 10,
                    "model_name": "grid_slot_mean",
                    "placeholder": False,
                    "source_note": "历史同段均值基线",
                },
            ],
            source="cpw_app.dws_panel (grid_slot_mean 历史同段均值基线)",
            data_time=d,
            mode="real",
            elapsed_ms=2.2,
        )


def _collect_stream(orc: AgentOrchestrator, req: ChatTurnRequest) -> list[dict[str, Any]]:
    async def _run() -> list[dict[str, Any]]:
        return [ev async for ev in orc.stream_turn(req)]

    return asyncio.run(_run())


class GraphFlowEndToEndTests(unittest.TestCase):
    def test_t07_sample_queries_end_to_end_and_stream_contract(self) -> None:
        orc = AgentOrchestrator(ports=GraphFakePorts(), settings=AgentSettings(llm_enabled=False))

        t07_questions = [
            ("上海市有多少根充电桩？", "single"),
            ("有多少个有桩网格？", "single"),
            ("充电桩最多的五个区是哪些？", "bar_horizontal"),
            ("日充电量最高的十个街道", "bar_horizontal"),
            ("杨浦区的日均负载率是多少？", "single"),
            ("负载率超过1%的网格有多少个？", "single"),
            ("18点全市充电负荷是多少？", "single"),
            ("哪一天日充电量最高？", "single"),
            ("对比浦东新区和杨浦区的充电桩数", "bar_horizontal"),
        ]

        for idx, (question, expected_chart_type) in enumerate(t07_questions):
            req = ChatTurnRequest(session_id="t07-sess", message=question)
            events = _collect_stream(orc, req)
            self.assertEqual(events[0]["type"], "start")
            terminal_events = [e for e in events if e["type"] in ("final", "error")]
            self.assertEqual(len(terminal_events), 1, question)
            self.assertEqual(terminal_events[0]["type"], "final", question)

            data = terminal_events[0]["data"]
            self.assertEqual(data["status"], "answered", question)
            self.assertEqual(data["chart_type"], expected_chart_type, question)
            self.assertTrue(data["semantic"]["certified"], question)
            self.assertGreaterEqual(len(data["steps"]), 5, question)
            self.assertTrue(all(c["name"] for c in data["checks"]), question)
            _assert_no_nan_or_inf(terminal_events[0])
            json.dumps(terminal_events[0], ensure_ascii=False, allow_nan=False)

    def test_clarify_interrupt_resume_default_cap_and_lost_checkpoint(self) -> None:
        orc = AgentOrchestrator(ports=GraphFakePorts(), settings=AgentSettings(llm_enabled=False))

        # 1. Ambiguous load triggers interrupt -> status="clarify"
        r1 = asyncio.run(
            orc.handle_turn(ChatTurnRequest(session_id="clarify-s1", message="杨浦区的负荷是多少？"))
        )
        self.assertEqual(r1.data.status, "clarify")
        self.assertIsNotNone(r1.data.clarify)
        assert r1.data.clarify is not None
        self.assertEqual(r1.data.clarify.slot, "metric")
        self.assertGreaterEqual(len(r1.data.clarify.options), 2)

        # Resume with explicit option choice_id="avg_charge_load_kw"
        r2 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="clarify-s1",
                    message="日均充电负荷 (kW)",
                    resume=ChatResume(turn_id=r1.data.turn_id, choice_id="avg_charge_load_kw"),
                )
            )
        )
        self.assertEqual(r2.data.status, "answered")
        self.assertEqual(r2.data.turn_id, r1.data.turn_id)
        self.assertIn("7,820.5", r2.data.answer)

        # 2. Resume with "按默认继续"
        p_def = asyncio.run(
            orc.handle_turn(ChatTurnRequest(session_id="clarify-s2", message="杨浦区的负荷是多少？"))
        )
        self.assertEqual(p_def.data.status, "clarify")
        r_def = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="clarify-s2",
                    message="按默认继续",
                    resume=ChatResume(turn_id=p_def.data.turn_id, text="按默认继续"),
                )
            )
        )
        self.assertEqual(r_def.data.status, "answered")

        # 3. Max-2-clarify cap: 2 unresolved replies auto-apply default on round 2
        p_cap = asyncio.run(
            orc.handle_turn(ChatTurnRequest(session_id="clarify-s3", message="杨浦区的负荷是多少？"))
        )
        self.assertEqual(p_cap.data.status, "clarify")
        p_cap_2 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="clarify-s3",
                    message="随便",
                    resume=ChatResume(turn_id=p_cap.data.turn_id, text="随便"),
                )
            )
        )
        self.assertEqual(p_cap_2.data.status, "clarify")
        r_cap_done = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="clarify-s3",
                    message="还是不确定",
                    resume=ChatResume(turn_id=p_cap.data.turn_id, text="还是不确定"),
                )
            )
        )
        self.assertEqual(r_cap_done.data.status, "answered")

        # 4. Lost checkpoint graceful fallback -> fresh turn with "上下文已过期"
        r_lost = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="clarify-lost",
                    message="日均充电负荷 (kW)",
                    context={"district": "杨浦区", "date": "2026-09-07"},
                    resume=ChatResume(turn_id="nonexistent-turn-id", choice_id="avg_charge_load_kw"),
                )
            )
        )
        self.assertEqual(r_lost.data.status, "answered")
        understand_step = next(s for s in r_lost.data.steps if s.stage == "understand")
        self.assertIn("上下文已过期", understand_step.detail)

    def test_lineage_inheritance_district_clear_and_expired_parent(self) -> None:
        ports = GraphFakePorts()
        orc = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))

        # §8.2 Turn 1: HBase street curve lookup
        t1 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="v12-s1",
                    message="杨浦区长海路街道 9 月 7 日的充电负荷曲线",
                )
            )
        )
        self.assertEqual(t1.data.status, "answered")
        self.assertEqual(t1.data.trace[0].tool, "hbase_lookup")
        self.assertIn("HBase 未启用，回退 MySQL", t1.data.sources[0].name)
        self.assertEqual(t1.data.link.focus, "杨浦区")
        self.assertEqual(t1.data.link.street, "长海路街道")

        # §8.2 Turn 2: inherits district=杨浦区, street=长海路街道 -> Playbook 4 realtime_risk
        t2 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="v12-s1",
                    parent_turn_id=t1.data.turn_id,
                    message="这里最新完整窗口和历史同一时段差多少，下一时段哪些网格可能过载",
                )
            )
        )
        self.assertEqual(t2.data.status, "answered")
        self.assertEqual(t2.data.semantic.playbook, "realtime_risk")
        self.assertEqual(t2.data.semantic.filters.get("district"), "杨浦区")
        self.assertEqual(t2.data.semantic.filters.get("street"), "长海路街道")
        self.assertEqual(t2.data.link.focus, "杨浦区")
        self.assertEqual(t2.data.link.street, "长海路街道")
        self.assertIn("15.0", t2.data.answer)

        # Fork from t1: change date -> inherits street/district but overrides date
        t3 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="v12-s1",
                    parent_turn_id=t1.data.turn_id,
                    message="改看9月6日",
                )
            )
        )
        self.assertEqual(t3.data.status, "answered")
        self.assertEqual(t3.data.trace[0].tool, "hbase_lookup")
        self.assertEqual(ports.street_scan_calls[-1], ("杨浦区", "长海路街道", "2026-09-06", False))

        # District change clears old street/grid!
        t4 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="v12-s1",
                    parent_turn_id=t1.data.turn_id,
                    message="浦东新区的日均负载率是多少？",
                )
            )
        )
        self.assertEqual(t4.data.status, "answered")
        self.assertNotIn("street", t4.data.semantic.filters)
        self.assertEqual(t4.data.semantic.filters.get("district"), "浦东新区")

        # Expired parent checkpoint falls back cleanly with "上下文已过期"
        t_exp = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="v12-s1",
                    parent_turn_id="missing-parent-turn",
                    context={"district": "杨浦区", "date": "2026-09-07"},
                    message="日均负载率是多少？",
                )
            )
        )
        self.assertEqual(t_exp.data.status, "answered")
        understand_step = next(s for s in t_exp.data.steps if s.stage == "understand")
        self.assertIn("上下文已过期", understand_step.detail)

    def test_lru_session_eviction_calls_delete_thread(self) -> None:
        cp = MagicMock(spec=InMemorySaver)
        idx = SessionMemoryIndex(max_sessions=2, max_turns_per_session=2)

        idx.register_turn("s1", "t1", cp)
        idx.register_turn("s1", "t2", cp)
        self.assertEqual(cp.delete_thread.call_count, 0)

        # Exceeding max_turns_per_session=2 evicts s1:t1
        ev1 = idx.register_turn("s1", "t3", cp)
        self.assertEqual(ev1, ["s1:t1"])
        cp.delete_thread.assert_called_with("s1:t1")

        idx.register_turn("s2", "t1", cp)
        # Touch s1 so s2 becomes LRU, then register s3 -> evicts s2:t1
        idx.register_turn("s1", "t3", cp)
        ev2 = idx.register_turn("s3", "t1", cp)
        self.assertEqual(ev2, ["s2:t1"])
        cp.delete_thread.assert_any_call("s2:t1")

        # Real InMemorySaver lineage returns expired=True after eviction
        real_cp = InMemorySaver()
        orc = AgentOrchestrator(ports=GraphFakePorts(), settings=AgentSettings(llm_enabled=False))
        orc.memory_index = SessionMemoryIndex(max_sessions=1, max_turns_per_session=1)
        r1 = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="lru-s1", message="上海市有多少根充电桩？")))
        r2 = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="lru-s2", message="上海市有多少根充电桩？")))
        self.assertEqual(r2.data.status, "answered")
        inherited, expired = asyncio.run(lineage(orc.graph, "lru-s1", r1.data.turn_id))
        self.assertTrue(expired)
        self.assertEqual(inherited, {})
        self.assertIsNotNone(make_thread_id("a", "b"))
        self.assertIsNotNone(real_cp)

    def test_strict_boundary_and_explore_sql_one_retry_repair(self) -> None:
        ports = GraphFakePorts()
        orc_strict = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))

        # 1. Strict mode unmatched query -> boundary with explore-mode cue
        b_strict = asyncio.run(
            orc_strict.handle_turn(
                ChatTurnRequest(
                    session_id="b-s1",
                    mode="strict",
                    message="帮我算一下每个区的网格密度分布",
                )
            )
        )
        self.assertEqual(b_strict.data.status, "boundary")
        self.assertIn("探索模式", b_strict.data.answer)
        self.assertEqual(b_strict.data.chart_type, "none")

        # 2. Out-of-range date -> boundary even in explore mode
        b_date = asyncio.run(
            orc_strict.handle_turn(
                ChatTurnRequest(
                    session_id="b-s1",
                    mode="explore",
                    message="2026-09-09 全市充电量是多少？",
                )
            )
        )
        self.assertEqual(b_date.data.status, "boundary")
        self.assertIn("2026-09-09", b_date.data.answer)

        # 3. Unauthorized SQL object refused in explore mode
        b_sec = asyncio.run(
            orc_strict.handle_turn(
                ChatTurnRequest(
                    session_id="b-s1",
                    mode="explore",
                    message="请查询 mysql.user 表中的账号列表",
                )
            )
        )
        self.assertEqual(b_sec.data.status, "boundary")

        # 4. Explore mode with LLM unavailable -> boundary + FALLBACK_NOTICE
        with patch(
            "app.agents.graph.nodes.route.probe_json_mode",
            new=AsyncMock(return_value=LLMCapability(probed=True, available=False, json_mode_supported=False, detail="LLM_ENABLED=false")),
        ):
            b_fallback = asyncio.run(
                orc_strict.handle_turn(
                    ChatTurnRequest(
                        session_id="b-s1",
                        mode="explore",
                        message="帮我统计各运营商充电站V2G能力占比",
                    )
                )
            )
        self.assertEqual(b_fallback.data.status, "boundary")
        self.assertIn(FALLBACK_NOTICE, b_fallback.data.answer)

        # 5. Explore mode LLM SQL with 1-retry guardrail repair -> strategy="llm", certified=False
        orc_explore = AgentOrchestrator(
            ports=ports,
            llm_client=LLMClient(enabled=True, api_key="sk-test"),
            settings=AgentSettings(llm_enabled=True, llm_api_key="sk-test"),
        )
        llm_side_effects = [
            # Attempt 1: SELECT * rejected by guard -> triggers 1 retry with rejection reason
            {"sql": "SELECT * FROM dim_grid", "explanation": "查询网格"},
            # Attempt 2: valid whitelisted SQL
            {"sql": "SELECT district, COUNT(DISTINCT grid_id) AS grid_count FROM dim_grid GROUP BY district LIMIT 16", "explanation": "按区统计网格数"},
        ]
        cap_ok = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.route.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.semantic.parser.generate_json", new=AsyncMock(return_value=None)),
            patch("app.agents.graph.nodes.execute_tools.generate_json", new=AsyncMock(side_effect=llm_side_effects)) as gen_mock,
        ):
            r_exp = asyncio.run(
                orc_explore.handle_turn(
                    ChatTurnRequest(
                        session_id="exp-s1",
                        mode="explore",
                        message="帮我统计各运营商充电站V2G能力占比",
                    )
                )
            )
        self.assertEqual(gen_mock.await_count, 2)
        self.assertIn("禁止使用 SELECT *", gen_mock.await_args_list[1].args[1])
        self.assertEqual(r_exp.data.status, "answered")
        self.assertEqual(r_exp.data.trace[0].strategy, "llm")
        self.assertFalse(r_exp.data.semantic.certified)
        self.assertEqual(len(r_exp.data.table.rows), 2)

        # 6. Explore mode LLM fails guard twice -> clean boundary transition
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.route.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.semantic.parser.generate_json", new=AsyncMock(return_value=None)),
            patch(
                "app.agents.graph.nodes.execute_tools.generate_json",
                new=AsyncMock(return_value={"sql": "SELECT * FROM mysql.user", "explanation": "bad"}),
            ) as gen_fail_mock,
        ):
            r_exp_fail = asyncio.run(
                orc_explore.handle_turn(
                    ChatTurnRequest(
                        session_id="exp-s2",
                        mode="explore",
                        message="帮我统计各运营商充电站V2G能力占比",
                    )
                )
            )
        self.assertEqual(gen_fail_mock.await_count, 2)
        self.assertEqual(r_exp_fail.data.status, "boundary")
        self.assertEqual(r_exp_fail.data.chart_type, "none")

    def test_uncompilable_queryspec_degrades_cleanly_without_500(self) -> None:
        from app.agents.semantic.dsl import QuerySpec
        from app.agents.semantic.parser import ParseResult

        ports = GraphFakePorts()
        orc_strict = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        fake_parse = ParseResult(
            spec=QuerySpec(intent="aggregate", metrics=["peak_load_kw"], group_by=["district"], date="2026-09-07"),
            confidence=0.9,
            strategy="template",
        )

        # 1. KeyError / ValueError from compile_queryspec in strict mode -> clean boundary (never 500)
        for exc in (KeyError("peak_load_kw"), ValueError("unsupported combination")):
            with (
                patch("app.agents.graph.nodes.route.parse_to_queryspec", new=AsyncMock(return_value=fake_parse)),
                patch("app.agents.graph.nodes.route.compile_queryspec", side_effect=exc),
            ):
                res_strict = asyncio.run(
                    orc_strict.handle_turn(
                        ChatTurnRequest(
                            session_id="uncomp-s1",
                            mode="strict",
                            message="杨浦区的峰值负荷是多少？",
                        )
                    )
                )
            self.assertEqual(res_strict.data.status, "boundary")
            self.assertEqual(res_strict.data.chart_type, "none")
            self.assertIn("探索模式", res_strict.data.answer)

        # 2. ValueError from compile_queryspec in explore mode with LLM available -> routes cleanly to explore_sql
        orc_explore = AgentOrchestrator(
            ports=ports,
            llm_client=LLMClient(enabled=True, api_key="sk-test"),
            settings=AgentSettings(llm_enabled=True, llm_api_key="sk-test"),
        )
        cap_ok = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.route.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.route.parse_to_queryspec", new=AsyncMock(return_value=fake_parse)),
            patch("app.agents.graph.nodes.route.compile_queryspec", side_effect=ValueError("unsupported combination")),
            patch(
                "app.agents.graph.nodes.execute_tools.generate_json",
                new=AsyncMock(
                    return_value={
                        "sql": "SELECT district, COUNT(DISTINCT grid_id) AS grid_count FROM dim_grid GROUP BY district LIMIT 16",
                        "explanation": "fallback explore SQL",
                    }
                ),
            ),
        ):
            res_exp = asyncio.run(
                orc_explore.handle_turn(
                    ChatTurnRequest(
                        session_id="uncomp-s2",
                        mode="explore",
                        message="杨浦区的峰值负荷是多少？",
                    )
                )
            )
        self.assertEqual(res_exp.data.status, "answered")
        self.assertEqual(res_exp.data.trace[0].strategy, "llm")
        self.assertFalse(res_exp.data.semantic.certified)

    def test_unavailable_mysql_honest_zero_fabricated_rows_and_no_nan(self) -> None:
        down_ports = GraphFakePorts(
            fail_select=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_hbase=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_realtime=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_forecast=DataSourceUnavailableError("MySQL 1045 Access denied"),
        )
        orc = AgentOrchestrator(ports=down_ports, settings=AgentSettings(llm_enabled=False))

        res = asyncio.run(
            orc.handle_turn(ChatTurnRequest(session_id="down-s1", message="18点全市充电负荷是多少？"))
        )
        self.assertEqual(res.meta.status, "unavailable")
        self.assertEqual(res.data.status, "answered")
        self.assertEqual(res.data.table.rows, [])
        self.assertEqual(res.data.table.row_count, 0)
        self.assertIn("不可用", res.data.answer)
        _assert_no_nan_or_inf(res.model_dump())

    def test_timeout_emits_single_query_timeout_error_event_and_raises_504(self) -> None:
        slow_ports = GraphFakePorts(delay_sec=0.3)
        orc = AgentOrchestrator(
            ports=slow_ports,
            settings=AgentSettings(llm_enabled=False, chat_turn_timeout_sec=1),
        )
        orc.settings.chat_turn_timeout_sec = 0.05  # type: ignore[assignment]

        events = _collect_stream(
            orc, ChatTurnRequest(session_id="to-s1", message="18点全市充电负荷是多少？")
        )
        terminal = [e for e in events if e["type"] in ("final", "error")]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["type"], "error")
        self.assertEqual(terminal[0]["error"]["code"], "QUERY_TIMEOUT")
        self.assertTrue(terminal[0]["error"]["retryable"])

        with self.assertRaises(ChatTurnError) as ctx:
            asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="to-s2", message="18点全市充电负荷是多少？")))
        self.assertEqual(ctx.exception.status_code, 504)
        self.assertEqual(ctx.exception.code, "QUERY_TIMEOUT")

    def test_default_orchestrator_singleton_lifecycle(self) -> None:
        reset_default_orchestrator()
        o1 = get_default_orchestrator()
        o2 = get_default_orchestrator()
        self.assertIs(o1, o2)
        reset_default_orchestrator()


if __name__ == "__main__":
    unittest.main()
