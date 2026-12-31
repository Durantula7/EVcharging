"""Real v2 streaming, budgets, evidence and persistence with scripted decisions."""
import asyncio
from collections import Counter

import pytest

from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.schemas.chat import ChatTurnRequest

SCOPE = {"district": "杨浦区", "street": "长海路街道"}
BOTH = "长海路街道最新完整窗口比前五天同期怎样，下一段有风险吗？"
LOAD = "compare_realtime_load"
RISK = "analyze_forecast_risk"
FAULT = "diagnose_fault_window"


@pytest.fixture
def ports():
    source = SamplePorts()
    try:
        yield source
    finally:
        source.db.close()


def invoke(name, scope=SCOPE, **kwargs):
    return dict(tool=name, arguments=dict(objective="按给定范围核实业务数据", scope=scope, **kwargs))


def model(ports, *calls, prompts=None, **settings):
    async def decide(system, payload, purpose):
        assert purpose == "main"  # Deterministic actions never delegate computation to a model.
        observed = payload["observations"]
        if prompts is not None:
            prompts.append(payload)
        if not observed:
            return {"action": "call", "calls": list(calls)}
        return dict(action="answer", answer="已核实的结果见各项明细。",
                    refs=[c["result_id"] for c in observed if c["status"] == "ok"])
    options = AgentSettings(_env_file=None, llm_enabled=False, **settings)
    return AgentOrchestrator(ports=ports, decide=decide, settings=options)


def ask(agent, *, text=BOTH, focus=None, sid="business"):
    async def collect():
        request = ChatTurnRequest(contract_version=2, session_id=sid, message=text, focus_ref=focus)
        return [event async for event in agent.stream_turn(request)]
    events = asyncio.run(collect())
    assert [e["type"] for e in events if e["type"] in {"final", "error"}] == ["final"]
    data = events[-1]["data"]
    assert [event["output"] for event in events if event["type"] == "result"] == data["outputs"]
    return data


def calls(ports):
    return Counter(c["port"] for c in ports.calls)


@pytest.mark.parametrize("scenario", ["missing_slot", "duplicate", "truncated"])
def test_curve_stream_never_fills_gaps_with_zero_or_emits_unverified_data(ports, scenario):
    ports.scenario = scenario
    agent = AgentOrchestrator(ports=ports, settings=AgentSettings(_env_file=None, llm_enabled=False))
    result, = ask(agent, text="看长海路街道 9 月 7 日全天负荷")["outputs"]
    if scenario == "missing_slot":
        coverage = result["evidence"][0]["coverage"]
        assert coverage["rows"] == 95 and coverage["图表时段数"] == 96
        assert coverage["无负荷记录的时段"] == [71]
        assert result["table"]["rows"][70]["charge_load_kw"] is None
    else:
        assert result["status"] == "insufficient" and not result["link"]
        assert not (result.get("table") or {}).get("rows")


@pytest.mark.parametrize("slow,first_key", [("forecast", "change_pct"), ("mysql", "overload_count")])
def test_reverse_completion_reuses_exact_window_after_restart(ports, slow, first_key):
    prompts = []
    ports.delays[slow] = .15
    data = ask(model(ports, invoke(LOAD), invoke(RISK), prompts=prompts))
    assert data["status"] == "answered"
    assert first_key in data["outputs"][0]["facts"]
    assert calls(ports) == {"realtime": 1, "forecast": 1, "mysql": 1}
    assert data["usage"]["reads"] == 3 and data["usage"]["calls"] == 2
    assert [len(p["observations"]) for p in prompts] == [0, 2]
    cards = data["outputs"]
    comparison = next(c for c in cards if "change_pct" in c["facts"])
    forecast = next(c for c in cards if "overload_count" in c["facts"])
    assert comparison["facts"]["change_pct"] == -4.04
    assert forecast["window"]["origin_slot"] == comparison["window"]["slot"] == 79
    assert len(set(comparison["evidence_ids"]) & set(forecast["evidence_ids"])) == 1
    focus = dict(turn_id=data["turn_id"], result_id=comparison["result_id"])
    refs = [dict(result_id=comparison["result_id"], use="window")]
    ports.calls.clear()
    ports.delays.clear()
    reset_chat_history_store()
    follow = ask(model(ports, invoke(LOAD, sample_policy="common", references=refs)),
                 focus=focus, text="只比较六天都有记录的网格。")
    fixed = follow["outputs"][0]
    assert fixed["facts"]["common_count"] == 34 and fixed["facts"]["change_pct"] == 1.56
    assert set(comparison["evidence_ids"]) < set(fixed["evidence_ids"])
    assert calls(ports) == {"mysql": 1}
    ports.calls.clear()
    one_hour = ask(model(ports, invoke(RISK, references=refs, horizon=4)),
                   focus=focus, text="同一窗口往后四个时段有过载风险吗？")
    assert one_hour["outputs"][0]["window"]["target_slots"] == [80, 81, 82, 83]
    assert one_hour["outputs"][0]["facts"]["overload_count"] == 40
    assert calls(ports) == {"forecast": 1}


@pytest.mark.parametrize("scenario", [
    "forecast_timeout", "no_forecast", "midnight", "mysql_timeout", "pending", "stale",
    "duplicate", "truncated", "overload", "empty",
])
def test_failures_are_scoped_and_no_branch_invents_a_zero(ports, scenario):
    ports.scenario = scenario
    data = ask(model(ports, invoke(LOAD), invoke(RISK)))
    assert len(data["outputs"]) == 2
    daily = next(o for o in data["outputs"] if "同期比较" in o["title"])
    risk = next(o for o in data["outputs"] if "预测风险" in o["title"])
    if scenario in {"pending", "empty", "truncated", "stale"}:
        assert calls(ports) == {"realtime": 1}
        assert not any(o["status"] == "ok" for o in data["outputs"])
    elif scenario == "overload":
        assert daily["status"] == risk["status"] == "ok"
        assert risk["facts"]["overload_count"] == 40
    else:
        assert data["status"] == "partial"
        working, failed = (risk, daily) if scenario in {"mysql_timeout", "duplicate"} else (daily, risk)
        assert working["status"] == "ok" and failed["status"] != "ok"
        assert data["primary_result_id"] == working["result_id"] and data["unmet"]
    if risk["status"] != "ok":
        assert not risk["table"] and "overload_count" not in risk["facts"]
    if scenario == "midnight":
        assert risk["window"]["date"] == "2026-09-08" and risk["window"]["slot"] == 1
        assert not calls(ports)["forecast"]
    if scenario == "forecast_timeout":
        assert "预测查询超时" in data["answer"] and daily["facts"]["change_pct"] == -4.04


@pytest.mark.parametrize("bad", ["district", "slot", "missing"])
def test_unauthorized_or_misaligned_reference_never_substitutes_a_new_anchor(ports, bad):
    first = ask(model(ports, invoke(LOAD)))
    rid = first["outputs"][0]["result_id"]
    scope = {"district": "浦东新区"} if bad == "district" else dict(SCOPE)
    if bad == "slot":
        scope["slot"] = 73
    refs = [dict(result_id="absent" if bad == "missing" else rid, use="window")]
    ports.calls.clear()
    data = ask(model(ports, invoke(LOAD, scope, sample_policy="common", references=refs)))
    assert not ports.calls and data["status"] != "answered"
    assert not data["outputs"][0]["facts"]


def test_reversed_district_calls_do_not_share_or_conflate_local_measurements(ports, monkeypatch):
    read = ports.realtime_read

    async def controlled(kind, filters=None):
        if filters["district"] == "杨浦区":
            await asyncio.sleep(.15)
        return await read(kind, filters)

    monkeypatch.setattr(ports, "realtime_read", controlled)
    prompts = []
    calls_for_two = [invoke(LOAD, {"district": name}, sample_policy="current")
                     for name in ("杨浦区", "浦东新区")]
    result = ask(model(ports, *calls_for_two, prompts=prompts), text="比较两区当前负荷。")
    assert [len(p["observations"]) for p in prompts] == [0, 2]
    assert calls(ports) == {"realtime": 2}
    cards = result["outputs"]
    assert not set(cards[0]["evidence_ids"]) & set(cards[1]["evidence_ids"])
    for item, district in zip(cards, ["浦东新区", "杨浦区"], strict=True):
        assert item["evidence"][0]["scope"] == {"district": district}
        expected = ports.db.execute("""SELECT SUM(charge_load_kw) FROM dws_panel JOIN dim_grid USING(grid_id)
                                       WHERE date=? AND slot=79 AND district=?""", (DAY, district)).fetchone()[0]
        assert item["facts"]["current_value"] == pytest.approx(expected)


def test_coverage_proof_is_persisted_with_bound_conditions_and_reverified(ports):
    source = {"district": "浦东新区"}
    decision = invoke(LOAD, source, sample_policy="common_if_different", check_coverage=True)
    result = ask(model(ports, decision), text="请核实浦东新区各日有效网格是否相同。")
    card, = result["outputs"]
    assert card["facts"]["same_keys"] is True and len(card["evidence_ids"]) == 3
    proof = get_chat_history_store().get_evidence("business", card["evidence_ids"][-1])
    assert proof["kind"] == "coverage" and proof["task_id"]
    assert proof["trace"]["params"]["district"] == source["district"]
    assert proof["trace"]["params"]["slot"] == 79 and proof["trace"]["row_count"] == 1
    assert len(proof["rows"]) == 1


@pytest.mark.parametrize("flag", ["queue_enabled", "overload_enabled"])
def test_disabled_batch_rule_is_not_reported_as_zero_warnings(ports, monkeypatch, flag):
    read = ports.forecast_read

    async def revised_batch(*args, **kwargs):
        out = await read(*args, **kwargs)
        for row in out["rows"]:
            row.update(predicted_charging_veh_count=9, pile_count=10, queue_threshold=.8)
            row[flag] = False
        return out

    monkeypatch.setattr(ports, "forecast_read", revised_batch)
    result, = ask(model(ports, invoke(RISK)))["outputs"]
    assert result["status"] == "ok" and result["facts"][flag] is False
    assert result["facts"][flag.replace("enabled", "count")] is None
    assert ("无法判断排队风险" if flag == "queue_enabled" else "无法判断过载风险") in result["answer"]


@pytest.mark.parametrize("invalid", ["target_slot", "issued_at", "scope", "batch", "threshold", "capacity", "placeholder"])
def test_misaligned_forecast_never_becomes_a_zero_warning(ports, monkeypatch, invalid):
    read = ports.forecast_read

    async def corrupt(kind, filters=None):
        result = await read(kind, filters)
        if invalid == "placeholder":
            result["placeholder"] = True
        else:
            result["rows"][0].update({
                "target_slot": {"target_slot": 81},
                "issued_at": {"issued_at": DAY + "T08:00:00+08:00"},
                "scope": {"district": "浦东新区"}, "batch": {"batch_id": "another"},
                "threshold": {"overload_threshold": None}, "capacity": {"capacity_kw": 0},
            }[invalid])
        return result

    monkeypatch.setattr(ports, "forecast_read", corrupt)
    data = ask(model(ports, invoke(LOAD), invoke(RISK)))
    assert data["status"] == "partial"
    assert next(o for o in data["outputs"] if o["status"] == "ok")["facts"]["change_pct"] == -4.04
    assert not next(o for o in data["outputs"] if o["status"] != "ok")["facts"]


def test_zero_baseline_keeps_absolute_values_without_percentage(ports, monkeypatch):
    select = ports.select

    async def zero(*args, **kwargs):
        output = await select(*args, **kwargs)
        for row in output["rows"]:
            if row["date"] < DAY:
                row["charge_load_kw"] = 0.
        return output

    monkeypatch.setattr(ports, "select", zero)
    result, = ask(model(ports, invoke(LOAD)))["outputs"]
    assert result["facts"]["change_pct"] is None and result["facts"]["current_value"] == 4728.1
    assert "基线为零" in result["answer"] and "%" not in result["answer"]


@pytest.mark.parametrize("day,start,end,first,last", [
    (DAY, "2026-09-02", "2026-09-06", 69, 80),
    ("2026-09-06", "2026-09-03", "2026-09-05", 73, 76),
])
def test_historical_window_uses_complete_dates_and_valid_denominators(ports, day, start, end, first, last):
    scope = {"date": day, "slot_window": [first, last]}
    data = ask(model(ports, invoke(FAULT, scope, baseline_start=start, baseline_end=end)), text="诊断全市故障窗口")
    out, = data["outputs"]
    assert out["status"] == "ok" and calls(ports) == {"mysql": 4}
    facts = out["facts"]
    assert facts["fault_window"] == [first, last]
    assert (facts["date"], facts["baseline_start"], facts["baseline_end"]) == (day, start, end)
    assert out["link"]["slot"] == first and out["chart_spec"]["highlights"][0]["to"] == last

    def mean_load(a, b):
        return ports.db.execute("""
            SELECT AVG(kw) FROM (SELECT SUM(charge_load_kw) AS kw FROM dws_panel
              WHERE date BETWEEN ? AND ? AND slot BETWEEN ? AND ? AND missing_power=0 GROUP BY date, slot)
        """, (a, b, first, last)).fetchone()[0]

    assert facts["actual_window_avg_kw"] == round(mean_load(day, day), 2)
    assert facts["baseline_window_avg_kw"] == round(mean_load(start, end), 2)
    assert facts["fault_window_missing_power"] == (3 if day == DAY else 0)
    assert facts["fault_window_total_positions"] == (last-first+1) * 51
    assert "outside_window_missing_power" not in facts
    assert sum(d["missing_power_count"] for d in facts["district_ranking"]) == facts["fault_window_missing_power"]


@pytest.mark.parametrize("corruption", ["short_day", "lost_slot", "all_null"])
def test_incomplete_fault_baseline_never_produces_a_verified_comparison(ports, monkeypatch, corruption):
    select = ports.select

    async def incomplete(*args, **kwargs):
        result = await select(*args, **kwargs)
        if result["rows"] and "baseline_days" in result["rows"][0]:
            if corruption == "lost_slot":
                result["rows"].pop()
            elif corruption == "short_day":
                result["rows"][0]["baseline_days"] -= 1
            else:
                result["rows"][0]["baseline_load_kw"] = None
        return result

    monkeypatch.setattr(ports, "select", incomplete)
    data = ask(model(ports, invoke(FAULT, {"date": DAY})), text="诊断全市故障窗口")
    assert data["status"] != "answered"
    assert all("window_deviation_pct" not in o["facts"] for o in data["outputs"])
    assert any(e["error"] for o in data["outputs"] for e in o["evidence"])


def test_verified_results_survive_read_budget_and_deadline(ports):
    limited = ask(model(ports, invoke(LOAD, sample_policy="common_if_different"), chat_max_reads=2))
    assert limited["status"] == "partial" and limited["usage"]["reads"] == 2
    assert limited["outputs"][0]["facts"]["change_pct"] == -4.04 and limited["unmet"]
    ports.delays["forecast"] = 5
    slow = ask(model(ports, invoke(LOAD), invoke(RISK), chat_turn_timeout_sec=1), sid="deadline")
    assert slow["status"] == "partial"
    assert any(o["facts"].get("change_pct") == -4.04 for o in slow["outputs"])


def test_closing_stream_cancels_pending_forecast_and_preserves_verified_result(ports, monkeypatch):
    cancelled = []

    async def slow(*args, **kwargs):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(ports, "forecast_read", slow)
    agent = model(ports, invoke(LOAD), invoke(RISK))

    async def stop():
        stream = agent.stream_turn(ChatTurnRequest(contract_version=2, session_id="stop", message=BOTH))
        async for event in stream:
            if event.get("output"):
                break
        await stream.aclose()

    asyncio.run(stop())
    assert cancelled == [True]
    saved = get_chat_history_store().get_session("stop")
    assert len(saved["turns"]) == 1 and saved["turns"][0]["status"] == "partial"
    # A fresh session has no risk evidence from the cancelled branch.
    incomplete = ask(model(ports, invoke(LOAD)), sid="fresh")
    assert incomplete["status"] == "partial" and any("风险" in item for item in incomplete["unmet"])
    assert ask(model(ports, invoke(LOAD)), sid="single",
               text="长海路街道最新完整窗口比前五天同期怎样？")["status"] == "answered"
