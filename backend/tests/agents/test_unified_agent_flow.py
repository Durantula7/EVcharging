"""End-to-end P2 turns: memory, query guard, operators, observations and cancellation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
AGENTS_TEST_DIR = Path(__file__).resolve().parent
for _p in (str(BACKEND_DIR), str(AGENTS_TEST_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.agents.llm import LLMCapability, LLMClient, reset_llm_capability_cache  # noqa: E402
from app.agents.orchestrator import AgentOrchestrator, ChatTurnError  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.agents.storage import get_chat_history_store, reset_chat_history_store  # noqa: E402
from app.schemas.chat import ChatTurnRequest  # noqa: E402

from test_p2_dispatch import SamplePorts, calls  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_history_db(tmp_path, monkeypatch):
    db_path = tmp_path / "unified_agent_flow.sqlite"
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(db_path))
    reset_chat_history_store()
    reset_llm_capability_cache()
    yield db_path
    reset_chat_history_store()
    reset_llm_capability_cache()


def _make_orchestrator(
    ports: Any,
    *,
    llm_enabled: bool = False,
    turn_timeout_sec: float = 20.0,
) -> AgentOrchestrator:
    settings = AgentSettings(
        llm_enabled=llm_enabled,
        llm_api_key="sk-unified-test" if llm_enabled else "",
        llm_model="deepseek-chat",
        chat_turn_timeout_sec=max(1, int(turn_timeout_sec)),
    )
    if turn_timeout_sec < 1.0:
        object.__setattr__(settings, "chat_turn_timeout_sec", float(turn_timeout_sec))
    client = LLMClient(
        enabled=llm_enabled,
        api_key="sk-unified-test" if llm_enabled else "",
        model="deepseek-chat",
    )
    return AgentOrchestrator(ports=ports, llm_client=client, settings=settings)


async def _stream_turn(
    orc: AgentOrchestrator,
    message: str,
    *,
    session_id: str,
    context: dict[str, Any] | None = None,
    **legacy_kwargs: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    req = ChatTurnRequest(session_id=session_id, message=message, context=context, **legacy_kwargs)
    events: list[dict[str, Any]] = []
    async for raw in orc.stream_turn(req):
        events.append(json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw)
    final_ev = next((e for e in reversed(events) if e.get("type") == "final"), None)
    assert final_ev is not None, f"expected final event, got {[e.get('type') for e in events]}"
    return final_ev["data"], events


class DualRiskSamplePorts(SamplePorts):
    """Extends SamplePorts with realistic `predicted_charging_veh_count`, `pile_count`, and `queue_threshold`."""

    async def forecast_read(self, kind: str, filters: dict[str, Any] | None = None) -> dict[str, Any]:
        res = await super().forecast_read(kind, filters)
        rows = res.get("rows") if isinstance(res, dict) else getattr(res, "rows", None)
        if kind != "published" or not rows:
            return res
        enriched: list[dict[str, Any]] = []
        for idx, row in enumerate(rows):
            item = dict(row)
            cap = float(item.get("capacity_kw") or 100.0)
            piles = max(10, int(round(cap / 20.0)))
            item["pile_count"] = piles
            item["queue_threshold"] = 0.8
            if idx == 0:
                # Dual risk: overload (>90%) AND queue (>80%)
                item["predicted_charge_load_kw"] = round(cap * 0.96, 2)
                item["predicted_charging_veh_count"] = int(round(piles * 0.92))
            elif idx == 1:
                # Overload-only risk (>90% load, low queue)
                item["predicted_charge_load_kw"] = round(cap * 0.93, 2)
                item["predicted_charging_veh_count"] = int(round(piles * 0.40))
            elif idx == 2:
                # Queue-only risk (<90% load, >80% queue)
                item["predicted_charge_load_kw"] = round(cap * 0.65, 2)
                item["predicted_charging_veh_count"] = int(round(piles * 0.88))
            else:
                item["predicted_charging_veh_count"] = int(round(piles * 0.30))
            enriched.append(item)
        return {**res, "rows": enriched}


# ---------------------------------------------------------------------------
# Scenario 1: 4-turn natural session memory + topic switch (NO parent_turn_id)
# ---------------------------------------------------------------------------


def test_scenario1_four_turn_natural_memory_and_topic_switch_across_restart():
    async def run():
        ports = SamplePorts()
        orc = _make_orchestrator(ports, llm_enabled=False)
        sid = "sc1-natural-mem"

        # Turn 1: Pudong top-5 streets by energy_kwh
        t1, _ = await _stream_turn(orc, "浦东新区充电量前五街道", session_id=sid)
        assert t1["status"] == "answered"
        assert t1["outputs"][0]["status"] == "ok"
        assert t1["semantic"]["filters"].get("district") == "浦东新区"
        assert t1["table"]["rows"] and all(r["district"] == "浦东新区" for r in t1["table"]["rows"])
        assert len(t1["table"]["rows"]) <= 5

        # Turn 2: Natural district switch without parent_turn_id -> Yangpu top-5 streets
        t2, _ = await _stream_turn(orc, "杨浦区呢", session_id=sid)
        assert t2["status"] == "answered"
        assert t2["outputs"][0]["status"] == "ok"
        assert t2["semantic"]["filters"].get("district") == "杨浦区"
        assert t2["table"]["rows"] and all(r["district"] == "杨浦区" for r in t2["table"]["rows"])
        assert "长海路街道" in {r["street"] for r in t2["table"]["rows"]}

        # Simulate backend restart: fresh AgentOrchestrator sharing the same SQLite store
        orc_restarted = _make_orchestrator(ports, llm_enabled=False)

        # Turn 3: Another natural switch after restart, respecting explicit strict mode.
        t3, _ = await _stream_turn(
            orc_restarted,
            "闵行区呢",
            session_id=sid,
            mode="strict",
            parent_turn_id="legacy-ignored-id",
            parent_output_id="legacy-output",
        )
        assert t3["status"] == "answered" and t3["mode"] == "strict"
        assert t3["semantic"]["filters"].get("district") == "闵行区"
        assert t3["table"]["rows"] and all(r["district"] == "闵行区" for r in t3["table"]["rows"])

        # Turn 4: Clean topic switch -> city-wide pile_count (must NOT inherit 闵行区!)
        t4, _ = await _stream_turn(orc_restarted, "全市有多少根充电桩", session_id=sid)
        assert t4["status"] == "answered"
        assert "district" not in (t4["semantic"]["filters"] or {})
        assert t4["table"]["rows"] == [{"pile_count": 250}]

        # Verify session memory persisted all 4 turns
        mem = orc_restarted.memory_manager.load(sid)
        assert len(mem["messages"]) == 4
        assert mem["active_state"].get("district") is None

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Scenario 2: Typo / omission / date-ranking fixes
# ---------------------------------------------------------------------------


def test_scenario2_typo_omission_and_date_ranking_preserve_district():
    async def run():
        ports = SamplePorts()
        orc_offline = _make_orchestrator(ports, llm_enabled=False)

        # 2a. Omitted entity ("浦东新区充电量前五") -> single-district street ranking preserving 浦东新区
        r_omit, _ = await _stream_turn(orc_offline, "浦东新区充电量前五", session_id="sc2-omit")
        assert r_omit["outputs"][0]["status"] == "ok"
        assert r_omit["semantic"]["filters"].get("district") == "浦东新区"
        assert all(r.get("district") == "浦东新区" for r in r_omit["table"]["rows"])
        assert "street" in r_omit["table"]["rows"][0]

        # 2b. Date ranking ("浦东新区哪天充电量最高") -> grouped by date across days, preserving 浦东新区
        r_date, _ = await _stream_turn(orc_offline, "浦东新区哪天充电量最高", session_id="sc2-date")
        assert r_date["outputs"][0]["status"] == "ok"
        assert r_date["semantic"]["filters"].get("district") == "浦东新区"
        assert "date" in r_date["table"]["rows"][0]
        assert len(r_date["table"]["rows"]) >= 1

        # 2c. Typo ("浦东新区充电量前五车道"):
        #     - Offline fallback MUST still preserve district="浦东新区" (never return city-wide districts!)
        r_typo_off, _ = await _stream_turn(orc_offline, "浦东新区充电量前五车道", session_id="sc2-typo-off")
        assert r_typo_off["outputs"][0]["status"] == "ok"
        assert r_typo_off["semantic"]["filters"].get("district") == "浦东新区"
        assert all(r.get("district") == "浦东新区" for r in r_typo_off["table"]["rows"])

        #     - With Main Agent LLM enabled, Main Agent naturally rewrites typo -> clean street ranking!
        orc_llm = _make_orchestrator(ports, llm_enabled=True)
        main_plan_mock = AsyncMock(
            return_value={
                "action": "execute",
                "tasks": [
                    {
                        "task_id": "Q1",
                        "role": "query",
                        "title": "查询浦东新区日充电量前 5 街道",
                        "question": "查询 2026-09-07 浦东新区日充电量排名前 5 的街道",
                        "source_hint": "mysql",
                        "output_id": "main",
                    }
                ],
            }
        )

        with patch("app.agents.graph.nodes.understand.generate_json", new=main_plan_mock):
            r_typo_llm, _ = await _stream_turn(orc_llm, "浦东新区充电量前五车道", session_id="sc2-typo-llm")

        assert r_typo_llm["outputs"][0]["status"] == "ok"
        assert r_typo_llm["semantic"]["filters"].get("district") == "浦东新区"
        assert r_typo_llm["semantic"]["certified"] is True
        assert all(r.get("district") == "浦东新区" for r in r_typo_llm["table"]["rows"])

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Scenario 3: Query-only validation and the turn-wide SQL allowance.
# ---------------------------------------------------------------------------


def test_scenario3_model_sees_input_before_validation_but_cannot_bypass_guards():
    async def run():
        ports = SamplePorts()
        orc = _make_orchestrator(ports, llm_enabled=True)
        cap = LLMCapability(probed=True, available=True, json_mode_supported=True, detail="ok")
        for idx, message in enumerate((
            "SELECT * FROM mysql.user", "DROP TABLE dws_panel", "查询 information_schema.tables",
            "2026-09-10 全市充电量是多少？",
        )):
            # Model rewrites the request incorrectly. The original utterance
            # must still be consulted by the query sub-agent before any I/O.
            plan = {"action": "execute", "tasks": [
                {"task_id": "Q", "role": "query", "question": "全市充电量", "query_spec": {"date": "2026-09-07"}}
            ]}
            planner = AsyncMock(side_effect=[plan, {"action": "direct", "direct_reply": "无法按该条件执行。"}])
            with patch("app.agents.graph.nodes.understand.generate_json", new=planner):
                result, _ = await _stream_turn(orc, message, session_id=f"sc3-bnd-{idx}")
            assert json.loads(planner.await_args_list[0].args[1])["message"] == message
            assert planner.await_count == 2
            assert not ports.calls and not (result.get("table") or {}).get("rows")
            assert result["outputs"][0]["status"] != "ok"

        question = "哪个建成年份的充电桩总额定功率最大？"
        plan_open = {"action": "execute", "return_direct": True, "tasks": [
            {"task_id": "Q", "role": "query", "question": question, "output_id": "main"}
        ]}
        valid_sql = ("SELECT build_year, SUM(rated_power_kw) AS total_power_kw "
                     "FROM dim_pile_info WHERE build_year IS NOT NULL "
                     "GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 10")
        for idx, sql in enumerate((valid_sql, "SELECT * FROM mysql.user", "DELETE FROM dim_pile_info WHERE build_year=2020")):
            planner = AsyncMock(side_effect=[plan_open, {"action": "direct", "direct_reply": "查询被拒绝。"}])
            sql_generator = AsyncMock(return_value={"sql": sql})
            ports.calls.clear()
            with (
                patch("app.agents.query.strategies.probe_json_mode", new=AsyncMock(return_value=cap)),
                patch("app.agents.graph.nodes.understand.generate_json", new=planner),
                patch("app.agents.query.strategies.generate_json", new=sql_generator),
            ):
                result, _ = await _stream_turn(orc, question, session_id=f"sc3-sql-{idx}")
            assert [call.kwargs["purpose"] for call in sql_generator.await_args_list] == ["sql"]
            if sql == valid_sql:
                assert result["outputs"][0]["status"] == "ok"
                assert result["outputs"][0]["query_method"] == "model_sql"
                assert result["semantic"]["certified"] is False
                assert len(ports.calls) == 1
                assert result["table"]["rows"][0]["build_year"] == ports.db.execute(valid_sql).fetchone()[0]
            else:
                assert not ports.calls and result["outputs"][0]["status"] == "insufficient"
                assert not (result.get("table") or {}).get("rows")

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Scenario 4: Analysis Sub-Agent 5 operators (incl. energy_kwh & dual risk)
# ---------------------------------------------------------------------------


def test_scenario4_all_five_analysis_operators_end_to_end():
    async def run():
        ports = SamplePorts()
        orc = _make_orchestrator(ports, llm_enabled=False)

        # 4a. `period_compare` on non-load metric `energy_kwh`!
        r_kwh, _ = await _stream_turn(
            orc, "长海路街道最新充电量比前五天同期怎样", session_id="sc4-energy-cmp"
        )
        out_kwh = r_kwh["outputs"][0]
        assert out_kwh["status"] == "ok"
        assert out_kwh["facts"]["metric"] == "energy_kwh"
        assert out_kwh["facts"]["unit"] == "kWh"
        assert "kWh" in out_kwh["answer"]
        assert out_kwh["facts"]["change_pct"] == -4.04

        # 4b. `period_compare` on `charge_load_kw` -> common-grid follow-up (evidence reuse + explicit detail task) -> 0 DB repeat
        ports.calls.clear()
        r_cmp1, _ = await _stream_turn(
            orc, "长海路街道最新负荷比前五天同期怎样？", session_id="sc4-changhai"
        )
        assert r_cmp1["outputs"][0]["facts"]["change_pct"] == -4.04

        ports.calls.clear()
        r_cmp2, _ = await _stream_turn(
            orc, "只比较六天都有记录的网格呢？", session_id="sc4-changhai"
        )
        assert calls(ports) == ["hive"]  # reused latest + history; only 1 planned `details` read!
        facts2 = r_cmp2["outputs"][0]["facts"]
        assert (facts2["common_count"], facts2["change_pct"], facts2["observed_change_pct"]) == (34, 1.56, -4.04)
        assert facts2["direction_diverged"] is True

        ports.calls.clear()
        r_cmp3, _ = await _stream_turn(
            orc, "排除缺测影响后还在下降吗？只看这次对比，不更新窗口。", session_id="sc4-changhai"
        )
        assert not ports.calls  # 100% reused from chat_evidence!
        assert r_cmp3["outputs"][0]["facts"]["change_pct"] == 1.56

        # 4c. `forecast_risk` dual overload (>90%) + queue (>80%) evaluation
        dual_ports = DualRiskSamplePorts()
        orc_dual = _make_orchestrator(dual_ports, llm_enabled=False)
        r_risk, _ = await _stream_turn(
            orc_dual, "长海路街道下个时段有过载或排队风险吗？", session_id="sc4-dual-risk"
        )
        out_risk = r_risk["outputs"][0]
        assert out_risk["status"] == "ok"
        assert out_risk["facts"]["queue_enabled"] is True
        assert out_risk["facts"]["overload_count"] == 2
        assert out_risk["facts"]["queue_count"] == 1
        assert out_risk["facts"]["risk_count"] == 3
        assert out_risk["facts"]["dual_risk_cells"] == ["80:100_122"]
        assert "排队预警" in out_risk["answer"]
        assert out_risk["link"]["page"] == "forecast"
        assert out_risk["link"]["slot"] == 80

        # 4d. `fault_missing` (fault window slot 69-80 + dual capacity)
        r_fault, _ = await _stream_turn(orc, "9月7日傍晚负荷为何异常？", session_id="sc4-fault")
        assert r_fault["outputs"][0]["status"] == "ok"
        assert r_fault["semantic"]["playbook"] == "fault_window"
        assert r_fault["outputs"][0]["facts"]["fault_window"] == [69, 80]

        r_qual, _ = await _stream_turn(orc, "9月7日的数据缺测情况", session_id="sc4-qual")
        assert r_qual["outputs"][0]["status"] == "ok"
        assert r_qual["semantic"]["playbook"] == "data_quality"
        assert r_qual["outputs"][0]["facts"]["dual_capacity"] is not None

        # 4e. `supply_gap` (gap ranking + piled idle candidate strictly pile_count > 0)
        r_gap, _ = await _stream_turn(orc, "哪些网格最该扩容？", session_id="sc4-gap")
        assert r_gap["outputs"][0]["status"] == "ok"
        assert r_gap["semantic"]["playbook"] == "supply_gap"
        idle = r_gap["outputs"][0]["facts"].get("idle_candidates") or []
        assert all(int(c["pile_count"]) > 0 for c in idle)

        # 4f. `multi_compare` (current completed window)
        r_cur, _ = await _stream_turn(orc, "长海路街道最新负荷是多少", session_id="sc4-cur")
        assert r_cur["outputs"][0]["status"] == "ok"
        assert r_cur["outputs"][0]["facts"]["mode"] == "current"
        assert "4,728.10" in r_cur["answer"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Scenario 5: One post-query decision + verified partial + lightweight snapshot
# ---------------------------------------------------------------------------


def test_scenario5_verified_cards_precede_interpretation_and_lightweight_snapshot(isolated_history_db):
    async def run():
        ports = SamplePorts()
        orc = _make_orchestrator(ports, llm_enabled=True)

        plan_changhai = {
            "action": "execute",
            "tasks": [
                {
                    "task_id": "A",
                    "role": "query",
                    "title": "确认已完成窗口",
                    "question": "读取杨浦区长海路街道最新已完成实时窗口负荷",
                    "source_hint": "realtime",
                    "goal": "latest",
                    "evidence_key": "latest",
                    "extra_params": {"scope": {"district": "杨浦区", "street": "长海路街道"}},
                },
                {
                    "task_id": "B",
                    "role": "query",
                    "title": "查询历史同期",
                    "question": "查询杨浦区长海路街道前 5 天同期负荷",
                    "source_hint": "hive",
                    "goal": "history",
                    "evidence_key": "history",
                    "depends_on": ["A"],
                    "extra_params": {"scope": {"district": "杨浦区", "street": "长海路街道"}, "days": 5},
                },
                {
                    "task_id": "D",
                    "role": "analysis",
                    "title": "同期对比",
                    "operator_id": "period_compare",
                    "params": {"common_only": False, "days": 5, "metric": "charge_load_kw"},
                    "depends_on": ["A", "B"],
                    "output_id": "comparison",
                },
            ],
        }

        async def interpret(session_id, answer):
            planner = AsyncMock(side_effect=[plan_changhai, {
                "action": "direct", "direct_reply": answer, "reply_refs": ["comparison"]
            }])
            ports.calls.clear()
            with patch("app.agents.graph.nodes.understand.generate_json", new=planner):
                data, events = await _stream_turn(
                    orc, "长海路街道最新负荷比前五天同期怎样？", session_id=session_id
                )
            assert calls(ports) == ["realtime", "hive"]
            assert planner.await_count == 2
            observed = json.loads(planner.await_args_list[1].args[1])["observations"]
            assert observed[0]["outputs"][0]["facts"]["change_pct"] == -4.04
            assert not any(e["type"] in ("answer_delta", "answer_replace") for e in events)
            assert any(e["type"] == "partial" and e["output"]["status"] == "ok" for e in events[:-1])
            assert events[-1]["type"] == "final"
            return data, events

        explanation = "较前五天同期均值下降 4.04%。有效网格数量不一致，缺测可能影响比较。"
        data_ok, evs_ok = await interpret("sc5-good", explanation)
        assert data_ok["answer"] == f"样例数据中，{explanation}"
        assert data_ok["outputs"][0]["answer"] != explanation
        assert all(explanation not in str(e) for e in evs_ok[:-1])

        # Verify lightweight snapshot (ZERO raw rows) vs SQLite `chat_evidence` (full raw rows persisted!)
        assert "window_evidence" not in data_ok["snapshot"]
        ev_ids = data_ok["snapshot"]["evidence_ids"]
        assert len(ev_ids) >= 2
        with sqlite3.connect(isolated_history_db) as db:
            ev_count = db.execute(
                "SELECT COUNT(*) FROM chat_evidence WHERE session_id = ?", ("sc5-good",)
            ).fetchone()[0]
        assert ev_count >= 2
        rec_from_db = orc.memory_manager.get_evidence("sc5-good", ev_ids[0])
        assert rec_from_db is not None and rec_from_db["rows"]

        # An unverified answer must never be emitted, even transiently.
        for idx, bad in enumerate((
            "杨浦区长海路街道实测负荷 9,999.99 kW，下降 4.04%。",
            "杨浦区长海路街道实测负荷 4,728.10 MW，下降 4.04%。",
            "松江区长海路街道实测负荷 4,728.10 kW，下降 4.04%。",
            "样本负荷较同期均值上升 4.04%。",
        )):
            data_bad, events = await interpret(f"sc5-bad-{idx}", bad)
            assert all(bad not in str(e) for e in events)
            assert data_bad["outputs"][0]["answer"] in data_bad["answer"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Scenario 6: Robustness — disconnect partial, partial timeout, full timeout, offline
# ---------------------------------------------------------------------------


def test_scenario6_disconnect_timeout_and_offline_fallback():
    async def run():
        # 6a. Client disconnect after 1st partial output -> persists status="partial" in SQLite
        ports_disc = SamplePorts(delays={"forecast": 0.35, "realtime": 0.005})
        orc_disc = _make_orchestrator(ports_disc, llm_enabled=False)
        gen = orc_disc.stream_turn(
            ChatTurnRequest(
                session_id="sc6-disc",
                message="长海路街道最新的负荷比前五天同期怎样？下个时段有风险吗？",
            )
        )
        seen_partial = False
        async for raw in gen:
            ev = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
            if ev["type"] == "partial":
                seen_partial = True
                break
        await gen.aclose()
        assert seen_partial
        detail = get_chat_history_store().get_session("sc6-disc")
        assert detail is not None and len(detail["turns"]) == 1
        saved = detail["turns"][0]["result"]
        assert saved["status"] == "partial"
        assert saved["outputs"][0]["output_id"] == "comparison"
        assert saved["outputs"][0]["status"] == "ok"

        # 6b. Partial source timeout (`forecast_timeout`) -> preserves comparison, marks risk unavailable
        ports_part = SamplePorts(scenario="forecast_timeout")
        orc_part = _make_orchestrator(ports_part, llm_enabled=False)
        data_part, evs_part = await _stream_turn(
            orc_part,
            "长海路街道最新的负荷比前五天同期怎样？下个时段有风险吗？",
            session_id="sc6-part-to",
        )
        assert evs_part[-1]["meta"]["status"] == "partial"
        assert data_part["outputs"][0]["status"] == "ok"
        assert data_part["outputs"][1]["status"] == "unavailable"
        assert data_part["outputs"][1]["table"] is None

        # 6c. Full turn timeout with 0 verified outputs -> QUERY_TIMEOUT (504)
        ports_slow = SamplePorts(delays={"realtime": 0.4})
        orc_slow = _make_orchestrator(ports_slow, llm_enabled=False, turn_timeout_sec=0.05)
        with pytest.raises(ChatTurnError) as exc_info:
            await orc_slow.handle_turn(
                ChatTurnRequest(session_id="sc6-full-to", message="长海路街道最新负荷是多少")
            )
        assert exc_info.value.status_code == 504
        assert exc_info.value.code == "QUERY_TIMEOUT"

        # 6d. Offline fallback (`llm_enabled=False`): degrades gracefully with transparent notice
        ports_off = SamplePorts()
        orc_off = _make_orchestrator(ports_off, llm_enabled=False)
        data_off, _ = await _stream_turn(orc_off, "浦东新区充电量前五街道", session_id="sc6-offline")
        assert data_off["status"] == "answered"
        assert data_off["outputs"][0]["status"] == "ok"
        assert any("模型未参与" in lim for lim in data_off["outputs"][0]["limitations"])

        # 6e. Offline open-SQL boundary: honest boundary response (NOT DB outage) + 0 DB calls
        ports_off.calls.clear()
        data_bnd, _ = await _stream_turn(
            orc_off, "哪个建成年份的充电桩总额定功率最大", session_id="sc6-offline-boundary"
        )
        assert not ports_off.calls
        assert data_bnd["status"] == "boundary"
        assert data_bnd["outputs"][0]["status"] == "unavailable"
        assert "数据源当前不可用" not in data_bnd["answer"]
        assert "请检查数据库或服务连接" not in data_bnd["answer"]

        # 6f. Defense-in-depth metric/scope/int validation in Query Sub-Agent, _build_lightweight_evidence() & E2E LLM
        from app.agents.graph.planning import validate_dag
        from app.agents.graph.report import _build_lightweight_evidence

        sanitized_tasks = validate_dag(
            [
                {
                    "task_id": "Q1",
                    "role": "query",
                    "question": "查询 2026-09-07 杨浦区日充电量前 5 街道",
                    "extra_params": {"metric": "充电量", "scope": "杨浦区", "slot": "18:00", "top_n": "5"},
                    "output_id": "main",
                },
                {
                    "task_id": "Q2",
                    "role": "query",
                    "question": "全市有多少根充电桩",
                    "extra_params": {"metric": "unknown_garbage", "scope": "全市", "top_n": "invalid"},
                    "output_id": "alt",
                },
            ]
        )
        assert sanitized_tasks[0]["extra_params"] == {
            "metric": "充电量", "scope": "杨浦区", "slot": "18:00", "top_n": "5",
        }
        assert sanitized_tasks[1]["extra_params"] == {
            "metric": "unknown_garbage", "scope": "全市", "top_n": "invalid",
        }

        # Malformed scope/window/coverage strings never crash lightweight evidence builder
        ev_safe = _build_lightweight_evidence({"scope": "全市", "window": "bad", "coverage": "bad"})
        assert ev_safe.scope == {} and ev_safe.window == {} and ev_safe.coverage == {}

        # E2E: valid string scope compiles. A malformed numeric condition is not dropped.
        orc_scope_llm = _make_orchestrator(ports_off, llm_enabled=True)
        for idx, extra in enumerate((
            {"metric": "pile_count", "scope": "全市"}, {"metric": "pile_count", "scope": "全市", "top_n": "invalid"},
        )):
            plan = {"action": "execute", "return_direct": True, "tasks": [{
                "task_id": "Q1", "role": "query", "question": "全市有多少根充电桩", "extra_params": extra,
            }]}
            planner = AsyncMock(side_effect=[plan, {"action": "direct", "direct_reply": "条件格式错误。"}])
            ports_off.calls.clear()
            with patch("app.agents.graph.nodes.understand.generate_json", new=planner):
                result, _ = await _stream_turn(orc_scope_llm, "全市有多少根充电桩", session_id=f"sc6-scope-{idx}")
            if idx == 0:
                assert result["status"] == "answered" and planner.await_count == 1
                assert result["table"]["rows"] == [{"pile_count": 250}]
            else:
                assert not ports_off.calls and result["outputs"][0]["status"] == "insufficient"

    asyncio.run(run())
