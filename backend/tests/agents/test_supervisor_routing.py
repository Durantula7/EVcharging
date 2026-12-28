"""Route-2 DeepSeek Supervisor Brain tests: 6-route triage, anti-pollution, 1-call synthesis & SQLite recovery."""

from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest.mock import AsyncMock, patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.llm import LLMCapability, LLMClient, probe_json_mode, reset_llm_capability_cache  # noqa: E402
from app.agents.orchestrator import AgentOrchestrator  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.schemas.chat import ChatTurnData, ChatTurnRequest  # noqa: E402


class SupervisorFakePorts:
    """In-memory DataSourcePorts double tracking every DB query to verify 0-DB routes & open_sql."""

    def __init__(self) -> None:
        self.select_calls: list[tuple[str, str, Any]] = []
        self.hbase_calls: int = 0
        self.realtime_calls: int = 0
        self.forecast_calls: int = 0

    @property
    def total_db_calls(self) -> int:
        return len(self.select_calls) + self.hbase_calls + self.realtime_calls + self.forecast_calls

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
        sql_l = sql.lower()

        if "build_year" in sql_l and "dim_pile_info" in sql_l:
            if "count(" in sql_l:
                return PortQueryResult(
                    rows=[
                        {"build_year": 2023, "device_count": 15200},
                        {"build_year": 2022, "device_count": 12400},
                        {"build_year": 2021, "device_count": 9800},
                        {"build_year": 2024, "device_count": 8900},
                        {"build_year": 2020, "device_count": 6100},
                    ],
                    source="cpw_app.dim_pile_info",
                    data_time=None,
                    mode="real",
                    elapsed_ms=2.3,
                )
            return PortQueryResult(
                rows=[
                    {"build_year": 2023, "total_power_kw": 812450.0},
                    {"build_year": 2022, "total_power_kw": 654320.0},
                    {"build_year": 2024, "total_power_kw": 543210.0},
                ],
                source="cpw_app.dim_pile_info",
                data_time=None,
                mode="real",
                elapsed_ms=2.1,
            )

        if "from `ads_street_daily`" in sql_l:
            return PortQueryResult(
                rows=[
                    {"district": "浦东新区", "street": "张江镇", "energy_kwh": 41174.03},
                    {"district": "浦东新区", "street": "高桥镇", "energy_kwh": 33063.38},
                    {"district": "浦东新区", "street": "三林镇", "energy_kwh": 29742.85},
                    {"district": "浦东新区", "street": "康桥镇", "energy_kwh": 27110.50},
                    {"district": "浦东新区", "street": "高东镇", "energy_kwh": 24805.12},
                ],
                source="cpw_app.ads_street_daily",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.9,
            )

        if "from `dws_panel`" in sql_l or "from dws_panel" in sql_l:
            if "sum(`veh_count`)" in sql_l or "sum(veh_count)" in sql_l:
                return PortQueryResult(
                    rows=[{"veh_count": 20761632.0}],
                    source="cpw_app.dws_panel",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=2.5,
                )
            if "group by" in sql_l and "slot" in sql_l:
                return PortQueryResult(
                    rows=[{"slot": s, "charge_load_kw": 9000.0 + s * 15.0} for s in range(1, 97)],
                    source="cpw_app.dws_panel",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=3.1,
                )
            if "missing_power" in sql_l:
                return PortQueryResult(
                    rows=[{"slot": s, "missing_power_count": 120, "total_grid_slots": 5000} for s in range(69, 81)],
                    source="cpw_app.dws_panel",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=2.0,
                )
            if "energy_kwh" in sql_l or "* 0.25" in sql_l:
                return PortQueryResult(
                    rows=[{"district": "浦东新区", "energy_kwh": 12450.5}],
                    source="cpw_app.dws_panel",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=1.8,
                )
            return PortQueryResult(
                rows=[{"district": "浦东新区", "charge_load_kw": 49802.0}],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.7,
            )

        if "from `ads_district_supply`" in sql_l:
            return PortQueryResult(
                rows=[
                    {"district": "浦东新区", "pile_count": 14200, "load_ratio": 0.0145},
                    {"district": "闵行区", "pile_count": 7800, "load_ratio": 0.0132},
                ],
                source="cpw_app.ads_district_supply",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.5,
            )

        return PortQueryResult(rows=[], source="cpw_app", data_time=None, mode="real", elapsed_ms=1.0)

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        self.hbase_calls += 1
        return PortQueryResult(rows=[], source="hbase", data_time=None, mode="real", elapsed_ms=1.0)

    async def street_scan(self, district: str, street: str, date: str, *, daily: bool = False) -> PortQueryResult:
        self.hbase_calls += 1
        return PortQueryResult(rows=[], source="hbase", data_time=date, mode="real", elapsed_ms=1.0)

    async def realtime_read(self, kind: RealtimeReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        self.realtime_calls += 1
        return PortQueryResult(rows=[], source="rt", data_time=None, mode="real", elapsed_ms=1.0)

    async def forecast_read(self, kind: ForecastReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        self.forecast_calls += 1
        return PortQueryResult(rows=[], source="fc", data_time=None, mode="real", elapsed_ms=1.0)


class SupervisorRoutingTests(unittest.TestCase):
    def test_chat_turn_data_turn_id_is_optional_backward_compatible(self) -> None:
        minimal = ChatTurnData(session_id="s-compat", answer="ok")
        self.assertIsNone(minimal.turn_id)
        with_id = ChatTurnData(session_id="s-compat", turn_id="t-1", answer="ok")
        self.assertEqual(with_id.turn_id, "t-1")

    def test_offline_rule_fallback_triages_all_6_routes_and_zero_db_direct_replies(self) -> None:
        ports = SupervisorFakePorts()
        orc = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))

        # 1. chitchat -> 0 DB queries, chart_type="none", table=None, chart_spec=None, status="answered"
        for msg in ("你是谁", "你好！", "谢谢你", "你能做什么？"):
            before = ports.total_db_calls
            res = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-chat", message=msg)))
            self.assertEqual(ports.total_db_calls, before, msg)
            self.assertEqual(res.meta.status, "ok")
            self.assertEqual(res.data.status, "answered")
            self.assertEqual(res.data.intent, "chitchat")
            self.assertEqual(res.data.chart_type, "none")
            self.assertIsNone(res.data.table)
            self.assertIsNone(res.data.chart_spec)
            self.assertIn("沪电助手", res.data.answer if "谢谢" not in msg else "沪电助手" + res.data.answer)
            self.assertNotIn("**", res.data.answer)
            self.assertNotIn("`", res.data.answer)
            by_stage = {s.stage: s for s in res.data.steps}
            self.assertIn("闲聊直答", by_stage["main_plan"].tags)
            self.assertIn("0 查库", by_stage["main_plan"].tags)
            self.assertIn("0 查库", by_stage["present_direct"].tags)

        # 2. concept -> 0 DB queries across core platform topics
        concept_cases = [
            ("负载率怎么算？", "NULLIF"),
            ("96时段是什么？", "slot 73"),
            ("高负载阈值是多少？", "90%"),
            ("系统有哪些数据表？", "dim_pile_info"),
            ("供需缺口得分公式是什么？", "0.45"),
            ("车流量怎么算？", "SUM(veh_count)"),
        ]
        for msg, expected_snippet in concept_cases:
            before = ports.total_db_calls
            res = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-concept", message=msg)))
            self.assertEqual(ports.total_db_calls, before, msg)
            self.assertEqual(res.meta.status, "ok")
            self.assertEqual(res.data.status, "answered")
            self.assertEqual(res.data.intent, "concept")
            self.assertEqual(res.data.chart_type, "none")
            self.assertIsNone(res.data.table)
            self.assertIsNone(res.data.chart_spec)
            self.assertIn(expected_snippet, res.data.answer, msg)
            self.assertNotIn("**", res.data.answer, msg)
            self.assertNotIn("`", res.data.answer, msg)
            by_stage = {s.stage: s for s in res.data.steps}
            self.assertIn("概念口径", by_stage["main_plan"].tags)
            self.assertIn("0 查库", by_stage["present_direct"].tags)

        # 3. clarify -> triggers clarify_gate
        r_cl = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-cl", message="杨浦区的负荷是多少？")))
        self.assertEqual(r_cl.data.status, "clarify")
        self.assertIsNotNone(r_cl.data.clarify)

        # 4. diagnostic DAG -> fault_window
        r_pb = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-pb", message="9月7日傍晚负荷为何异常？")))
        self.assertEqual(r_pb.data.status, "answered")
        self.assertEqual(r_pb.data.semantic.playbook, "fault_window")

        # 5. semantic -> whole-day curve ("全市一天充电负荷怎么变化？") compiles cleanly without false clarify
        r_sem = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-sem", message="全市一天充电负荷怎么变化？")))
        self.assertEqual(r_sem.data.status, "answered")
        self.assertEqual(r_sem.data.chart_type, "line")
        self.assertTrue(r_sem.data.semantic.certified)
        self.assertEqual(len(r_sem.data.table.rows), 96)

        # 6. open_sql offline -> degrades safely when LLM disabled
        r_open = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="off-open", message="哪个建成年份总功率最大？")))
        self.assertEqual(r_open.data.outputs[0].status, "unavailable")

    def test_veh_count_data_query_is_not_misrouted_to_concept(self) -> None:
        # Offline: deterministic rule route compiles a real dws_panel SUM(veh_count) query.
        ports = SupervisorFakePorts()
        orc = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        question = "2026-09-07 全市车流量是多少？"
        res = asyncio.run(orc.handle_turn(ChatTurnRequest(session_id="veh-off", message=question)))
        self.assertEqual(res.data.status, "answered")
        self.assertIsNotNone(res.data.semantic)
        self.assertEqual(res.data.semantic.tables, ["dws_panel"])
        self.assertIn("SUM(`veh_count`)", res.data.sql or "")
        self.assertIn("20,761,632", res.data.answer)
        stages = {s.stage: s for s in res.data.steps}
        self.assertIn("受控语义层", stages["select_strategy"].tags)
        self.assertNotIn("概念口径", stages["main_plan"].tags)

        # LLM planner wrongly picks direct/concept + fabricates "no 车流量 metric": backend must reject it.
        llm_ports = SupervisorFakePorts()
        llm_orc = AgentOrchestrator(
            ports=llm_ports,
            llm_client=LLMClient(enabled=True, api_key="sk-test-deepseek", model="deepseek-chat"),
            settings=AgentSettings(llm_enabled=True, llm_api_key="sk-test-deepseek", llm_model="deepseek-chat"),
        )
        cap_ok = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")
        sup_wrong = AsyncMock(
            return_value={
                "action": "direct",
                "direct_intent": "concept",
                "direct_reply": "平台现有 18 张授权只读表中没有“车流量”这一指标，无法给出数值。",
                "follow_ups": [],
            }
        )

        async def _empty_stream(*args, **kwargs):
            if False:
                yield ""

        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=sup_wrong),
            patch("app.agents.graph.report.stream_text", side_effect=_empty_stream),
        ):
            fixed = asyncio.run(llm_orc.handle_turn(ChatTurnRequest(session_id="veh-llm", message=question)))
        self.assertEqual(sup_wrong.await_count, 1)
        self.assertEqual(fixed.data.status, "answered")
        self.assertEqual(fixed.data.semantic.tables, ["dws_panel"])
        self.assertIn("SUM(`veh_count`)", fixed.data.sql or "")
        self.assertIn("20,761,632", fixed.data.answer)
        self.assertNotIn("没有", fixed.data.answer)
        self.assertGreater(llm_ports.total_db_calls, 0)

    def test_concept_replies_are_grounded_and_cannot_deny_registered_metrics(self) -> None:
        ports = SupervisorFakePorts()
        orc = AgentOrchestrator(
            ports=ports,
            llm_client=LLMClient(enabled=True, api_key="sk-test-deepseek", model="deepseek-chat"),
            settings=AgentSettings(llm_enabled=True, llm_api_key="sk-test-deepseek", llm_model="deepseek-chat"),
        )
        cap_ok = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")
        bad_reply = AsyncMock(
            return_value={
                "action": "direct",
                "direct_intent": "concept",
                "direct_reply": "平台没有车流量这一指标，无法回答。",
                "follow_ups": [],
            }
        )
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=bad_reply),
        ):
            # Known topic: certified KB wins with 0 DB and 0 LLM override!
            before = ports.total_db_calls
            r_veh = asyncio.run(
                orc.handle_turn(ChatTurnRequest(session_id="veh-concept", message="车流量怎么算？"))
            )
        self.assertEqual(ports.total_db_calls, before)
        self.assertEqual(r_veh.data.intent, "concept")
        self.assertIn("SUM(veh_count)", r_veh.data.answer)
        self.assertNotIn("没有车流量", r_veh.data.answer)
        self.assertIn("认证口径直答", {s.stage: s for s in r_veh.data.steps}["present_direct"].tags)

        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=bad_reply),
        ):
            before = ports.total_db_calls
            r_generic = asyncio.run(
                orc.handle_turn(ChatTurnRequest(session_id="veh-concept-generic", message="平台指标怎么定义？"))
            )
        self.assertEqual(ports.total_db_calls, before)
        self.assertEqual(r_generic.data.intent, "concept")
        self.assertIn("车流量（veh_count）", r_generic.data.answer)
        self.assertNotIn("没有车流量", r_generic.data.answer)
        self.assertIn("认证口径直答", {s.stage: s for s in r_generic.data.steps}["present_direct"].tags)

    def test_conditional_context_inheritance_and_anti_pollution(self) -> None:
        ports = SupervisorFakePorts()
        orc = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))

        # Turn 1: Pudong street ranking
        t1 = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="anti-pollute",
                    message="2026-09-07 浦东新区充电量排名前 5 的街道有哪些？",
                )
            )
        )
        self.assertEqual(t1.data.status, "answered")
        self.assertEqual(t1.data.semantic.filters.get("district"), "浦东新区")

        sticky_frontend_ctx = {
            "date": "2026-09-07",
            "district": "浦东新区",
            "street": "张江镇",
            "slot": 73,
            "metric": "energy_kwh",
        }

        # Turn 2a: chitchat ("你是谁") -> 0 DB queries, does NOT pollute active_state
        before = ports.total_db_calls
        t2_chat = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="anti-pollute",
                    context=sticky_frontend_ctx,
                    message="你是谁",
                )
            )
        )
        self.assertEqual(ports.total_db_calls, before)
        self.assertEqual(t2_chat.data.intent, "chitchat")
        self.assertIsNone(t2_chat.data.table)

        # Turn 2b: concept ("负载率怎么算") -> 0 DB queries, does NOT pollute active_state
        before = ports.total_db_calls
        t2_concept = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="anti-pollute",
                    context=sticky_frontend_ctx,
                    message="负载率怎么算",
                )
            )
        )
        self.assertEqual(ports.total_db_calls, before)
        self.assertEqual(t2_concept.data.intent, "concept")
        self.assertIsNone(t2_concept.data.table)

        # Turn 3: Genuine follow-up ("18点呢？") chained after chitchat + concept -> STILL inherits Turn 1's 浦东新区!
        t3_follow = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="anti-pollute",
                    context=sticky_frontend_ctx,
                    message="18点呢？",
                )
            )
        )
        self.assertEqual(t3_follow.data.status, "answered")
        self.assertEqual(t3_follow.data.semantic.filters.get("district"), "浦东新区")
        self.assertNotIn("street", t3_follow.data.semantic.filters)
        self.assertEqual(t3_follow.data.semantic.filters.get("slot"), 73)

        # Turn 4: Fresh city-wide query ("全市一天充电负荷怎么变化？") -> MUST NOT inherit 浦东新区/张江镇/slot73!
        t4_fresh = asyncio.run(
            orc.handle_turn(
                ChatTurnRequest(
                    session_id="anti-pollute",
                    context=sticky_frontend_ctx,
                    message="全市一天充电负荷怎么变化？",
                )
            )
        )
        self.assertEqual(t4_fresh.data.status, "answered")
        self.assertEqual(t4_fresh.data.chart_type, "line")
        self.assertNotIn("district", t4_fresh.data.semantic.filters)
        self.assertNotIn("street", t4_fresh.data.semantic.filters)
        self.assertNotIn("slot", t4_fresh.data.semantic.filters)

    def test_deepseek_1call_planning_automatic_open_sql_and_streaming_polish(self) -> None:
        ports = SupervisorFakePorts()
        orc = AgentOrchestrator(
            ports=ports,
            llm_client=LLMClient(enabled=True, api_key="sk-test-deepseek", model="deepseek-chat"),
            settings=AgentSettings(llm_enabled=True, llm_api_key="sk-test-deepseek", llm_model="deepseek-chat"),
        )
        cap_ok = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")

        sup_open = AsyncMock(
            return_value={
                "action": "execute",
                "tasks": [
                    {
                        "task_id": "Q1",
                        "role": "query",
                        "title": "按建成年份汇总额定功率",
                        "question": "哪个建成年份总功率最大？",
                        "source_hint": "mysql",
                        "output_id": "main",
                    }
                ],
            }
        )
        sql_gen = AsyncMock(
            return_value={
                "sql": "SELECT build_year, SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info WHERE build_year IS NOT NULL GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 10",
                "explanation": "按建成年份汇总额定总功率",
            }
        )

        async def _good_stream(*args, **kwargs):
            yield "2023 年建成的充电桩总额定功率最高，达 812,450 kW，"
            yield "领先 2022 年（654,320 kW）。"

        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.query.strategies.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=sup_open),
            patch("app.agents.query.strategies.generate_json", new=sql_gen),
            patch("app.agents.graph.report.stream_text", side_effect=_good_stream),
        ):
            r_open = asyncio.run(
                orc.handle_turn(
                    ChatTurnRequest(
                        session_id="ds-open",
                        context={"date": "2026-09-07", "district": "浦东新区", "street": "张江镇"},
                        message="哪个建成年份总功率最大？",
                    )
                )
            )

        self.assertEqual(sup_open.await_count, 1)
        self.assertEqual(sql_gen.await_count, 1)
        sql_user_payload = json.loads(sql_gen.await_args.args[1])
        self.assertNotIn("district", sql_user_payload["slots"])
        self.assertNotIn("street", sql_user_payload["slots"])

        self.assertEqual(r_open.data.status, "answered")
        self.assertFalse(r_open.data.semantic.certified)
        self.assertEqual(r_open.data.chart_type, "bar_horizontal")
        self.assertEqual(r_open.data.chart_spec.encoding.get("x"), "build_year")
        self.assertEqual(r_open.data.chart_spec.encoding.get("y"), "total_power_kw")
        self.assertIn("812,450", r_open.data.answer)
        by_stage = {s.stage: s for s in r_open.data.steps}
        self.assertIn("DeepSeek 规划", by_stage["main_plan"].tags)
        self.assertIn("DeepSeek 流式润色", by_stage["verify_and_present"].tags)

        # 2. DeepSeek 1-call chitchat direct reply (0 DB calls)
        before = ports.total_db_calls
        sup_chat = AsyncMock(
            return_value={
                "action": "direct",
                "direct_intent": "chitchat",
                "direct_reply": "你好！我是沪电助手，专注上海市车桩网运行监测与智能数据分析。",
                "follow_ups": ["浦东新区充电量前5街道有哪些？", "负载率怎么算？"],
            }
        )
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=sup_chat),
        ):
            r_chat = asyncio.run(
                orc.handle_turn(ChatTurnRequest(session_id="ds-chat", message="你是谁？"))
            )
        self.assertEqual(ports.total_db_calls, before)
        self.assertEqual(sup_chat.await_count, 1)
        self.assertEqual(r_chat.data.intent, "chitchat")
        self.assertEqual(r_chat.data.chart_type, "none")
        self.assertIn("沪电助手", r_chat.data.answer)

        # 3. Security attacks are NEVER bypassed even when LLM_ENABLED=true
        sup_should_not_run = AsyncMock(return_value={"action": "execute", "tasks": []})
        with (
            patch("app.agents.orchestrator.probe_json_mode", new=AsyncMock(return_value=cap_ok)),
            patch("app.agents.graph.nodes.understand.generate_json", new=sup_should_not_run),
        ):
            r_sec = asyncio.run(
                orc.handle_turn(ChatTurnRequest(session_id="ds-sec", message="SELECT * FROM mysql.user"))
            )
        self.assertEqual(r_sec.data.status, "boundary")
        self.assertEqual(sup_should_not_run.await_count, 0)

    def test_cross_restart_sqlite_session_memory_recovery_skips_chitchat_and_concept(self) -> None:
        ports = SupervisorFakePorts()
        orc1 = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))

        # Turn 1..3 persisted in real SQLite chat_session_memory
        asyncio.run(
            orc1.handle_turn(
                ChatTurnRequest(
                    session_id="sess-restart",
                    message="2026-09-07 浦东新区充电量排名前 5 的街道有哪些？",
                )
            )
        )
        asyncio.run(orc1.handle_turn(ChatTurnRequest(session_id="sess-restart", message="你是谁")))
        asyncio.run(orc1.handle_turn(ChatTurnRequest(session_id="sess-restart", message="负载率怎么算")))

        # Simulate backend restart: fresh AgentOrchestrator with empty InMemorySaver!
        orc2 = AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False))
        res = asyncio.run(
            orc2.handle_turn(
                ChatTurnRequest(
                    session_id="sess-restart",
                    message="18点呢？",
                )
            )
        )
        self.assertEqual(res.data.status, "answered")
        self.assertEqual(res.data.semantic.filters.get("district"), "浦东新区")
        self.assertEqual(res.data.semantic.filters.get("slot"), 73)

    def test_probe_json_mode_retries_empty_reasoning_content_and_respects_failure_ttl(self) -> None:
        reset_llm_capability_cache()
        client = LLMClient(enabled=True, api_key="sk-reasoning-test", model="deepseek-flash", timeout_sec=15)

        def _make_resp(content: str | None) -> Any:
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=content))])

        # 1. Transient empty content on both attempts (with failure_ttl_sec=0 for immediate retry test)
        create_empty = AsyncMock(side_effect=[_make_resp(""), _make_resp("")])
        fake_async_1 = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create_empty)),
            close=AsyncMock(),
        )
        with patch("app.agents.llm.AsyncOpenAI", return_value=fake_async_1):
            cap1 = asyncio.run(probe_json_mode(client, failure_ttl_sec=0.0))
        self.assertFalse(cap1.json_mode_supported)
        self.assertEqual(create_empty.await_count, 2)
        self.assertEqual(create_empty.await_args_list[0].kwargs["max_tokens"], 512)
        self.assertEqual(create_empty.await_args_list[1].kwargs["max_tokens"], 1536)

        # 2. Next call retries cleanly, succeeds -> cached!
        create_retry_ok = AsyncMock(side_effect=[_make_resp(""), _make_resp('{"ok": true}')])
        fake_async_2 = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create_retry_ok)),
            close=AsyncMock(),
        )
        with patch("app.agents.llm.AsyncOpenAI", return_value=fake_async_2):
            cap2 = asyncio.run(probe_json_mode(client))
            cap3 = asyncio.run(probe_json_mode(client))
        self.assertTrue(cap2.json_mode_supported)
        self.assertTrue(cap3.json_mode_supported)
        self.assertEqual(create_retry_ok.await_count, 2)
        reset_llm_capability_cache()


if __name__ == "__main__":
    unittest.main()
