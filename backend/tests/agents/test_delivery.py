"""No LLM or external database. Exercise the entire two-Agent handoff and v2 response."""
import pytest
from app.agents.conversation.delivery import complete_reply, explicit_outputs
from app.agents.local_ports import SamplePorts
from app.agents.llm import LLMClient
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest

Q = "9月1日到9月7日，全市车流量总量是多少？最高和最低时段分别是什么时候？"
DAYS = ["2026-09-01", "2026-09-07"]


def test_reporting_never_separates_a_rejected_hypothesis_from_its_qualifier():
    from app.agents.conversation.turn import _commentary
    premise = "假设如下，①上报滞后；②样本不齐；③少数网格造成偏差。"
    note = "建议按共同网格复核。"
    assert _commentary(premise + note, "③少数网格造成偏差。" + note) == ""
    ranking = "这些区的负荷偏差最大。"
    assert _commentary(ranking + note, ranking + note) == ""
    counts = "请复核 36 个缺测网格。"
    assert _commentary(counts, counts) == ""
    assert _commentary(premise, premise) == premise


def test_only_explicit_independent_obligations():
    assert [g.op for g in explicit_outputs(Q)] == ["sum", "argmax", "argmin"]
    assert [g.op for g in explicit_outputs("用电量峰值与谷值在哪一刻")] == ["argmax","argmin"]
    for text in ("只查车流量最高时段，不用最低", "车流最高或最低任选", "若车流总量下降才查最高"):
        assert not explicit_outputs(text)
    assert len(explicit_outputs("比较车流量与充电车辆数")) == 2
    assert len(explicit_outputs("分别查车流量和充电车辆数")) == 2
    assert {g.op for g in explicit_outputs("全市车流量分别查最高和最低时段")} == {"argmax", "argmin"}


@pytest.mark.parametrize("peak_day", [4, 5])
def test_statistics_repair_replaces_uncertain_lines_without_duplicating_or_losing_analysis(peak_day):
    total, high, low = explicit_outputs(Q)
    scope = "全市 2026-09-01 至 2026-09-07 车流量"
    facts = {
        total: scope + "合计 123,456 辆（未跨时段去重）。",
        high: scope + "最高时段为 2026-09-04 18:00（第 73 段）9,876 辆。",
        low: scope + "最低时段为 2026-09-05 02:30（第 11 段）654 辆。",
    }
    draft = ("2026年9月1日至9月7日，全市车流量合计 123,456 辆。\n"
             f"- 最高时段：9月{peak_day}日 18:00（第73段），9,876 辆\n"
             "- 最低时段：9月5日 02:30（第11段），654 辆\n"
             "建议按工作日和周末分别比较。")
    final = complete_reply(draft, facts)
    assert all(final.count(num) == 1 for num in ("123,456", "9,876", "654"))
    assert "2026-09-04 18:00" in final and "9月5日 18:00" not in final
    assert "建议按工作日和周末分别比较。" in final
    assert complete_reply(final, facts) == final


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
    shared = case in (4, "stats", "invalid")
    assert result.usage.reads == len(result.read_log) == (1 if shared else 2 if failed else 3)
    if case == "stats":
        assert result.read_log[0].row_count == result.read_log[0].cache_hits == 2
        assert all(p.duration_ms is None or 0 <= p.duration_ms <= p.elapsed_ms for p in result.progress)
        assert any(p.duration_ms is not None for p in result.progress)
        assert {o.trace[0].read_id for o in result.outputs} == {result.read_log[0].read_id}
        assert all(o.evidence[0].coverage["observed_windows"] == 672 for o in result.outputs)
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
async def test_district_diagnostic_runs_locally_instead_of_expanding_to_city():
    ports = SamplePorts()
    async def decide(system, payload, purpose):
        return dict(action="call", calls=[dict(tool="diagnose_fault_window",
                        arguments={"objective":"诊断故障窗口", "scope":{"date":"2026-09-07"}})])
    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False))
    def request(**kwargs):
        return ChatTurnRequest(contract_version=2, session_id="local-fault", **kwargs)
    first = (await agent.handle_turn(request(message="9月7日杨浦区第69至80段负荷为什么异常？"))).data
    assert first.status == "answered" and first.clarify is None
    assert first.usage.reads == 4
    card, = first.outputs
    assert "杨浦区" in card.answer and "全市" not in card.answer
    assert card.evidence and all(ev.scope.get("district") == "杨浦区" for ev in card.evidence)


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

@pytest.mark.anyio
@pytest.mark.parametrize("case", ["tied", "missing", "truncated", "bad_winner", "outside", "all_null", "bad_ties", "scoped"])
async def test_joint_statistics_require_both_windows_and_complete_coverage(case):
    class Ports(SamplePorts):
        async def select(self, *args, **kwargs):
            receipt = await super().select(*args, **kwargs)
            if case == "truncated":
                receipt["truncated"] = True
            if case == "bad_winner" and receipt["rows"]:
                receipt["rows"][0]["_lo"] = 2
            if case == "bad_ties" and receipt["rows"]:
                receipt["rows"][0]["_ties"] = 1
            if case == "outside" and receipt["rows"]:
                receipt["rows"][0]["date"] = "2026-09-08"
            return receipt

    ports = Ports()
    ports.db.execute("PRAGMA query_only=OFF")
    with ports.db:
        ports.db.execute("UPDATE dws_panel SET veh_count=10")
        if case == "all_null":
            ports.db.execute("UPDATE dws_panel SET veh_count=NULL")
        if case == "missing":
            ports.db.execute("DELETE FROM dws_panel WHERE date='2026-09-02' AND slot=55")
    ports.db.execute("PRAGMA query_only=ON")

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="veh_count", stats=["sum","argmax","argmin"]))
        if obs := payload["observations"]:
            return dict(action="answer", refs=[o["result_id"] for o in obs], answer="完成了")
        scope = dict(date_range=DAYS)
        if case == "scoped":
            scope.update(slot_window=[10, 13])
        return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective="核对车流",scope=scope))])

    agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False), decide=decide)
    question = Q.replace("全市", "每天第10至13段全市") if case == "scoped" else Q
    result = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="joint", message=question))).data
    assert result.usage.reads == 1
    if case == "scoped":
        assert result.status == "answered" and len(result.outputs) == 3, result.answer
        assert all(o.evidence[0].coverage["observed_windows"] == 28 for o in result.outputs)
        assert result.outputs[1].table.rows[0]["slot"] == 10
        return
    if case != "tied":
        assert result.status != "answered"
        assert not any(o.status == "ok" for o in result.outputs)
        return
    assert result.status == "answered"
    assert len(result.outputs) == 3 and result.read_log[0].row_count == 1
    for o in result.outputs[1:]:
        assert o.evidence[0].coverage["tie_count"] == 672
        assert o.table.rows[0]["slot"] == 1 and o.table.rows[0]["date"] == DAYS[0]
    assert "并列" in result.answer


def test_single_metric_window_summary_does_not_establish_another_indicators_trend():
    from app.agents.evidence.verify import checked_reply_detail
    cards = [dict(result_id="s", facts={"primary_metric":"veh_count"},
                  evidence=[{"coverage":{"observed_windows":672}}])]
    verified, rejected, _ = checked_reply_detail(
        "车流高峰意味着充电负荷远高于凌晨。仅凭车流无法判断充电负荷。", cards, ["s"])
    assert rejected and "远高于" not in verified and "无法判断" in verified
    verified, rejected, _ = checked_reply_detail(
        "车流量存在峰谷，说明充电负荷分布不均，若做排班评估需要分时。建议再查充电负荷。", cards, ["s"])
    assert rejected and "分布不均" not in verified and "建议再查" in verified


@pytest.mark.anyio
async def test_complete_forecast_batch_distinguishes_queue_threshold_from_overload():
    class CompleteBatch(SamplePorts):
        async def forecast_read(self, kind, filters=None):
            batch = await super().forecast_read(kind, filters)
            for i, row in enumerate(batch["rows"]):
                row.update(queue_threshold=.8, pile_count=10, predicted_charging_veh_count=9 if i == 0 else 8,
                           predicted_kw=10, predicted_charge_load_kw=10, capacity_kw=100)
            return batch

    q = "按整日盲测，长海路街道9月7日18时有多少过载、多少排队风险网格？"
    agent = AgentOrchestrator(ports=CompleteBatch(), llm_client=LLMClient(enabled=False))
    result = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id="full", message=q))).data
    assert result.status == "answered" and not result.unmet
    o, = result.outputs
    assert o.facts["queue_trigger_count"] == 1 and o.facts["overload_count"] == 0
    assert o.facts["forecast_context"]["experiment"] == o.link.experiment == "blind"
    assert o.link.slot == 73


@pytest.mark.parametrize("row,x,y", [
    ({"grid_count":5}, None, "grid_count"),
    ({"veh_count":9}, None, "veh_count"),
    ({"charge_load_kw":5, "veh_count":9}, None, "charge_load_kw"),
    ({"date":"2026-09-07","slot":73,"veh_count":9}, "slot", "veh_count"),
    ({"district":"杨浦区","veh_count":9}, "district", "veh_count"),
])
def test_scalar_encoding_never_plots_the_measure_against_itself(row,x,y):
    from app.agents.chart import build_table_and_spec
    for hint in (None, y):
        _, spec = build_table_and_spec([row], title="观测", x_field=hint, y_field=y)
        assert spec["encoding"] == {"x":x, "y":y}


@pytest.mark.parametrize("kind,state", [("fixed_window","review"),("latest_completed","running")])
def test_replay_provenance_does_not_hide_historical_comparison_sources(kind,state):
    from app.agents.evidence.provenance import annotate
    card = dict(status="ok", facts={}, window={}, answer="结果")
    receipts = dict(live=dict(expected_source="realtime", actual_source="cpw_app.rt_grid_15min",
                              mode="replay", window=dict(window_kind=kind, stream_state=state)),
                    history=dict(expected_source="mysql", actual_source="cpw_app.dws_panel, cpw_app.dim_grid"))
    freshness = annotate(card, receipts)["facts"]["data_freshness"]
    assert freshness["channel"] == "realtime" and freshness["data_mode"] == "replay"
    assert freshness["window_kind"] == kind and freshness["stream_state"] == state
    assert freshness["source_tables"] == ["cpw_app.rt_grid_15min","cpw_app.dws_panel","cpw_app.dim_grid"]
    assert freshness["badge"] == ("实时流" if state == "running" else "回看")


@pytest.mark.anyio
@pytest.mark.parametrize("repair", ["ok", "unsupported", "call", "no_request", "exhausted"])
async def test_rejected_interpretation_never_disappears_behind_completed_statistics(repair):
    question = Q if repair == "no_request" else Q + "能从中分析出什么？"
    attempts = 0
    interpretation = "极值只能定位单个时段。建议逐日核对曲线，判断高峰是否持续出现。"

    async def decide(system, payload, purpose):
        nonlocal attempts
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(metric="veh_count",
                        group_by=["date", "slot"], stats=["sum", "argmax", "argmin"]))
        obs = payload["observations"]
        if not obs:
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(
                objective="统计全市车流量及峰谷", scope={"date_range": DAYS}))])
        attempts += 1
        draft = "数据显示充电负荷增长了999999%。"
        if attempts == 2:
            assert purpose == "main" and payload["answer_only"] and payload["no_reads"] and payload["remaining_reads"] == 0
            if repair == "call":
                return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective="再查负荷"))])
            return dict(action="answer", refs=[o["result_id"] for o in obs], answer=interpretation if repair == "ok" else draft)
        return dict(action="answer", refs=[o["result_id"] for o in obs], answer=draft)

    runner = AgentOrchestrator(ports=SamplePorts(), llm_client=LLMClient(enabled=False), decide=decide)
    if repair == "exhausted":
        runner.settings = runner.settings.model_copy(update={"chat_max_decisions": 2})
    data = (await runner.handle_turn(ChatTurnRequest(contract_version=2, session_id="interpret", message=question))).data
    assert attempts == (1 if repair in ("no_request", "exhausted") else 2)
    assert data.usage.reads == 1 and len(data.outputs) == 3 and "999999%" not in data.answer
    assert all(term in data.answer for term in ("合计", "最高", "最低"))
    if repair in ("call", "unsupported", "exhausted"):
        assert data.status == "partial" and "分析" in " ".join(data.unmet)
    else:
        assert data.status == "answered"
        if repair == "ok":
            assert interpretation in data.answer


@pytest.mark.anyio
async def test_offline_local_low_load_question_answers_for_the_requested_district():
    ports = SamplePorts()
    try:
        agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False))
        data = (await agent.handle_turn(ChatTurnRequest(
            contract_version=2, session_id="offline-local-low",
            message="杨浦区 2026-09-07 傍晚负荷为什么偏低",
        ))).data
        assert data.status == "answered" and data.clarify is None, data.answer
        card, = data.outputs
        assert card.query_method == "analysis" and card.status == "ok"
        assert "杨浦区" in card.answer and "全市" not in card.answer
        assert "3,930.59" not in card.answer and "2,497.09" in card.answer
        assert card.facts["full_grid_count"] == 41
        assert all(ev.scope.get("district") == "杨浦区" for ev in card.evidence)
        assert data.usage.reads == 4
    finally:
        ports.db.close()
