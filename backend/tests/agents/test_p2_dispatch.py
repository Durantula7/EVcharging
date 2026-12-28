"""Unified DAG ordering, verified streaming, evidence pool reuse, and recovery across partial failures."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest

from app.agents.graph.dispatch import approve_followup
from app.agents.graph.planning import validate_dag
from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.schemas.chat import ChatTurnData

FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"
BOTH = "长海路街道最新完整窗口比过去五天同一时段变化多少？下个时段有过载风险吗？"
SCOPE = {"district": "杨浦区", "street": "长海路街道"}


@pytest.fixture(autouse=True)
def isolated_history(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "test.db"))
    reset_chat_history_store()
    yield
    reset_chat_history_store()


def build(ports, **kwargs):
    return AgentOrchestrator(ports=ports, settings=AgentSettings(llm_enabled=False, **kwargs))


async def ask(agent, question=BOTH, sid="window-test", **kwargs):
    req = ChatTurnRequest(session_id=sid, message=question, **kwargs)
    stream = [e async for e in agent.stream_turn(req)]
    assert [e["type"] for e in stream if e["type"] in ("error", "final")] == ["final"], stream[-1]
    data = stream[-1]["data"]
    ChatTurnData.model_validate(data)
    return data, stream


def calls(ports):
    return [item["port"] for item in ports.calls]


def test_single_preview_only_after_verification_and_gaps_are_not_zero():
    async def run():
        ports = SamplePorts("missing_slot")
        agent = build(ports)
        curve, stream = await ask(agent, FIRST)
        output = curve["outputs"][0]
        coverage = output["evidence"][0]["coverage"]
        assert coverage["rows"] == 95 and coverage["图表时段数"] == 96
        assert coverage["无负荷记录的时段"] == [71]
        assert output["table"]["rows"][70]["charge_load_kw"] is None
        verified = next(i for i, e in enumerate(stream) if e.get("stage") == "verify" and e["status"] == "ok")
        preview = next(i for i, e in enumerate(stream) if e["type"] == "partial")
        assert verified < preview
        for scenario in ("duplicate", "truncated"):
            ports.scenario = scenario
            invalid, events = await ask(agent, FIRST, sid=f"invalid-{scenario}")
            assert invalid["outputs"][0]["status"] == "insufficient" and not invalid["link"]
            assert not any(e["type"] == "partial" for e in events)

    asyncio.run(run())


def test_explicit_scope_engine_and_window_take_priority():
    async def run():
        ports = SamplePorts()
        agent = build(ports)
        for idx, question in enumerate(
            (
                "看长海路街道 9 月 8 日全天负荷",
                "用 HBase 看长海路街道最新完整窗口比前五天同期怎样",
                "用 Hive 查询最新窗口的充电负荷",
                "不在此处街道最新窗口的充电负荷",
            )
        ):
            data, _ = await ask(agent, question, sid=f"bound-{idx}")
            assert data["status"] in ("boundary", "clarify") and not ports.calls, question

        curve, _ = await ask(agent, "看长海路街道 2026 年 9 月 5 日全天负荷", sid="date-ok")
        assert calls(ports) == ["hbase"] and "2026-09-05" in curve["answer"]
        ports.calls.clear()

        rejected, _ = await ask(agent, "9 月 7 日 18:00 最新窗口比前五天同期怎样", sid="slot-mismatch")
        assert calls(ports) == ["realtime"] and "指定时段不符" in rejected["answer"]
        ports.calls.clear()

        current, _ = await ask(agent, "长海路街道最新负荷是多少", sid="current-only")
        assert calls(ports) == ["realtime"]
        assert current["outputs"][0]["window"]["slot"] == 79 and "4,728.10" in current["answer"]

    asyncio.run(run())


@pytest.mark.parametrize(("slow", "first_output"), [("forecast", "comparison"), ("hive", "risk")])
def test_three_turns_reverse_order_and_restart_without_parent_turn_id(slow, first_output):
    async def run():
        ports = SamplePorts(delays={slow: 0.12, "realtime": 0.005})
        agent = build(ports)
        first, _ = await ask(agent, FIRST)
        assert first["outputs"][0]["status"] == "ok" and first["table"]["row_count"] == 96
        assert first["outputs"][0]["evidence"][0]["coverage"]["部分网格缺测的时段"] == [79]
        assert first["link"]["focus"] == "杨浦区" and first["link"]["street"] == "长海路街道"
        assert calls(ports) == ["hbase"]

        # Turn 2: natural session memory (NO parent_turn_id!)
        second, stream = await ask(agent, SECOND)
        assert stream[-1]["meta"]["mode"] == "mock"
        assert calls(ports)[:2] == ["hbase", "realtime"] and set(calls(ports)[2:]) == {"hive", "forecast"}
        assert abs(ports.calls[2]["at"] - ports.calls[3]["at"]) < 0.12
        by_id = {item["task_id"]: item for item in second["plan"]}
        assert by_id["B"]["depends_on"] == by_id["C"]["depends_on"] == ["A"]
        assert by_id["D"]["depends_on"] == ["A", "B"] and by_id["E"]["depends_on"] == ["C"]
        assert by_id["C"]["inputs"]["window"]["slot"] == 79 and by_id["C"]["inputs"]["horizon"] == 1
        partial = [e["output"] for e in stream if e["type"] == "partial"]
        assert len(partial) == 2 and partial[0]["output_id"] == first_output
        comparison, risk = second["outputs"]
        assert comparison["window"]["slot"] == 79 and comparison["facts"]["observed_counts"] == [39, 39, 39, 40, 40, 37]
        assert comparison["facts"]["change_pct"] == -4.04
        assert comparison["chart_spec"]["highlights"][0]["from"] == comparison["facts"]["baseline_kw"]
        assert comparison["table"] == second["table"] and comparison["link"]["slot"] == 79
        assert risk["link"]["slot"] == 80 and risk["facts"]["overload_count"] == 0
        assert all(out["status"] == "ok" and all(c["passed"] for c in out["checks"]) for out in second["outputs"])
        assert [o["output_id"] for o in second["outputs"]] == ["comparison", "risk"]
        assert "window_evidence" not in second["snapshot"]

        # Simulate restart + Turn 3: reuses latest & history from chat_evidence, only 1 hive details read!
        agent = build(ports)
        ports.calls.clear()
        third, _ = await ask(agent, THIRD)
        assert calls(ports) == ["hive"]
        assert len(third["outputs"]) == 1 and "方向不同" in third["answer"]
        facts = third["outputs"][0]["facts"]
        assert (facts["common_count"], facts["change_pct"], facts["observed_change_pct"]) == (34, 1.56, -4.04)
        assert third["chart_spec"]["highlights"][0]["from"] == facts["baseline_kw"]
        assert facts["baseline_kw"] != comparison["facts"]["baseline_kw"]
        assert "100_122" in facts["common_grid_ids"]
        assert third["outputs"][0]["window"] == comparison["window"]
        assert third["trace"][-1]["row_count"] == 240
        assert {p["attempt"] for p in third["plan"] if p["task_id"] == "D"} == {1, 2}
        assert all(s["status"] != "running" for s in third["steps"])

        # Turn 4 after restart: reuses latest + history + details -> ZERO DB calls!
        ports.calls.clear()
        fourth, _ = await ask(build(ports), "排除缺测影响后还在下降吗？只看这次对比，不更新窗口。")
        assert not ports.calls and fourth["outputs"][0]["facts"] == facts
        assert get_chat_history_store().get_turn("window-test", second["turn_id"])["result"]["outputs"][1] == risk

    asyncio.run(run())


@pytest.mark.parametrize(
    ("scenario", "comparison", "risk"),
    [
        ("forecast_timeout", "ok", "unavailable"),
        ("no_forecast", "ok", "empty"),
        ("midnight", "ok", "out_of_range"),
        ("hive_timeout", "unavailable", "ok"),
        ("pending", "insufficient", "insufficient"),
        ("stale", "ok", "ok"),
        ("duplicate", "insufficient", "ok"),
        ("truncated", "insufficient", "insufficient"),
        ("overload", "ok", "ok"),
        ("empty", "empty", "empty"),
    ],
)
def test_failed_branch_preserves_accepted_data(scenario, comparison, risk):
    async def run():
        ports = SamplePorts(scenario)
        data, events = await ask(build(ports), sid=f"fail-{scenario}")
        first, second = data["outputs"]
        assert (first["status"], second["status"]) == (comparison, risk)
        if scenario in ("pending", "empty"):
            assert calls(ports) == ["realtime"] and not data["table"]
        if (comparison == "ok") != (risk == "ok"):
            assert events[-1]["meta"]["status"] == "partial"
            assert data["primary_output_id"] == ("risk" if risk == "ok" else "comparison")
            assert data["table"] and len(data["outputs"]) == 2
        if risk != "ok":
            assert "overload_count" not in second["facts"] and second["table"] is None
        if scenario == "stale":
            assert events[-1]["meta"]["stale"] and "过期" in str(first["limitations"])
        if scenario == "midnight":
            assert second["window"]["slot"] == 1 and second["window"]["date"] == "2026-09-08"
            assert "forecast" not in calls(ports)
        if scenario == "overload":
            assert second["facts"]["overload_count"] == 40

    asyncio.run(run())


def test_four_steps_horizon_reuses_session_window():
    async def run():
        ports = SamplePorts()
        agent = build(ports)
        await ask(agent, BOTH, sid="h4")
        ports.calls.clear()
        forecast, _ = await ask(agent, "同一窗口往后四个时段有过载风险吗？", sid="h4")
        assert calls(ports) == ["forecast"]
        assert forecast["outputs"][0]["window"]["target_slots"] == [80, 81, 82, 83]
        assert forecast["outputs"][0]["facts"]["overload_count"] == 40

    asyncio.run(run())


def test_invalid_dag_and_unapproved_followup_requests():
    valid_tasks = [
        {"task_id": "A", "role": "query", "question": "读取最新窗口", "source_hint": "realtime", "goal": "latest"},
        {"task_id": "W", "role": "analysis", "operator_id": "multi_compare", "params": {"mode": "current"}, "depends_on": ["A"]},
    ]
    assert len(validate_dag(valid_tasks, evidence_index=[], remaining=10.0)) == 2

    # Safety-baseline rejections
    bad_cases = [
        # Raw SQL forbidden in Main Agent plan
        [{**valid_tasks[0], "sql": "SELECT 1"}],
        # Cycle
        [{**valid_tasks[0], "depends_on": ["W"]}, valid_tasks[1]],
        # Unknown role
        [{**valid_tasks[0], "role": "superuser"}],
        # Unregistered operator
        [valid_tasks[0], {**valid_tasks[1], "operator_id": "hack_db"}],
        # Missing dependency
        [{**valid_tasks[0], "depends_on": ["missing"]}],
        # Nonexistent reuse_evidence_id
        [{**valid_tasks[0], "reuse_evidence_id": "not-in-session"}],
        # Forbidden system table in question
        [{**valid_tasks[0], "question": "SELECT * FROM mysql.user"}],
        # > 6 tasks
        [{"task_id": f"Q{i}", "role": "query", "question": "查询"} for i in range(7)],
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            validate_dag(bad, evidence_index=[], remaining=10.0)

    with pytest.raises(ValueError):
        validate_dag(valid_tasks, evidence_index=[], remaining=0.0)

    # Controlled 1-shot followup approval
    need = dict(goal="details", scope=SCOPE, window={"date": DAY, "slot": 79})
    evidence = dict(latest=dict(status="ok", scope=SCOPE, window={"date": DAY, "slot": 79}))
    seen: set[str] = set()
    assert not approve_followup(dict(need, scope={}), evidence, seen, 10.0)
    assert approve_followup(need, evidence, seen, 10.0)
    assert not approve_followup(need, evidence, seen, 10.0)


def test_main_agent_llm_can_plan_flexible_multi_output_dag():
    async def run():
        ports = SamplePorts()
        agent = build(ports)
        agent._probed = True
        plan = {
            "action": "execute",
            "tasks": [
                {"task_id": "anchor", "role": "query", "question": "读取长海路街道最新窗口负荷", "source_hint": "realtime", "goal": "latest", "evidence_key": "latest", "extra_params": {"scope": SCOPE}},
                {"task_id": "hist", "role": "query", "question": "查询前 3 天历史同期负荷", "source_hint": "hive", "goal": "history", "evidence_key": "history", "depends_on": ["anchor"], "extra_params": {"scope": SCOPE, "days": 3}},
                {"task_id": "power", "role": "analysis", "title": "已完成窗口", "operator_id": "multi_compare", "params": {"mode": "current"}, "depends_on": ["anchor"], "output_id": "current"},
                {"task_id": "delta", "role": "analysis", "title": "同期对比", "operator_id": "period_compare", "params": {"days": 3, "common_only": False}, "depends_on": ["hist", "anchor"], "output_id": "comparison"},
                {"task_id": "series", "role": "query", "title": "街道全天负荷", "question": "查询长海路街道 2026-09-07 全天负荷曲线", "source_hint": "hbase", "goal": "curve", "evidence_key": "curve", "extra_params": {"scope": SCOPE, "date": DAY}, "output_id": "curve"},
            ],
        }
        with (
            patch.object(type(agent.llm_client), "is_configured", new_callable=PropertyMock, return_value=True),
            patch("app.agents.graph.nodes.understand.generate_json", AsyncMock(return_value=plan)),
            patch("app.agents.analysis.graph.generate_json", AsyncMock(return_value={"common_only": False, "need_data": None})) as analyze,
        ):
            data, _ = await ask(agent, "长海路街道把刚结束的用电读数单列，跟往常三日相同刻度比一比，再附日内折线", sid="flex-dag")
            assert [o["output_id"] for o in data["outputs"]] == ["current", "comparison", "curve"]
            assert data["outputs"][1]["facts"]["days"] == 3
            assert all(o["status"] == "ok" for o in data["outputs"])
            analyze.assert_awaited_once()
            assert "SELECT" not in analyze.await_args.args[1]
            assert set(calls(ports)) == {"hbase", "hive", "realtime"}

    asyncio.run(run())


def test_explicit_historical_query_and_followup_match_latest_without_realtime():
    async def run():
        ports = SamplePorts()
        agent = build(ports)
        observed, _ = await ask(agent, BOTH, sid="obs")
        fixed, _ = await ask(agent, THIRD, sid="obs")
        ports.calls.clear()

        historical, _ = await ask(agent, "用 Hive 查长海路街道 9 月 7 日 19:30 比前五天同期怎样？", sid="hist")
        assert calls(ports) == ["hive"]
        assert historical["outputs"][0]["facts"] == observed["outputs"][0]["facts"]
        assert historical["plan"][0]["depends_on"] == []
        assert historical["plan"][0]["inputs"]["window"]["slot"] == 79
        assert all(e["expected_source"] == "hive" for e in historical["outputs"][0]["evidence"])

        ports.calls.clear()
        common, _ = await ask(build(ports), THIRD, sid="hist")
        assert common["outputs"][0]["facts"] == fixed["outputs"][0]["facts"] and calls(ports) == ["hive"]

        ports.calls.clear()
        repeat, _ = await ask(build(ports), THIRD, sid="hist")
        assert repeat["outputs"][0]["facts"] == fixed["outputs"][0]["facts"] and not ports.calls

        previous, _ = await ask(agent, "长海路街道 9月5日第75段跟昨天同期的负荷相比怎样", sid="prev1")
        assert calls(ports) == ["hive"] and previous["outputs"][0]["facts"]["days"] == 1
        assert previous["outputs"][0]["window"]["slot"] == 75
        assert [r["date"] for r in previous["table"]["rows"]] == ["2026-09-04", "2026-09-05"]

    asyncio.run(run())


def test_scope_switch_and_wrong_sample_size_rejected():
    async def run():
        ports = SamplePorts()
        agent = build(ports)
        await ask(agent, BOTH, sid="switch-scope")
        ports.calls.clear()

        wrong, _ = await ask(agent, "只比较七天都有记录的网格", sid="switch-scope")
        assert wrong["status"] == "boundary" and not ports.calls

        update, _ = await ask(agent, "换成浦东", sid="switch-scope")
        assert calls(ports) == ["realtime", "hive"]
        out = update["outputs"][0]
        assert out["output_id"] == "comparison" and out["status"] == "ok"
        assert all(e["scope"] == {"district": "浦东新区"} for e in out["evidence"])

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["target_slot", "issued_at", "scope", "batch", "threshold", "capacity", "placeholder"])
def test_misaligned_forecast_is_never_a_zero_warning(invalid):
    class InvalidForecast(SamplePorts):
        async def forecast_read(self, kind, filters=None):
            result = await super().forecast_read(kind, filters)
            row = result["rows"][0]
            if invalid == "placeholder":
                result["placeholder"] = True
            else:
                row.update(
                    {
                        "target_slot": {"target_slot": 81},
                        "issued_at": {"issued_at": DAY + "T08:00:00+08:00"},
                        "scope": {"district": "浦东新区"},
                        "batch": {"batch_id": "another"},
                        "threshold": {"overload_threshold": None},
                        "capacity": {"capacity_kw": 0},
                    }[invalid]
                )
            return result

    data, _ = asyncio.run(ask(build(InvalidForecast()), sid=f"bad-fc-{invalid}"))
    assert data["outputs"][0]["status"] == "ok"
    second = data["outputs"][1]
    assert second["status"] == "insufficient" and not second["facts"]


def test_zero_history_is_not_a_percentage():
    class ZeroBaseline(SamplePorts):
        async def select(self, *args, **kwargs):
            output = await super().select(*args, **kwargs)
            for row in output["rows"]:
                if row["date"] < DAY:
                    row["charge_load_kw"] = 0.0
            return output

    data, _ = asyncio.run(ask(build(ZeroBaseline()), sid="zero-base"))
    out = data["outputs"][0]
    assert out["status"] == "ok" and out["facts"]["change_pct"] is None
    assert "基线为零" in out["answer"] and "%" not in out["answer"]


def test_deadline_returns_already_verified_comparison():
    async def run():
        agent = build(SamplePorts(delays={"forecast": 4}), chat_turn_timeout_sec=1)
        data, stream = await ask(agent, sid="deadline-partial")
        assert stream[-1]["meta"]["status"] == "partial"
        assert [o["status"] for o in data["outputs"]] == ["ok", "unavailable"]
        assert not any(t["status"] in ("pending", "running") for t in data["plan"])

    asyncio.run(run())


def test_closing_stream_cancels_unfinished_reads_and_persists_partial():
    class SlowForecast(SamplePorts):
        cancelled = False

        async def forecast_read(self, kind, filters=None):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    async def run():
        ports = SlowForecast()
        agent = build(ports)
        stream = agent.stream_turn(ChatTurnRequest(session_id="stop", message=BOTH))
        async for event in stream:
            if event.get("output"):
                break
        await stream.aclose()
        for _ in range(20):
            if ports.cancelled:
                break
            await asyncio.sleep(0.02)
        assert ports.cancelled
        # Disconnect resilience: already-verified comparison output was persisted as partial!
        saved = get_chat_history_store().get_session("stop")
        assert saved is not None and len(saved["turns"]) == 1
        assert saved["turns"][0]["status"] == "partial"

        fresh, _ = await ask(agent, FIRST, sid="stop-fresh")
        assert fresh["outputs"][0]["output_id"] == "main"

    asyncio.run(run())
