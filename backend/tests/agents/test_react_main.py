from app.agents.evidence.verify import grounded_answer
import pytest


def test_no_fact_swaps():
    draft = "当前负荷为 10 kW，比同期均值 20 kW 下降 50%。"
    args = (draft, [], {"current_value": 10, "baseline_value": 20, "direction": "下降", "change_pct": -50}, {}, "kW")
    assert grounded_answer(draft, *args)
    assert not grounded_answer("当前负荷为 20 kW，比同期均值 10 kW 下降 50%。", *args)
    assert not grounded_answer("当前负荷为 10 kWh，比同期均值 20 kW 下降 50%。", *args)


def test_only_empirical_claims_need_evidence_and_ordinals_are_positional():
    from app.agents.evidence.verify import checked_reply
    card = {"result_id": "rank", "answer": "依次为杨浦区、黄浦区。",
            "table": {"rows": [{"district": "杨浦区"}, {"district": "黄浦区"}]}}
    assert checked_reply("第2名是黄浦区。", [card], ["rank"]) == ("第2名是黄浦区。", False)
    assert checked_reply("第二名是杨浦区。", [card], []) == ("", True)
    assert checked_reply("第二名是黄浦区。", [{**card, "table": None}], []) == ("", True)
    assert checked_reply("本项目实测负荷是99999。建议先检查缺测。", [], []) == ("建议先检查缺测。", True)
    example = "假设一台桩以10 kW持续工作一小时，电量是10 kWh。"
    assert checked_reply(example, [], []) == (example, False)


def test_rewrite_user_hypothesis_does_not_create_an_observation():
    from app.agents.evidence.verify import checked_reply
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
    from app.agents.evidence.verify import checked_reply
    result = {"result_id": "rank", "query_spec": {"intent": "ranking", "direction": "DESC"},
              "answer": "依次为杨浦区（20 kWh）、黄浦区（10 kWh）。",
              "table": {"rows": [{"district": "杨浦区", "energy_kwh": 20}, {"district": "黄浦区", "energy_kwh": 10}]}}
    good = "依次为杨浦区、黄浦区。其中杨浦区充电量最高，为20 kWh，黄浦区最低，为10 kWh。"
    assert checked_reply(good, [result], ["rank"]) == (good, False)
    for bad in ["黄浦区全市最低，为10 kWh。", "其中杨浦区最低，为20 kWh。", "依次为黄浦区、杨浦区。"]:
        assert checked_reply(bad, [result], ["rank"]) == ("", True)
