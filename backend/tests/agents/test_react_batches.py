"""Run the actual graph, stream and local SQL/tools with only the model scripted."""

import asyncio
import json
from collections import Counter
from unittest.mock import patch

import pytest

from app.agents.llm import LLMClient
from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store


QUESTION = "长海路街道最新完整窗口比前五天同期怎样？再按共同网格复算，下个时段有过载风险吗？"
FIRST = [
    {"task_id": "A", "role": "query", "goal": "latest", "question": "长海路街道最新完整窗口负荷"},
    {"task_id": "B", "role": "query", "goal": "history", "question": "长海路街道前五天同期负荷",
     "extra_params": {"days": 5}, "depends_on": ["A"]},
    {"task_id": "C", "role": "query", "goal": "forecast", "question": "长海路街道下一个时段的过载预测",
     "extra_params": {"horizon": 1, "query": "published"}, "depends_on": ["A"]},
    {"task_id": "R", "role": "analysis", "operator_id": "forecast_risk", "depends_on": ["A", "C"],
     "output_id": "risk"},
]
DETAILS = {"task_id": "M", "role": "query", "goal": "details", "question": "长海路街道前五天同期负荷网格明细",
           "extra_params": {"days": 5, "details_only": True}}
COMPARE = {"task_id": "D", "role": "analysis", "operator_id": "period_compare",
           "params": {"common_only": True, "days": 5}, "output_id": "comparison"}
FINISH = {"action": "direct", "direct_reply": "请结合各项的覆盖范围解读结果。"}


def run_graph(ports, decide, *, message=QUESTION, on_event=None, max_batches=2):
    agent = AgentOrchestrator(
        ports=ports, llm_client=LLMClient(enabled=True, api_key="local-test", model="test"),
        settings=AgentSettings(llm_enabled=False, chat_max_batches=max_batches, _env_file=None),
    )
    prompts = []
    events = []

    async def model(system, payload, **kwargs):
        prompts.append(json.loads(payload))
        return decide(prompts[-1])

    async def run():
        req = ChatTurnRequest(session_id="batches", message=message, mode="strict")
        with patch("app.agents.graph.nodes.understand.generate_json", model):
            async for event in agent.stream_turn(req):
                events.append(event)
                if on_event:
                    on_event(event, prompts)

    asyncio.run(run())
    assert [e["type"] for e in events if e["type"] in {"error", "final"}] == ["final"], events[-1]
    return events[-1]["data"], prompts, events


@pytest.mark.parametrize("layout", ["six", "four_two", "five_two", "disabled"])
def test_real_dispatch_observes_cumulative_batch_and_task_limits(layout):
    ports = SamplePorts()
    first = list(FIRST)
    if layout == "six":
        first += [dict(DETAILS, depends_on=["A"]), dict(COMPARE, depends_on=["A", "B", "M"])]
    elif layout == "five_two":
        first.append(dict(COMPARE, task_id="H", params={"common_only": False},
                          depends_on=["A", "B"], output_id="daily"))

    def decide(payload):
        observations = payload["observations"]
        if not observations:
            return {"action": "execute", "tasks": first}
        if layout == "six" or len(observations) == 2:
            return FINISH
        refs = [e["evidence_id"] for e in observations[0]["evidence"] if e["task_id"] in {"A", "B"}]
        # Propose both tasks even when the model was told not to execute. The
        # runtime must reject the whole group without starting a details query.
        return {"action": "execute", "tasks": [dict(DETAILS, input_refs=refs),
                dict(COMPARE, input_refs=refs, depends_on=["M"])]}

    data, prompts, events = run_graph(ports, decide, max_batches=1 if layout == "disabled" else 2)
    expected = {"six": [6, 0], "four_two": [6, 2, 0], "five_two": [6, 1], "disabled": [6, 0]}[layout]
    assert [p["remaining_tasks"] for p in prompts] == expected, data["answer"]
    assert all(("execute" in p["available_actions"]) == bool(p["remaining_tasks"]) for p in prompts)
    assert [o["batch_id"] for o in prompts[-1]["observations"]] == list(range(1, len(prompts)))
    assert [t["step"] for t in data["plan"]] == list(range(1, len(data["plan"]) + 1))
    assert all(t["status"] == "ok" for t in data["plan"]), data["answer"]
    cards = {o["output_id"]: o for o in data["outputs"]}
    assert cards["risk"]["status"] == "ok"
    assert cards["risk"]["facts"]["batch_id"] == "sample-20260907"
    completed = layout in {"six", "four_two"}
    ids = ["A", "B", "C", "R"] + (["M", "D"] if completed else ["H"] if layout == "five_two" else [])
    assert [t["task_id"] for t in data["plan"]] == ids
    assert [t["batch_id"] for t in data["plan"]] == [1] * len(first) + ([2, 2] if layout == "four_two" else [])
    assert Counter(c["port"] for c in ports.calls) == {"realtime": 1, "forecast": 1, "hive": 2 if completed else 1}
    assert len([e for e in events if e["type"] == "trace"]) == len(ports.calls)
    index = get_chat_history_store().list_session_evidence_index("batches")
    assert len(index) == len(ports.calls)
    evidence = {e["task_id"]: e["evidence_id"] for e in index}
    assert set(cards["risk"]["evidence_ids"]) == {evidence["A"], evidence["C"]}
    if completed:
        common = cards["comparison"]
        assert common["status"] == "ok" and common["facts"]["common_count"] == 34
        assert common["facts"]["change_pct"] == 1.56
        assert set(common["evidence_ids"]) == {evidence["A"], evidence["B"], evidence["M"]}
        assert not any(e["status"] != "ok" for e in index)
    else:
        assert data["status"] == "partial" and "comparison" not in cards and "1.56" not in data["answer"]
        assert "任务数量" in data["answer"] if layout == "five_two" else "额度" in data["answer"]
        if layout == "five_two":
            assert cards["daily"]["facts"]["change_pct"] == -4.04


def test_failed_required_anchor_never_starts_dependent_queries():
    ports = SamplePorts(scenario="realtime_timeout")

    def decide(payload):
        return FINISH if payload["observations"] else {"action": "execute", "tasks": FIRST}

    data, prompts, _ = run_graph(ports, decide)
    assert [c["port"] for c in ports.calls] == ["realtime"]
    assert [(t["task_id"], t["status"]) for t in data["plan"]] == [
        ("A", "failed"), ("B", "skipped"), ("C", "skipped"), ("R", "skipped"),
    ]
    assert len(prompts) == 2 and len(prompts[1]["observations"]) == 1
    assert data["outputs"] and all(o["status"] != "ok" for o in data["outputs"])
    assert not get_chat_history_store().get_session_memory("batches")["active_state"]


@pytest.mark.parametrize("mismatch", ["district", "window", "missing"])
def test_batch_cannot_silently_reuse_an_incompatible_or_missing_anchor(mismatch):
    ports = SamplePorts()

    def decide(payload):
        observations = payload["observations"]
        if not observations:
            return {"action": "execute", "tasks": FIRST}
        if len(observations) == 2:
            return FINISH
        refs = [e["evidence_id"] for e in observations[0]["evidence"] if e["task_id"] == "A"]
        task = dict(DETAILS, input_refs=refs)
        if mismatch == "district":
            task["query_spec"] = {"district": "浦东新区"}
        elif mismatch == "window":
            task["window_ref"] = {"date": DAY, "slot": 76}
        else:
            task["input_refs"] = ["unrelated-turn.query"]
        return {"action": "execute", "tasks": [task, dict(COMPARE, depends_on=["M"], input_refs=refs)]}

    data, prompts, _ = run_graph(ports, decide)
    assert Counter(c["port"] for c in ports.calls) == {"realtime": 1, "hive": 1, "forecast": 1}
    assert data["status"] == "partial" and "1.56" not in data["answer"]
    assert next(o for o in data["outputs"] if o["output_id"] == "risk")["status"] == "ok"
    if mismatch == "missing":
        assert len(data["plan"]) == 4 and len(prompts) == 2
    else:
        assert [t["status"] for t in data["plan"][-2:]] == ["failed", "skipped"]
        assert len(prompts) == 3


def test_reversed_district_completion_keeps_own_evidence_and_waits_for_both():
    ports = SamplePorts()
    read = ports.realtime_read
    release = asyncio.Event()
    districts = ["杨浦区", "浦东新区"]
    questions = [f"{d}最新完整窗口的充电负荷" for d in districts]
    tasks = []
    for n, (district, text) in enumerate(zip(districts, questions)):
        tasks.extend([
            {"task_id": f"q{n}", "role": "query", "goal": "latest", "question": text,
             "original_question": text, "query_spec": {"district": district}},
            {"task_id": f"out{n}", "role": "analysis", "operator_id": "multi_compare",
             "params": {"mode": "current"}, "depends_on": [f"q{n}"], "output_id": f"card{n}"},
        ])

    async def reverse(kind, filters=None):
        if filters["district"] == districts[0]:
            await asyncio.wait_for(release.wait(), 4)
        return await read(kind, filters)

    def on_event(event, prompts):
        if event["type"] == "partial" and event["output"]["output_id"] == "card1":
            assert len(prompts) == 1
            release.set()

    def decide(payload):
        return FINISH if payload["observations"] else {"action": "execute", "tasks": tasks}

    ports.realtime_read = reverse
    data, prompts, events = run_graph(ports, decide, message="，".join(questions), on_event=on_event)
    assert [call["filters"]["district"] for call in ports.calls] == districts[::-1], data["answer"]
    assert [e["output"]["output_id"] for e in events if e["type"] == "partial"] == ["card1", "card0"]
    assert [o["output_id"] for o in data["outputs"]] == ["card0", "card1"]
    assert len(prompts) == 2
    observation, = prompts[1]["observations"]
    assert [e["scope"]["district"] for e in observation["evidence"]] == districts
    for n, card in enumerate(data["outputs"]):
        assert card["status"] == "ok" and card["evidence_ids"] == [observation["evidence"][n]["evidence_id"]]
        assert card["evidence"][0]["scope"] == {"district": districts[n]}
        expected, = ports.db.execute(
            "SELECT sum(charge_load_kw) FROM dws_panel JOIN dim_grid USING(grid_id) "
            "WHERE district=? AND date=? AND slot=79", (districts[n], DAY),
        ).fetchone()
        assert card["facts"]["current_value"] == pytest.approx(expected)


def test_same_batch_analysis_cannot_substitute_district():
    ports = SamplePorts()
    tasks = [FIRST[0], {"task_id": "Y", "role": "analysis", "depends_on": ["A"],
                         "operator_id": "multi_compare", "params": {"mode": "current", "district": "浦东新区"}}]
    data, _, _ = run_graph(ports, lambda p: FINISH if p["observations"] else {"action": "execute", "tasks": tasks},
                           message="长海路街道最新完整窗口充电负荷")
    assert data["outputs"][0]["status"] == "insufficient"
    assert "范围" in data["outputs"][0]["answer"]
