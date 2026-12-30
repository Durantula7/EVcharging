"""No LLM or external database. Exercise the entire two-Agent handoff and v2 response."""
import pytest
from app.agents.conversation.delivery import explicit_outputs
from app.agents.local_ports import SamplePorts
from app.agents.llm import LLMClient
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest

Q = "9月1日到9月7日，全市车流量总量是多少？最高和最低时段分别是什么时候？"
DAYS = ["2026-09-01", "2026-09-07"]


def test_only_explicit_independent_obligations():
    assert [g.op for g in explicit_outputs(Q)] == ["sum", "argmax", "argmin"]
    assert [g.op for g in explicit_outputs("用电量峰值与谷值在哪一刻")] == ["argmax","argmin"]
    for text in ("只查车流量最高时段，不用最低", "车流最高或最低任选", "若车流总量下降才查最高"):
        assert not explicit_outputs(text)
    assert len(explicit_outputs("比较车流量与充电车辆数")) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("case", [1,2,3,4,5,6,"stats","invalid"])
async def test_three_outputs_checked_independent_of_requirements(case):
    ports = SamplePorts()
    db = ports.db
    assert not any(r["file"] for r in db.execute("PRAGMA database_list"))
    db.execute("PRAGMA query_only=OFF")
    with db:
        db.execute("""UPDATE dws_panel SET veh_count=CASE
                      WHEN date='2026-09-04' AND slot=73 THEN 1000
                      WHEN date='2026-09-05' AND slot=11 THEN 0 ELSE 100 END
                      WHERE grid_id='100_122'""")
    db.execute("PRAGMA query_only=ON")
    expected = [str(value) for value in db.execute(
        "SELECT SUM(v),MAX(v),MIN(v) FROM (SELECT SUM(veh_count) AS v FROM dws_panel GROUP BY date,slot)"
    ).fetchone()]
    assert len(set(expected)) == 3
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            assert payload["question"] == Q and "requirements" not in payload
            standard = "query_standard_metric"
            if case == "stats":
                return {"tool":standard,"arguments":{"metric":"veh_count","group_by":["date","slot"],
                                                      "stats":["sum","argmax","argmin"]}}
            calls = []
            for op in ("total", "high", "low"):
                if op == "low" and case in (3,4):
                    continue
                args = dict(metric="veh_count",intent="aggregate")
                if op != "total":
                    args.update(intent="ranking",group_by=["date","slot"],top_n=1,
                                direction="DESC" if op=="high" or case==2 else "ASC")
                if case=="invalid" and op=="low":
                    args["extra"]=True
                c = dict(tool=standard,arguments=args)
                if case not in (4,"invalid"):
                    c["checks"]=[dict(id=op,kind="metric" if op=="total" else "ranking",field="veh_count")]
                    if op=="low" and case==5:
                        c["checks"]=["错误格式"]
                calls.append(c)
            return {"calls":calls}
        obs = payload["observations"]
        if not obs:
            args = dict(objective="汇总车流和波峰波谷",scope={"date_range":DAYS})
            if case not in (4,"stats","invalid"):
                args["requirements"]=[{"id":k,"text":v} for k,v in
                                      zip(("total","high","low"),("车流总量","最高时段","最低时段"))]
            return dict(action="call",calls=[dict(tool="query_data",arguments=args)])
        valid = [o for o in obs if o["status"] in ("ok","partial")]
        return dict(action="answer",refs=[o["result_id"] for o in valid],
                    answer="\n".join(o["answer"] for o in (valid[:2] if case==6 else valid)) or "无结果")
    agent = AgentOrchestrator(ports=ports,llm_client=LLMClient(),decide=decide)
    result = (await agent.handle_turn(ChatTurnRequest(contract_version=2,session_id="d"+str(case),message=Q))).data
    failed = case in (2,3,4,"invalid")
    assert result.status == ("partial" if failed else "answered"), (result.answer,result.unmet)
    assert result.usage.reads == (2 if failed else 3)
    assert all(i in result.answer.replace(",","") for i in expected[:2])
    if failed:
        assert any("最低" in item for item in result.unmet)
    else:
        assert "2026-09-04 18:00" in result.answer and "2026-09-05 02:30" in result.answer
        assert expected[-1] in result.answer.replace(",","")
        assert len(result.outputs)==3
        assert all(o.facts["data_freshness"]["channel"]=="history" for o in result.outputs)


def test_two_workers_fence_expired_writer_and_ignore_old_pause(tmp_path):
    from app.agents.storage import ChatHistoryStore

    a = ChatHistoryStore(tmp_path / "shared.db")
    b = ChatHistoryStore(tmp_path / "shared.db")
    assert a.claim_session("same", "first", 60)
    assert not b.claim_session("same", "second", 60)
    assert b.claim_session("other", "second", 60)
    a.release_session("same", "first")
    assert a.claim_session("same", "expired", -1)
    assert b.claim_session("same", "current", 60)
    a.release_session("same", "expired")
    with pytest.raises(RuntimeError, match="写入权"):
        with a.transaction():
            a.check_session("same", "expired")
    with b.transaction():
        b.check_session("same", "current")
        b.upsert_session_memory("same", pause={"turn_id":"old", "expires":1})
    assert a.get_session("same")["pause_turn_id"] is None
    b.release_session("same", "current")


def test_requested_unpublished_window_is_not_an_empty_success():
    from app.agents.evidence.provenance import annotate
    from app.agents.lexicon import extract_slots

    assert extract_slots("9月7日18时长海路街道实时车流量").slot == 73
    card = annotate({"status":"empty","window":{"requested_slot":73,"stream_state":"running"}}, {})
    assert card["status"] == "out_of_range" and "73" in card["answer"]


@pytest.mark.anyio
async def test_same_fixed_comparison_reuses_valid_evidence_only():
    ports = SamplePorts()
    agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False))
    def request(q):
        return ChatTurnRequest(contract_version=2, session_id="repeat-fixed", message=q)
    q = "长海路街道9月7日18点负荷比前五天同期怎么样？"
    first = (await agent.handle_turn(request(q))).data
    second = (await agent.handle_turn(request(q))).data
    assert first.status == second.status == "answered"
    assert first.usage.reads and second.usage.reads == 0
    assert second.outputs[0].facts["reused_from"]["result_id"] == first.primary_result_id
    assert second.outputs[0].sources == first.outputs[0].sources
    assert not second.outputs[0].trace
    latest = (await agent.handle_turn(request("现在改用最新完整窗口，其他不变。"))).data
    assert latest.usage.reads and latest.outputs[0].window["slot"] == 79


@pytest.mark.anyio
@pytest.mark.parametrize("choice", ["city", "stop"])
async def test_district_diagnostic_never_silently_expands_to_city(choice):
    ports = SamplePorts()
    async def decide(system, payload, purpose):
        return dict(action="call", calls=[dict(tool="diagnose_fault_window",
                        arguments={"objective":"诊断故障窗口", "scope":{"date":"2026-09-07"}})])
    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    def request(**kwargs):
        return ChatTurnRequest(contract_version=2, session_id="local-fault", **kwargs)
    first = (await agent.handle_turn(request(message="9月7日杨浦区第69至80段负荷为什么异常？"))).data
    assert first.status == "clarify" and not first.usage.reads
    second = (await agent.handle_turn(request(message=choice, resume={"turn_id":first.turn_id,"choice_id":choice}))).data
    assert second.usage.reads == (4 if choice == "city" else 0)
    assert second.status == "answered"


@pytest.mark.anyio
async def test_reconnect_after_commit_same_client_id_replays_json_and_stream_once():
    from app.agents.orchestrator import ChatTurnError
    from app.agents.storage import get_chat_history_store

    ports = SamplePorts()
    def agent():
        return AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False))
    req = ChatTurnRequest(contract_version=2, session_id="retry", client_turn_id="req_123456",
                          message="9月7日全市充电量是多少？")
    first = (await agent().handle_turn(req)).data
    ports.calls.clear()
    events = [ev async for ev in agent().stream_turn(req)]
    assert [e["type"] for e in events] == ["start", "final"]
    assert events[-1]["data"] == first.model_dump(mode="json")
    assert len(get_chat_history_store().get_session("retry")["turns"]) == 1
    with pytest.raises(ChatTurnError) as exc:
        await agent().handle_turn(req.model_copy(update={"message":"查询其他数据"}))
    assert exc.value.code == "IDEMPOTENCY_CONFLICT" and not ports.calls


def test_rank_without_numerals_must_be_grounded():
    from app.agents.evidence.verify import checked_reply_detail
    card = dict(result_id="a", answer="充电桩数量依次为杨浦区（199 根）、浦东新区（7 根）。",
                facts={"intent":"ranking","primary_metric":"pile_count"},
                semantic={"query_spec":{"intent":"ranking","direction":"DESC","metric":"pile_count"}},
                table={"rows":[{"district":"杨浦区","pile_count":199},{"district":"浦东新区","pile_count":7}]})
    for sentence in ("徐汇区位居第一。","浦东新区榜首。","未登记街道位居第一。"):
        kept, rejected, _ = checked_reply_detail(sentence,[card],["a"])
        assert rejected and not kept
    kept, rejected, _ = checked_reply_detail("杨浦区位居第一。",[card],["a"])
    assert not rejected and "杨浦区" in kept


@pytest.mark.anyio
async def test_missing_queue_data_is_not_answered_as_zero():
    q = "按整日盲测，长海路街道9月7日18时有多少过载、多少排队风险网格？"
    agent = AgentOrchestrator(ports=SamplePorts(), llm_client=LLMClient(enabled=False))
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="risk-missing", message=q))).data
    assert data.status == "partial" and data.outputs[0].facts["queue_count"] is None
    assert "排队" in data.unmet[0] and data.usage.reads == 1


def test_two_dates_bind_each_statistic_before_coalescing():
    goals = explicit_outputs("9月7日杨浦区车流量最高时段？9月6日全市车流量最低时段？")
    assert [(g.op, dict(g.scope)["date"]) for g in goals] == [
        ("argmax","2026-09-07"), ("argmin","2026-09-06")]
    assert dict(goals[1].scope).get("city")
    assert len(explicit_outputs("9月7日杨浦区车流量总量？9月6日全市车流量总量？")) == 2


def test_same_metric_distinct_scopes_cannot_share_a_receipt():
    from app.agents.conversation.delivery import audit
    goals = explicit_outputs("9月7日杨浦区充电量？9月6日全市充电量？")
    assert len(goals) == 2
    card = dict(status="ok", evidence_ids=["a"], facts={"primary_metric":"energy_kwh"},
                window={"date":"2026-09-07"}, answer="杨浦区充电量为 250 kWh。",
                semantic={"query_spec":{"district":"杨浦区","date":"2026-09-07"}},
                table={"rows":[{"energy_kwh":250}]})
    facts, missing = audit(goals, [card, card])
    assert len(facts) == len(missing) == 1 and "09-06" in missing[0]
    card["window"]["date"] = "2026-09-06"
    card["semantic"]["query_spec"]["date"] = "2026-09-06"
    assert not audit(goals, [card])[0]


@pytest.mark.parametrize("metric", ["charge_load_kw", "pile_count", "capacity_kw", "energy_kwh"])
def test_series_requires_matching_days_and_temporal_additivity(metric):
    from app.agents.conversation.delivery import Output, prove
    rows = [{"date":"2026-09-07", "slot":i, metric:10} for i in range(1,97)]
    card = dict(status="ok", evidence_ids=["series"], facts={"primary_metric":metric},
                window={"date":"2026-09-07"}, semantic={"query_spec":{"group_by":["slot"]}},
                table={"rows":rows})
    total, high = Output(metric, "sum"), Output(metric, "argmax")
    assert bool(prove(total, card)) == (metric == "energy_kwh")
    assert prove(high, card)
    rows[-1]["date"] = "2026-09-06"
    assert not prove(high, card) and not prove(total, card)


def test_series_with_holes_or_truncation_is_not_an_extreme_proof():
    from app.agents.conversation.delivery import audit
    goals = explicit_outputs(Q)
    rows = [{"date":f"2026-09-0{day}", "slot":slot, "veh_count":day*100+slot}
            for day in range(1,8) for slot in range(1,97)]
    card = dict(status="ok", evidence_ids=["series"], facts={"primary_metric":"veh_count"},
                window={"date_range":DAYS}, semantic={"query_spec":{"group_by":["date","slot"]}},
                table={"rows":rows})
    proofs, missing = audit(goals, [card])
    assert len(proofs) == 3 and not missing
    assert "23:45" in proofs[goals[1]] and "00:00" in proofs[goals[2]]
    for damaged in (rows[:500], rows[:-1]+[rows[0]]):
        assert not audit(goals,[{**card,"table":{"rows":damaged}}])[0]
    card["table"]["truncated"] = True
    assert not audit(goals,[card])[0]


@pytest.mark.anyio
async def test_two_questions_with_data_plan_filter_on_a_clock_only_point():
    q = "9月7日18时杨浦区充电负荷是多少？9月6日全市充电量又是多少？"
    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            point = payload["conditions"].get("slot") == 73
            return dict(tool="query_standard_metric", arguments=(
                dict(metric="charge_load_kw", intent="filter", date="2026-09-07", district="杨浦区", slot=73)
                if point else dict(metric="energy_kwh", date="2026-09-06")))
        if not payload["observations"]:
            return dict(action="call", calls=[
                dict(tool="query_data", arguments={"objective":"杨浦区 18时充电负荷",
                     "scope":{"date":"2026-09-07","slot":73,"district":"杨浦区"}}),
                dict(tool="query_data", arguments={"objective":"全市日充电量","scope":{"date":"2026-09-06"}})])
        return dict(action="answer",refs=[x["result_id"] for x in payload["observations"]],answer="数据见表。")
    ports = SamplePorts()
    expected = ports.db.execute("SELECT sum(charge_load_kw)/4 FROM dws_panel WHERE date='2026-09-06'").fetchone()[0]
    agent = AgentOrchestrator(ports=ports,decide=decide,llm_client=LLMClient(enabled=False))
    result = (await agent.handle_turn(ChatTurnRequest(contract_version=2,session_id="q29",message=q))).data
    assert result.status == "answered" and result.usage.reads == 2
    energy, = [c for c in result.outputs if c.window == {"date":"2026-09-06"}]
    assert energy.table.rows[0]["energy_kwh"] == pytest.approx(expected,abs=0.00501)
    assert "2,375 kW" in result.answer and energy.answer in result.answer


@pytest.mark.anyio
async def test_provider_payment_error_has_no_protocol_retry_and_survives_storage():
    from types import SimpleNamespace
    from app.agents.storage import get_chat_history_store
    calls = []
    class Denied(Exception):
        status_code = 402
    async def create(**kwargs):
        calls.append(kwargs)
        raise Denied()
    client = SimpleNamespace(is_configured=True, model="test", timeout_sec=3, base_url="https://api.deepseek.com",
                             get_async_client=lambda:SimpleNamespace(chat=SimpleNamespace(
                                 completions=SimpleNamespace(create=create))))
    agent = AgentOrchestrator(ports=SamplePorts(), llm_client=client)
    request = ChatTurnRequest(contract_version=2,session_id="payment",message="9月7日全市充电量是多少？")
    data = (await agent.handle_turn(request)).data
    assert len(calls) == 1 and data.usage.failures == [{"stage":"main","kind":"payment_required"}]
    stored = get_chat_history_store().get_turn(request.session_id,data.turn_id)["result"]
    assert stored["usage"]["failures"] == data.usage.failures
    assert any("402" in item.title for item in data.progress)
