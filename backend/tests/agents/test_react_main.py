"""Regression tests for natural replies and evidence-driven turns."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.graph.nodes.understand import main_plan_node
from app.agents.graph.nodes.verify import grounded_answer
from app.agents.graph.planning import validate_dag
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings


def model():
    return LLMClient(enabled=True, api_key="local-test", model="test")


@pytest.mark.parametrize("message", [
    "先别查，电量下降就等于需求下降吗？",
    "先别查，为什么不用 HBase 比前五天同期？",
    "假设 8 月 31 日充电量下降了 10%，有哪些可能原因？先别查。",
])
def test_model_sees_original_without_prescan(message):
    reply = "举例来说，假设电量下降了 10%，仍需排除缺测的影响。"
    with patch("app.agents.graph.nodes.understand.generate_json",
               new=AsyncMock(return_value={"action": "direct", "direct_reply": reply})) as llm, \
         patch("app.agents.graph.nodes.understand.fallback_plan", side_effect=AssertionError):
        result = asyncio.run(main_plan_node({"message": message}, {"configurable": {"llm_client": model()}}))
        assert result["action"] == "direct" and result["direct_reply"] == reply and not result["tasks"]
        assert json.loads(llm.await_args.args[1])["message"] == message


def test_atomic_budgets_and_condition_projection():
    q = {"task_id": "Q", "role": "query", "question": "查负荷"}
    with pytest.raises(ValueError):
        validate_dag([q], max_tasks=0)
    with pytest.raises(ValueError):
        validate_dag([q, dict(q, task_id="R")], max_tasks=1)
    spec = {"metric": "charge_load_kw", "slot": 97}
    task, = validate_dag([{**q, "query_spec": spec, "extra_params": {"slot": 97}}])
    assert task["query_spec"] == spec and task["extra_params"]["slot"] == 97
    assert task["tool"] != "hive_query"
    with pytest.raises(ValueError):
        validate_dag([{**q, "input_refs": ["another-session"]}])


def test_no_fact_swaps():
    draft = "当前负荷为 10 kW，比同期均值 20 kW 下降 50%。"
    args = (draft, [], {"current_value": 10, "baseline_value": 20, "direction": "下降", "change_pct": -50}, {}, "kW")
    assert grounded_answer(draft, *args)
    assert not grounded_answer("当前负荷为 20 kW，比同期均值 10 kW 下降 50%。", *args)
    assert not grounded_answer("当前负荷为 10 kWh，比同期均值 20 kW 下降 50%。", *args)


def observe_plan(payload):
    observations = payload["observations"]
    if not observations:
        return {"action": "execute", "tasks": [
            {"task_id": "A", "role": "query", "goal": "latest", "question": "长海路街道最新完整窗口负荷"},
            {"task_id": "B", "role": "query", "goal": "history", "question": "长海路街道前五天同期负荷",
             "extra_params": {"days": 5}, "depends_on": ["A"]},
            {"task_id": "C", "role": "analysis", "operator_id": "period_compare", "params": {"common_only": False},
             "depends_on": ["A", "B"]},
        ]}
    if len(observations) == 1 and "别补查" not in payload["message"] and observations[0]["outputs"][0]["facts"].get("same_keys") is False:
        refs = [e["evidence_id"] for e in observations[0]["evidence"]]
        return {"action": "execute", "tasks": [
            {"task_id": "M", "role": "query", "goal": "details", "question": "长海路街道前五天同期负荷网格明细",
             "extra_params": {"days": 5, "details_only": True}, "input_refs": refs},
            {"task_id": "D", "role": "analysis", "operator_id": "period_compare", "params": {"common_only": True},
             "depends_on": ["M"], "input_refs": refs},
        ]}
    return {"action": "direct", "direct_reply": "按各日有效网格汇总，样本范围会影响结论。"}


@pytest.mark.parametrize("case_id", ["O01", "O02", "O03", "O04"])
def test_observation_branches(case_id, tmp_path, monkeypatch):
    from pathlib import Path
    from scripts.p2_acceptance import ControlledPorts
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "test.db"))
    cases = json.loads((Path(__file__).resolve().parents[3] / "docs/p2-react/acceptance-40.json").read_text("utf8"))
    case = next(c for c in cases["cases"] if c["id"] == case_id)
    ports = ControlledPorts(case["source"])
    agent = AgentOrchestrator(ports=ports, llm_client=model(), settings=AgentSettings(llm_enabled=False))
    decisions = []

    async def decide(system, payload, **kwargs):
        parsed = json.loads(payload)
        decisions.append(parsed)
        return observe_plan(parsed)

    async def run():
        req = ChatTurnRequest(message=case["messages"][0], session_id="observing")
        return [e async for e in agent.stream_turn(req)]

    with patch("app.agents.graph.nodes.understand.generate_json", decide):
        events = asyncio.run(run())
    assert events[-1]["type"] == "final", events[-1]
    data = events[-1]["data"]
    second = case_id in ("O01", "O04")
    assert len(decisions) == (3 if second else 2), data["answer"]
    assert len(ports.calls) == (3 if second else 2)
    assert data["outputs"][0]["facts"]["change_pct"] == (1.56 if case_id == "O02" else -4.04)
    if case_id == "O01":
        assert data["outputs"][1]["facts"]["change_pct"] == 1.56
        assert data["outputs"][1]["facts"]["common_count"] == 34
        assert [o["title"] for o in data["outputs"]] == ["每日有效网格", "共同网格复算"]
        assert len({t["task_id"] for t in data["plan"]}) == 5
        assert len([e for e in events if e["type"] == "trace"]) == 3
    if case_id == "O04":
        assert data["status"] == "partial" and "1.56" not in data["answer"]


def test_only_empirical_claims_need_evidence_and_ordinals_are_positional():
    from app.agents.graph.nodes.verify import checked_reply
    card = {"output_id": "rank", "answer": "依次为杨浦区、黄浦区。",
            "table": {"rows": [{"district": "杨浦区"}, {"district": "黄浦区"}]}}
    assert checked_reply("第2名是黄浦区。", [card], ["rank"]) == ("第2名是黄浦区。", False)
    assert checked_reply("第二名是杨浦区。", [card], []) == ("", True)
    assert checked_reply("第二名是黄浦区。", [{**card, "table": None}], []) == ("", True)
    assert checked_reply("本项目实测负荷是99999。建议先检查缺测。", [], []) == ("建议先检查缺测。", True)
    example = "假设一台桩以10 kW持续工作一小时，电量是10 kWh。"
    assert checked_reply(example, [], []) == (example, False)


def test_reference_rejects_changed_granularity_or_scope():
    from app.agents.graph.dispatch import _check_reference, _version
    cfg = {"ports": SamplePorts()}
    row = {"rows": [{"district": "杨浦区"}], "status": "ok", "_evidence_key": "q", "metric": "pile_count",
           "scope": {"district": "杨浦区"}, "version": _version(cfg),
           "semantic": {"query_spec": {"intent": "compare", "compare_districts": ["杨浦区", "黄浦区"]}}}
    task = {"role": "query", "reuse_evidence_id": "e", "evidence_key": "q"}
    _check_reference(row, dict(task, query_spec=row["semantic"]["query_spec"]), cfg)
    for params in [{"intent": "filter"}, {"compare_districts": ["杨浦区", "浦东新区"]}]:
        with pytest.raises(ValueError):
            _check_reference(row, dict(task, query_spec=params), cfg)
    for params in [{"scope": {"district": "浦东新区"}}, {"metric": "charge_load_kw"}]:
        with pytest.raises(ValueError):
            _check_reference(row, {"role": "analysis", "params": params}, cfg)
    cfg["ports"].db.close()


def test_rewrite_user_hypothesis_does_not_create_an_observation():
    from app.agents.graph.nodes.verify import checked_reply
    history = ["假设 8 月 31 日充电量下降了 10%，可能的原因？", "查当天实际值", "缩写"]
    text = "8月31日充电量下降10%可能源于天气或节假日。"
    assert checked_reply(text, [], [], user_messages=history) == ("按你提出的假设，" + text, False)
    for unsupported in [text.replace("10%", "30%"), "实测下降10%可能源于天气。", "下降10%可能是因为少了300 kW。"]:
        assert checked_reply(unsupported, [], [], user_messages=history) == ("", True)


def test_queue_thresholds_do_not_default_when_inconsistent():
    from app.agents.analysis.operators.forecast_risk import _resolve_thresholds
    cells = [dict(overload_threshold=.90, queue_threshold=q, predicted_veh_count=3, pile_count=2)
             for q in (.6, .8)]
    with pytest.raises(ValueError):
        _resolve_thresholds(cells, {"queue_enabled": True})


def test_relative_extrema_are_scoped_to_the_returned_list():
    from app.agents.graph.nodes.verify import checked_reply
    result = {"output_id": "rank", "query_spec": {"intent": "ranking", "direction": "DESC"},
              "answer": "依次为杨浦区（20 kWh）、黄浦区（10 kWh）。",
              "table": {"rows": [{"district": "杨浦区", "energy_kwh": 20}, {"district": "黄浦区", "energy_kwh": 10}]}}
    good = "依次为杨浦区、黄浦区。其中杨浦区充电量最高，为20 kWh，黄浦区最低，为10 kWh。"
    assert checked_reply(good, [result], ["rank"]) == (good, False)
    for bad in ["黄浦区全市最低，为10 kWh。", "其中杨浦区最低，为20 kWh。", "依次为黄浦区、杨浦区。"]:
        assert checked_reply(bad, [result], ["rank"]) == ("", True)
