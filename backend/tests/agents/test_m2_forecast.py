"""Two-sided forecast accuracy must survive final answer verification."""
import pytest

from app.agents.conversation.forecast_comparison import (
    asks_for_accuracy_comparison,
    compare_forecast_errors,
    requested_point_comparison,
)
from app.agents.llm import LLMClient
from app.agents.local_ports import DAY, SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest


def point(mode, predicted):
    row = dict(slot=12, predicted_kw=predicted, paired_predicted_kw=predicted,
               actual_kw=10, quality="ok", valid_count=4, expected_count=4)
    return dict(status="ok", kind="forecast_series", expected_source="forecast", mode="real",
                metric="predicted_kw", unit="kW",
                scope={"district": "闵行区"}, rows=[row],
                window=dict(date=DAY, slot=12, target_slots=[12], experiment=mode))


@pytest.mark.parametrize("blind,rolling,verdict,gap", [
    (11, 6, "整日盲测更准", "3"), (7.2, 12.3, "滚动预测更准", "0.5"), (8, 12, "同样准确", "0"),
])
def test_compare_uses_absolute_errors_not_difference_of_predictions(blind, rolling, verdict, gap):
    pair = [point("rolling", rolling), point("blind", blind)]
    answer = compare_forecast_errors(pair)
    assert verdict in answer and f"相差 {gap} kW" in answer
    assert compare_forecast_errors(pair[::-1]) == answer


@pytest.mark.parametrize("where,change", [
    ("ev", {"scope": {}}), ("ev", {"mode": "mock"}), ("ev", {"status": "partial"}),
    ("ev", {"truncated": True}), ("window", {"date": "2026-09-05"}),
    ("window", {"target_slots": [12, 13]}), ("window", {"experiment": "rolling"}),
    ("row", {"valid_count": 0}), ("row", {"valid_count": 3}), ("row", {"quality": "partial"}),
    ("row", {"actual_kw": 9}), ("row", {"predicted_kw": 0}), ("row", {"target_slot": 8}),
    ("row", {"placeholder": True}), ("row", {"actual_kw": float("nan")}),
    ("ev", {"unit": "kWh"}), ("row", {"error_kw": 2}), ("row", {"absolute_error_kw": 999}),
    ("ev", {"coverage": {"truncated": True}}), ("row", {"prediction_only_count": 1}),
])
def test_refuse_different_or_unverified_points(where, change):
    blind = point("blind", 8)
    {"ev": blind, "window": blind["window"], "row": blind["rows"][0]}[where].update(change)
    assert compare_forecast_errors([point("rolling", 6), blind]) is None


@pytest.mark.parametrize("text", ["换成日前盲测，时间地点不变", "只列两种模式的预测值", "不用说谁更准。"])
def test_dont_infer_comparison_from_mode_switch(text):
    assert not asks_for_accuracy_comparison(text)


def test_leave_full_day_performance_and_single_mode_to_normal_verification():
    def ref(mode, slot):
        return dict(facts=dict(primary_metric="predicted_kw", forecast_context=dict(experiment=mode, slot=slot)))

    question = "两种预测谁更准？"
    assert not requested_point_comparison(question, [ref("blind", None), ref("rolling", None)])
    assert not requested_point_comparison(question, [ref("rolling", 4), ref("rolling", 5)])
    assert not requested_point_comparison("只看盲测", [ref("blind", 4), ref("rolling", 4)])


@pytest.mark.anyio
@pytest.mark.parametrize("question,compare", [
    ("同一时点换成整日盲测，哪个模式更准？", True),
    ("同一时点换成整日盲测，只看负荷读数。", False),
])
async def test_cross_turn_same_target_uses_verified_evidence_not_draft(question, compare):
    previous = []

    async def decide(system, payload, purpose):
        assert purpose == "main"
        obs = payload["observations"]
        if not obs:
            scope = dict(district="浦东新区", street="张江镇", date=DAY, slot=70)
            return dict(action="call", calls=[dict(tool="analyze_forecast_risk", arguments=dict(
                objective="查看目标时点的预测和实测负荷", scope=scope, method="series",
                experiment="blind" if previous else "rolling"))])
        return dict(action="answer", answer="滚动预测更准，相差999 kW。" if previous else obs[0]["answer"],
                    refs=[obs[0]["result_id"], *previous])

    ports = SamplePorts()
    try:
        agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(enabled=False), decide=decide)

        async def ask(text):
            req = ChatTurnRequest(contract_version=2, session_id="forecast-comparison", message=text)
            return (await agent.handle_turn(req)).data

        first = await ask("张江镇9月7日17:15的滚动预测和实测负荷分别多少？")
        previous.append(first.outputs[0].result_id)
        second = await ask(question)
        assert second.status == "answered" and not second.unmet, second.answer
        if compare:
            assert "整日盲测更准" in second.answer and "相差 1 kW" in second.answer
        else:
            assert "更准" not in second.answer and "151 kW" in second.answer
        assert "999" not in second.answer and "滚动预测更准" not in second.answer
        assert [r["filters"]["experiment"] for r in ports.calls] == ["rolling", "blind"]
    finally:
        ports.db.close()
