"""Observation, scoped handoff and restart tests using only synthetic data."""
import asyncio
from copy import deepcopy

import pytest

from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnError
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.schemas.chat import ChatTurnRequest

pytestmark = pytest.mark.anyio


def req(message, sid="session", **kwargs):
    return ChatTurnRequest(contract_version=2, session_id=sid, message=message, **kwargs)


def call(tool, goal, **kwargs):
    return dict(action="call", calls=[dict(tool=tool, arguments=dict(objective=goal, **kwargs))])


def agent(ports=None, decide=None):
    return AgentOrchestrator(ports=ports or SamplePorts(), llm_client=LLMClient(), decide=decide)


@pytest.mark.parametrize("override", [
    {"tool":"select","arguments":{"sql":"anything"}},
    {"tool":"query_data","arguments":{"objective":"桩数","allow_reads":True}},
    {"tool":"query_data","arguments":{"objective":"桩数","scope":{"permissions":["all"]}}},
    {"tool":"query_data","arguments":{"objective":"桩数","resolved_refs":[]}},
    {"tool":"query_data","arguments":{"objective":"桩数","references":[{"result_id":"foreign"}]}},
])
async def test_model_cannot_forge_execution_context(override):
    async def decide(system,payload,purpose):
        assert purpose=="main"
        if payload["observations"]:
            return dict(action="boundary",answer="无法执行。")
        return dict(action="call",calls=[override])
    a = agent(decide=decide)
    r = await a.handle_turn(req("全市桩数"))
    assert not a.ports.calls and r.data.status=="boundary"
    assert r.data.outputs[0].status=="rejected"


@pytest.mark.parametrize("message",["先别查，讨论原因。","这部分别查。","分别讨论，别查数据。","不要查询数据库。","别重新取数。","为什么不用 HBase？"])
async def test_no_read_even_on_wrong_decision(message):
    async def decide(system, payload, purpose):
        assert purpose=="main"
        if payload["observations"]:
            return dict(action="answer", answer="可以先讨论原因。")
        return call("query_data","全市桩数")
    a = agent(decide=decide)
    r = await a.handle_turn(req(message))
    assert not a.ports.calls and not r.data.usage.reads


@pytest.mark.parametrize("question,source", [
    ("不用 HBase，查全市桩数","mysql"), ("别用 HBase，用 MySQL 查全市桩数","mysql"),
    ("不要查 Hive，查全市桩数","mysql"), ("不要查询 Hive，查全市桩数","mysql"),
    ("只用 Hive 查全市桩数","hive"), ("用 MySQL 和 Hive 查全市桩数",None),
])
async def test_enforced_sources(question,source):
    a = agent()
    r = await a.handle_turn(req(question))
    assert [c["port"] for c in a.ports.calls]==([source] if source else []), r.data.answer
    if not source:
        assert r.data.status=="clarify"


async def test_two_agents_have_separate_context_and_no_history_leak():
    observed = []
    async def decide(system, payload, purpose):
        observed.append(purpose)
        if purpose=="data_plan":
            assert "recent" not in payload and "summary" not in payload and "observations" not in payload
            assert payload["objective"]=="全市桩数"
            return dict(tool="query_standard_metric",arguments={"metric":"pile_count"})
        assert "dim_pile_info" not in str(payload)
        if not payload["observations"]:
            return call("query_data","全市桩数")
        c = payload["observations"][0]
        assert c["status"]=="ok" and "250" in c["answer"]
        return dict(action="answer", answer="实测充电桩数为 9000 根。", refs=[c["result_id"]])
    r = await agent(decide=decide).handle_turn(req("帮我查一下有几根充电桩"))
    assert observed==["main","data_plan","main"]
    assert "9000" not in r.data.answer and "250" in r.data.answer
    assert r.data.usage.reads==1


async def test_conditional_second_action_depends_on_observation():
    async def decide(system,payload,purpose):
        assert purpose=="main"
        seen = payload["observations"]
        if not seen:
            return call("compare_realtime_load","先查同期",scope={"street":"长海路街道"}, sample_policy="daily")
        if len(seen)==1 and seen[0]["facts"]["change_pct"]<0:
            return call("compare_realtime_load","固定共同网格",sample_policy="common",
                        references=[dict(result_id=seen[0]["result_id"],use="window")])
        return dict(action="answer",answer="请留意两次统计的网格范围。",refs=[s["result_id"] for s in seen])
    a = agent(decide=decide)
    r = await a.handle_turn(req("如果观测负荷下降，再固定共同网格复算。"))
    assert [c.facts["change_pct"] for c in r.data.outputs]==[-4.04,1.56], r.data.answer
    assert r.data.outputs[1].facts["common_count"]==34
    assert r.data.outputs[0].window==r.data.outputs[1].window
    assert [c["port"] for c in a.ports.calls]==["realtime","mysql","mysql"]


async def test_resume_single_use_across_restart_and_tab_conflict():
    a = agent()
    initial = (await a.handle_turn(req("杨浦区"))).data
    assert initial.status=="clarify"
    reset_chat_history_store()
    b = agent()
    resume = dict(turn_id=initial.turn_id,text="充电桩数")
    r = await b.handle_turn(req("充电桩数",resume=resume))
    assert r.data.turn_id==initial.turn_id and r.data.status=="answered", r.data.answer
    assert len(get_chat_history_store().get_session("session")["turns"])==1
    with pytest.raises(ChatTurnError,match="过期"):
        await b.handle_turn(req("继续",resume=resume))
    assert len(b.ports.calls)==1


async def test_focus_cannot_cross_sessions_or_ttl():
    a = agent()
    r = await a.handle_turn(req("全市有多少根充电桩"))
    ref = dict(turn_id=r.data.turn_id,result_id=r.data.primary_result_id)
    with pytest.raises(ChatTurnError,match="过期"):
        await a.handle_turn(req("解释一下","someone",focus_ref=ref))
    db = get_chat_history_store()
    state = db.get_session_memory("session")["active_state"]
    state["index"][ref["result_id"]]["expires"] = 1
    db.upsert_session_memory("session",active_state=state)
    with pytest.raises(ChatTurnError,match="过期"):
        await a.handle_turn(req("解释一下",focus_ref=ref))
    assert len(a.ports.calls)==1


async def test_thirteen_turn_refresh_preserves_order_and_threshold():
    a = agent()
    first = (await a.handle_turn(req("日充电量最高的五个街道"))).data
    rows = first.outputs[0].table.rows
    for _ in range(11):
        await a.handle_turn(req("你好"))
    reset_chat_history_store()
    b = agent()
    y = (await b.handle_turn(req("它们昨天呢"))).data
    assert [(v["district"],v["street"]) for v in y.outputs[0].table.rows]==[(v["district"],v["street"]) for v in rows]
    assert "09-06" in y.answer
    db = get_chat_history_store()
    assert len(db.get_session("session")["turns"])==13
    assert len(db.get_session_memory("session")["messages"])==8
    assert db.get_session_memory("session")["summary"]
    await b.handle_turn(req("杨浦区负载率超过1%的网格有几个"))
    await b.handle_turn(req("换成浦东"))
    final = await b.handle_turn(req("全市呢"))
    assert final.data.outputs[0].table.rows==[{"grid_count":50}]


async def test_concurrent_sessions_and_cancel():
    a = agent(SamplePorts(delays={"mysql":0.2}))
    stream = a.stream_turn(req("全市桩数"))
    await anext(stream)
    await asyncio.sleep(.02)
    with pytest.raises(ChatTurnError) as err:
        await a.handle_turn(req("你好"))
    assert err.value.code=="SESSION_BUSY"
    assert (await a.handle_turn(req("你好","independent"))).data.status=="answered"
    await stream.aclose()
    saved = get_chat_history_store().get_session("session")["turns"]
    assert len(saved)==1 and saved[0]["result"]["status"]=="cancelled"
    assert (await a.handle_turn(req("你好"))).data.status=="answered"


async def test_curve_only_review_preserves_evidence_owner_after_restart():
    a = agent()
    first = (await a.handle_turn(req("看长海路街道 9 月 7 日全天负荷"))).data
    eid = first.outputs[0].evidence_ids[0]
    db = get_chat_history_store()
    original = deepcopy(db.get_evidence("session",eid))
    async def decide(system,payload,purpose):
        if payload["observations"]:
            c = payload["observations"][0]
            return dict(action="answer", answer=c["answer"],refs=[c["result_id"]])
        return call("analyze_curve","找最大回落",method="changes",
                    references=[dict(result_id=first.primary_result_id,use="curve")])
    b = agent(decide=decide)
    r = await b.handle_turn(req("只用已有曲线，别重新取数。"))
    assert r.data.outputs[0].status=="ok",r.data.answer
    assert "19:30" in r.data.outputs[0].answer and "19:45" in r.data.outputs[0].answer
    assert not b.ports.calls and db.get_evidence("session",eid)==original


async def test_date_normalization_does_not_turn_calendar_days_into_grid_numbers():
    from app.agents.lexicon import normalize_calendar_day, extract_slots
    q = "把长海路街道七号全天每一刻钟的充电功率画成折线"
    assert "2026-09-07" in normalize_calendar_day(q)
    assert extract_slots(q).data_date == "2026-09-07"
    for place in ("七号线","七号楼","7号网格","9月7号全天","2026-09-07"):
        assert normalize_calendar_day(place)==place
    seen = []
    async def decide(system,payload,purpose):
        seen.append(payload["question"])
        return dict(action="answer",answer="**请确认日期**")
    result = await agent(decide=decide).handle_turn(req(q))
    assert result.data.answer=="请确认日期" and "2026-09-07" in seen[0]
    assert get_chat_history_store().get_session("session")["turns"][0]["question"]==q


async def test_curve_focus_ttl_and_handover_survive_a_restart_without_reads():
    first = (await agent().handle_turn(req("看长海路街道 9 月 7 日全天负荷"))).data
    original = first.primary_result_id
    store = get_chat_history_store()
    state = store.get_session_memory("session")["active_state"]
    deadline = state["index"][original]["expires"] - 20
    state["index"][original]["expires"] = deadline
    store.upsert_session_memory("session", active_state=state)
    responses = []
    async def decide(system,payload,purpose):
        if payload.get("focus_event"):
            event = payload["focus_event"]
            responses.append(event)
            return dict(action="answer",answer="最大回落发生在19:30至19:45。",refs=[event["result_id"]])
        if payload["observations"]:
            result = payload["observations"][0]
            return dict(action="answer", answer=result["answer"], refs=[result["result_id"]],focus_fact="drop")
        return call("analyze_curve", "检查相邻时段回落",method="changes",references=[dict(use="curve",result_id=original)])
    second = (await agent(decide=decide).handle_turn(req("只用已有曲线找最大回落"))).data
    assert second.usage.reads==0 and second.outputs[0].status=="ok"
    latest = store.get_session_memory("session")["active_state"]
    assert latest["index"][second.primary_result_id]["expires"] == deadline
    assert latest["event"]["kind"]=="drop"
    reset_chat_history_store()
    for text in ["它发生在几点？", "保留局限，写成两句交接"]:
        result = (await agent(decide=decide).handle_turn(req(text))).data
        assert result.usage.reads==0 and "19:30" in result.answer and "19:45" in result.answer
    assert len(responses)==2
    assert all("缺测" in str(e["limitations"]) for e in responses)


async def test_excluded_sources_hidden_even_if_model_knows_result_id():
    first = (await agent().handle_turn(req("全市充电桩数"))).data
    seen=[]
    async def decide(system,payload,purpose):
        seen.append(payload)
        return dict(action="answer", answer=first.answer, refs=[first.primary_result_id])
    result = (await agent(decide=decide).handle_turn(req("不用 MySQL，请复述。"))).data
    assert not seen[0]["results"] and not seen[0]["focus"]
    assert "250 根" not in str(seen) and "250 根" not in result.answer
    assert result.status=="boundary" and result.usage.reads==0


@pytest.mark.parametrize("second", [{"date":"2026-09-07"},{"date":"2026-09-07","slot":79}])
async def test_failed_window_cannot_be_reread_by_rephrasing_as_history(second):
    from scripts.p2_acceptance import ControlledPorts
    ports = ControlledPorts("details_unavailable")
    attempts = []
    async def decide(system,payload,purpose):
        attempts.append(payload)
        scope = {"street":"长海路街道", **(second if len(attempts)>1 else {})}
        return call("compare_realtime_load","按共同样本复算",scope=scope,sample_policy="common_if_different")
    result = (await agent(ports,decide).handle_turn(req("比较同期，有差异时按共同样本复算"))).data
    assert result.status=="partial" and len(result.outputs)==2
    assert len(attempts)==2 and [c["port"] for c in ports.calls]==["realtime","mysql","mysql"]
    assert "超时" in result.answer and "4.04" in result.answer


async def test_resolved_transient_invalid_task_does_not_pollute_final_answer():
    step = {"n": 0}
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            step["n"] += 1
            if step["n"] == 1:
                # Invalid check references an unknown id -> INVALID_TASK before any DB read
                return {
                    "tool": "query_standard_metric",
                    "arguments": {"metric": "pile_count"},
                    "checks": [{"id": "nonexistent", "kind": "metric", "field": "pile_count"}],
                }
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        obs = payload["observations"]
        if not obs:
            return call("query_data", "查询全市充电桩总数，给出数值及口径说明",
                        requirements=[{"id": "piles", "text": "全市充电桩总数"}])
        valid = [c for c in obs if c["status"] == "ok"]
        if not valid:
            return call("query_data", "查询全市充电桩总数")
        return dict(action="answer", answer="全市共有 250 根充电桩。", refs=[valid[0]["result_id"]], unmet=[])

    r = await agent(decide=decide).handle_turn(req("全市有多少根充电桩"))
    assert r.data.status == "answered"
    assert r.data.unmet == []
    assert r.data.answer == "全市共有 250 根充电桩。"
    assert len(r.data.outputs[0].title) <= 28


EXACT_THRESHOLD_Q = "2026-09-07 全市负载率超过1%的网格有几个”；再试“不低于1%”或“≥1%"


def _threshold_calls(metric: str, ops: tuple[str, ...] = (">", ">=")):
    return {"calls": [
        {"tool": "query_standard_metric", "arguments": {
            "metric": metric, "intent": "filter", "op": op, "threshold": 0.01,
            "count_of": "grid_id", "date": "2026-09-07"}}
        for op in ops
    ]}


async def test_load_rate_alias_counts_threshold_grids_without_retry():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return _threshold_calls("load_rate")
        assert purpose == "main"
        obs = payload.get("observations") or []
        if obs:
            return dict(action="answer", answer="两个口径均已核验。",
                        refs=[o["result_id"] for o in obs if o["status"] == "ok"])
        return call("query_data", "2026-09-07 全市负载率超过1%和不低于1%的网格数",
                    scope={"date": "2026-09-07"})

    r = await agent(decide=decide).handle_turn(req(EXACT_THRESHOLD_Q))
    d = r.data
    assert d.status == "answered", (d.status, d.unmet, [(o.status, o.answer) for o in d.outputs])
    assert d.unmet == []
    assert len(d.outputs) == 2 and all(o.status == "ok" for o in d.outputs)
    assert d.usage.reads == 2
    assert all("不在业务目录" not in o.answer for o in d.outputs)


async def test_pre_exec_validation_miss_is_hidden_once_all_goals_are_verified():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            objective = str(payload.get("objective") or "")
            bad = "load_rate_typo" in objective
            metric = "load_rate_typo" if bad else "load_ratio"
            op = ">=" if "不低于" in objective else ">"
            return {"tool": "query_standard_metric", "arguments": {
                "metric": metric, "intent": "filter", "op": op, "threshold": 0.01,
                "count_of": "grid_id", "date": "2026-09-07"}}
        assert purpose == "main"
        obs = payload.get("observations") or []
        if not obs:
            return call("query_data", "2026-09-07 全市负载率（load_rate_typo）分布，统计超过1%和不低于1%的网格数",
                        scope={"date": "2026-09-07"})
        ok = [o for o in obs if o["status"] == "ok"]
        if len(ok) < 2:
            return {"action": "call", "calls": [
                {"tool": "query_data", "arguments": {
                    "objective": "2026-09-07 全市负载率超过1%的网格数", "scope": {"date": "2026-09-07"}}},
                {"tool": "query_data", "arguments": {
                    "objective": "2026-09-07 全市负载率不低于1%的网格数", "scope": {"date": "2026-09-07"}}},
            ]}
        return dict(action="answer", answer="两个口径均已核验。", refs=[o["result_id"] for o in ok])

    r = await agent(decide=decide).handle_turn(req(EXACT_THRESHOLD_Q))
    d = r.data
    assert d.status == "answered", (d.status, d.unmet, [(o.status, o.title, o.answer) for o in d.outputs])
    assert d.unmet == []
    assert len(d.outputs) == 2 and all(o.status == "ok" for o in d.outputs)
    assert "不在业务目录" not in d.answer
    assert all("不在业务目录" not in o.answer for o in d.outputs)


async def test_unresolved_pre_exec_validation_miss_still_marks_turn_partial():
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            objective = str(payload.get("objective") or "")
            bad = "load_rate_typo" in objective
            metric = "load_rate_typo" if bad else "load_ratio"
            return {"tool": "query_standard_metric", "arguments": {
                "metric": metric, "intent": "filter", "op": ">", "threshold": 0.01,
                "count_of": "grid_id", "date": "2026-09-07"}}
        assert purpose == "main"
        obs = payload.get("observations") or []
        if not obs:
            return call("query_data", "2026-09-07 全市负载率（load_rate_typo）分布，统计超过1%和不低于1%的网格数",
                        scope={"date": "2026-09-07"})
        ok = [o for o in obs if o["status"] == "ok"]
        if not ok:
            return call("query_data", "2026-09-07 全市负载率超过1%的网格数", scope={"date": "2026-09-07"})
        return dict(action="answer", answer="超过1%的网格数已核验。", refs=[ok[0]["result_id"]])

    r = await agent(decide=decide).handle_turn(req(EXACT_THRESHOLD_Q))
    d = r.data
    assert d.status == "partial"
    assert any("查询指标不在业务目录中" in x for x in d.unmet)
    assert any(o.status == "insufficient" and "不在业务目录" in o.answer for o in d.outputs)
    assert sum(o.status == "ok" for o in d.outputs) == 1


async def test_page_defaults_strips_dashboard_slot_and_clears_followup_context():
    seen = []
    async def decide(system, payload, purpose):
        seen.append(payload["page_defaults"])
        return dict(action="answer", answer="好的。")

    a = agent(decide=decide)
    await a.handle_turn(req("你好", context={"page": "realtime", "date": "2026-09-07", "slot": 8}))
    await a.handle_turn(req("再问一句", context={"date": "2026-09-06"}))
    assert "slot" not in seen[0] and seen[0]["date"] == "2026-09-07"
    assert seen[1] == {}


async def test_rephrased_query_data_retry_after_hive_timeout_is_skipped_not_retried():
    from app.agents.local_ports import SamplePorts
    ports = SamplePorts("hive_timeout")
    calls_seen = []

    async def decide(system, payload, purpose):
        calls_seen.append(purpose)
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        obs = payload["observations"]
        if not obs:
            return call("query_data", "查全市充电桩数量", source={"required": "hive"})
        if len(calls_seen) == 3:
            # Rephrased objective targeting the exact same timed-out hive query -> must be skipped
            return call("query_data", "统计上海市充电桩总数", source={"required": "hive"})
        return dict(action="answer", answer="Hive 查询超时，暂无法获取充电桩数量。", refs=[], unmet=["全市充电桩数量查询超时"])

    res = (await agent(ports, decide).handle_turn(req("用 Hive 查全市充电桩数"))).data
    assert res.status == "clarify"
    assert res.clarify and res.clarify.slot == "source_fallback"
    assert {o.id for o in res.clarify.options} == {"switch_mysql", "keep_hive"}
    assert "Hive" in res.answer
    assert len(ports.calls) == 1
    assert calls_seen.count("data_plan") == 1


async def test_headless_and_truncated_ranking_partial_replies_fall_back_to_card_summary():
    async def decide_headless(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        obs = payload["observations"]
        if not obs:
            return call("query_data", "查询全市充电桩数")
        rid = obs[0]["result_id"]
        # First sentence fabricated (wrong number -> rejected), second sentence starts with dangling intro + valid number
        return dict(
            action="answer",
            answer="全市充电桩总数为 999,999 根。\n需要说明两点：本次统计共 250 根。",
            refs=[rid],
            unmet=[],
        )

    res = (await agent(decide=decide_headless).handle_turn(req("全市有多少充电桩"))).data
    assert res.status == "answered"
    assert not res.answer.startswith("需要说明")
    assert "250" in res.answer


async def test_boundary_honest_refusal_with_time_span_is_preserved():
    async def decide(system, payload, purpose):
        return dict(
            action="boundary",
            answer="当前 Hive 不可达，实测负荷与前5天同期对比暂无法完成，请稍后重试。",
            refs=[],
            unmet=[],
        )

    res = (await agent(decide=decide).handle_turn(req("查最新窗口与前5天同期"))).data
    assert res.status == "boundary"
    assert "前5天同期对比暂无法完成" in res.answer


async def test_realtime_mismatch_blocks_offline_load_fallback_but_allows_static_metrics():
    from app.agents.local_ports import SamplePorts
    ports = SamplePorts()
    orig_rt = ports.realtime_read

    async def mismatch_rt(kind, filters=None):
        res = await orig_rt(kind, filters)
        # Force latest window to be 2026-09-07 slot 72 (17:45), so asking for 18:00 (slot 73) mismatches
        res = dict(res)
        if res.get("rows"):
            res["rows"] = [dict(res["rows"][0], date="2026-09-07", slot=72)]
        return res

    ports.realtime_read = mismatch_rt
    main_step = [0]
    seen_notes = []

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        main_step[0] += 1
        seen_notes.append(list(payload.get("notes") or []))
        obs = payload["observations"]
        if main_step[0] == 1:
            return call("compare_realtime_load", "对比 18:00 最新实时负荷",
                        sample_policy="current", scope={"date": "2026-09-07", "slot": 73})
        if main_step[0] == 2:
            # Attempt illegal fallback to dws_panel for load alongside a legitimate static pile_count query
            return dict(action="call", calls=[
                dict(tool="query_data", arguments={"objective": "改查历史 18:00 充电负荷"}),
                dict(tool="query_data", arguments={"objective": "查全市充电桩数"}),
            ])
        ok_id = next(o["result_id"] for o in obs if o.get("status") == "ok")
        return dict(action="answer", answer="实时窗口尚未到 18:00，全市共有 250 根充电桩。",
                    refs=[ok_id], unmet=["18:00 实时负荷暂未出数"])

    res = (await agent(ports, decide).handle_turn(req("现在18:00最新实时负荷和全市有多少根充电桩？"))).data
    assert any(p.status == "skipped" and "实时最新窗口不匹配" in p.detail for p in res.progress)
    assert any("实时最新窗口不匹配" in note for note in seen_notes[2])
    assert not any(c["port"] == "mysql" and "dws_panel" in str(c.get("sql") or "") for c in ports.calls)
    assert any(o.status == "ok" for o in res.outputs)
    assert res.status == "partial"


async def test_wave6_schema_defs_dedup_and_safe_return_direct():
    import json
    from pydantic import ValidationError
    from app.agents.conversation.model import functions
    from app.agents.runtime.execution import DataRequest

    tools = functions()
    dumped = json.dumps(tools, ensure_ascii=False)
    assert '"$defs"' not in dumped and '"$ref"' not in dumped
    q_tool = next(t for t in tools if t["function"]["name"] == "query_data")
    assert {"return_direct", "requirements"}.isdisjoint(q_tool["function"]["parameters"]["properties"])
    assert all("requirements" not in t["function"]["parameters"]["properties"] for t in tools)
    with pytest.raises(ValidationError):
        DataRequest.model_validate({"objective": "查桩数", "return_direct": True})

    # Even a clean single query_data must return to the Main Agent for final
    # verification and composition; return_direct cannot bypass that step.
    from app.agents.local_ports import SamplePorts
    ports = SamplePorts()
    ports.mode = "real"
    main_calls = [0]

    async def decide_direct(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        main_calls[0] += 1
        obs = payload.get("observations") or []
        if not obs:
            return {
                "action": "call",
                "calls": [{"tool": "query_data", "arguments": {"objective": "查全市充电桩数"}}],
                "return_direct": True,
            }
        return {
            "action": "answer",
            "answer": f"上海市共有 {obs[0]['facts']['single_value']} 根充电桩。",
            "refs": [obs[0]["result_id"]],
        }

    # Ensure zero limitations (real mode on card)
    orig_select = ports.select

    async def real_select(*args, **kwargs):
        r = await orig_select(*args, **kwargs)
        return {**r, "mode": "real", "source": "cpw_app.dim_pile_info"}

    ports.select = real_select
    res = (await agent(ports, decide_direct).handle_turn(req("上海市有多少根充电桩"))).data
    assert res.status == "answered" and main_calls[0] == 2 and "250" in res.answer
    main_steps = [p for p in res.progress if p.actor == "main" and p.kind == "stage"]
    assert len(main_steps) == 2
    assert any("证据已足够" in p.detail for p in main_steps)

    # Conditional recompute wording (O01) blocks return_direct so main LLM runs step 2
    main_calls_o01 = [0]

    async def decide_o01(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "pile_count"}}
        main_calls_o01[0] += 1
        if main_calls_o01[0] == 1:
            return {
                "action": "call",
                "calls": [{"tool": "query_data", "arguments": {"objective": "查全市充电桩数"}}],
                "return_direct": True,
            }
        rid = payload["observations"][0]["result_id"]
        return dict(action="answer", answer="上海市共有 250 根充电桩。", refs=[rid], unmet=[])

    res2 = (await agent(ports, decide_o01).handle_turn(req("查全市充电桩数，如果不一致再按共同口径复算"))).data
    assert res2.status == "answered" and main_calls_o01[0] == 2


async def test_wave6_semantic_split_source_inheritance_and_model_required_strip():
    from app.agents.local_ports import SamplePorts
    ports = SamplePorts()
    a = agent(ports)

    # 1. Turn 1 explicit required=hive -> Turn 2 "昨天呢" MUST NOT inherit required=hive
    r1 = (await a.handle_turn(req("只用 Hive 查 9 月 7 日全市充电量", sid="split-req"))).data
    assert r1.status == "answered" and ports.calls[-1]["port"] == "hive"
    r2 = (await a.handle_turn(req("昨天呢", sid="split-req"))).data
    # Automatic routing now has a city-daily HBase projection; the point is that
    # the previous turn's explicit Hive constraint is not inherited.
    assert r2.status == "answered" and ports.calls[-1]["port"] == "hbase"

    # 2. Turn 1 explicit exclude=hbase -> Turn 2 "昨天呢" DOES inherit exclude=["hbase"]
    ports2 = SamplePorts()
    seen_policy = []

    async def decide_excl(system, payload, purpose):
        if purpose == "data_plan":
            day = "2026-09-07" if "HBase" in payload["question"] else "2026-09-06"
            return {"tool": "query_standard_metric", "arguments": {"metric": "energy_kwh", "date": day}}
        obs = payload["observations"]
        if not obs:
            seen_policy.append(payload.get("conditions", {}).get("source"))
            # Even if model tries to inject required="hive" ungrounded, it is stripped!
            return call("query_data", payload["question"], source={"required": "hive"})
        return dict(action="answer", answer=obs[0]["answer"], refs=[obs[0]["result_id"]], unmet=[])

    a2 = agent(ports2, decide_excl)
    await a2.handle_turn(req("不用 HBase，查 9 月 7 日全市充电量", sid="split-excl"))
    r_ex2 = (await a2.handle_turn(req("昨天呢", sid="split-excl"))).data
    assert r_ex2.status == "answered"
    assert ports2.calls[-1]["port"] == "mysql"
    assert "hbase" in (seen_policy[-1] or {}).get("exclude", [])


async def test_wave6_pending_offer_confirm_reject_and_bare_affirm():
    from app.agents.local_ports import SamplePorts
    ports = SamplePorts()
    llm_calls = [0]

    async def spy_decide(system, payload, purpose):
        llm_calls[0] += 1
        return dict(action="answer", answer="不应调用模型。", refs=[], unmet=[])

    # 1. Bare affirmation without active offer -> 0 LLM, 0 SQL
    res_bare = (await agent(ports, spy_decide).handle_turn(req("好的", sid="bare-aff"))).data
    assert res_bare.status == "answered" and llm_calls[0] == 0 and not ports.calls
    assert "具体区域" in res_bare.answer

    # 2. Diverging daily comparison attaches PendingOffer -> "需要" executes common recompute at 0 LLM!
    a_off = agent(ports)
    r1 = (await a_off.handle_turn(req("长海路街道最新完整窗口负荷比前五天同期变化多少？", sid="offer-yes"))).data
    assert r1.status == "answered"
    ports.calls.clear()
    a_spy = agent(ports, spy_decide)
    r2 = (await a_spy.handle_turn(req("需要", sid="offer-yes"))).data
    assert llm_calls[0] == 0
    assert r2.status == "answered" and r2.outputs and r2.outputs[0].facts.get("common_only") is True

    # 3. Diverging daily comparison -> "不用了" clears offer at 0 LLM and 0 SQL!
    await a_off.handle_turn(req("长海路街道最新完整窗口负荷比前五天同期变化多少？", sid="offer-no"))
    ports.calls.clear()
    r3 = (await a_spy.handle_turn(req("不用了", sid="offer-no"))).data
    assert llm_calls[0] == 0 and not ports.calls and "暂不" in r3.answer


async def test_wave6_four_hard_guards_and_memory_hygiene():
    from app.agents.conversation.history import compact
    from app.agents.local_ports import SamplePorts

    # Guard 1: Out-of-range date pre-check -> 0 LLM, 0 SQL, boundary
    llm_count = [0]

    async def fail_if_called(system, payload, purpose):
        llm_count[0] += 1
        return dict(action="answer", answer="不应该被调用", refs=[], unmet=[])

    ports = SamplePorts()
    oor = (await agent(ports, fail_if_called).handle_turn(req("看一下 8 月 31 日的全市充电量"))).data
    assert oor.status == "boundary" and llm_count[0] == 0 and not ports.calls

    # Guard 2 & 3: Citywide scope leak & clock-only compare_realtime_load rejected before read
    async def bad_calls(system, payload, purpose):
        obs = payload["observations"]
        if not obs:
            return dict(action="call", calls=[
                dict(tool="query_data", arguments={"objective": "全市充电量", "scope": {"district": "杨浦区"}}),
                dict(tool="compare_realtime_load", arguments={"objective": "18点负荷", "scope": {"date": "2026-09-07", "slot": 73}}),
            ])
        return dict(action="boundary", answer="条件冲突，已停止。", refs=[], unmet=[])

    res_guard = (await agent(ports, bad_calls).handle_turn(req("9月7日18点全市充电负荷是多少？"))).data
    assert not ports.calls
    assert all(o.status == "rejected" for o in res_guard.outputs)

    # Guard 4: False refusal of registered metric (veh_count) triggers 1-step ReAct self-heal
    step = [0]

    async def decide_heal(system, payload, purpose):
        if purpose == "data_plan":
            return {"tool": "query_standard_metric", "arguments": {"metric": "veh_count", "date": "2026-09-07"}}
        step[0] += 1
        obs = payload["observations"]
        if step[0] == 1:
            return dict(action="boundary", answer="我这边没有车流量指标，所以查不到。", refs=[], unmet=[])
        if step[0] == 2:
            assert any("veh_count" in n for n in (payload.get("notes") or []))
            return call("query_data", "2026-09-07 全市车流量总计")
        return dict(action="answer", answer=obs[0]["answer"], refs=[obs[0]["result_id"]], unmet=[])

    res_heal = (await agent(SamplePorts(), decide_heal).handle_turn(req("2026-09-07 全市车流量是多少？"))).data
    assert res_heal.status == "answered" and "171,360" in res_heal.answer and step[0] == 3

    # Memory hygiene: compact rounds 16-digit floats cleanly & empty result does not clobber valid focus
    c = compact({"result_id": "r1", "status": "ok", "facts": {"total": 2465487.4500000002, "ratio": 0.0143153}})
    assert c["facts"]["total"] == 2465487.45 and c["facts"]["ratio"] == 0.0143

    ports_ok = SamplePorts()
    a_mem = agent(ports_ok)
    ok_turn = (await a_mem.handle_turn(req("杨浦区 9 月 7 日充电量", sid="mem-empty"))).data
    ok_rid = ok_turn.primary_result_id
    orig_sel = ports_ok.select
    orig_city = ports_ok.city_scan

    async def empty_select(*args, **kwargs):
        res = await orig_sel(*args, **kwargs)
        return {**res, "rows": []}

    async def empty_city_scan(*args, **kwargs):
        res = await orig_city(*args, **kwargs)
        return {**res, "rows": []}

    ports_ok.select = empty_select
    ports_ok.city_scan = empty_city_scan
    empty_turn = (await a_mem.handle_turn(req("9 月 7 日全市充电量", sid="mem-empty"))).data
    assert empty_turn.outputs and empty_turn.outputs[0].status == "empty"
    from app.agents.storage import get_chat_history_store
    saved_state = get_chat_history_store().get_session_memory("mem-empty")["active_state"]
    assert saved_state["focus"] == ok_rid
    assert saved_state["conditions"].get("district") == "杨浦区"


