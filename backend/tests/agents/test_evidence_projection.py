"""A measurement keeps its role, time, scale and population throughout display."""
import pytest

from app.agents.evidence.report import _query_method_for_evidence, verify_and_build_output
from app.agents.evidence.verify import checked_reply
from app.services.forecast.evaluation import point


def project(row, *, forecast=True, coverage=None):
    engine = "forecast" if forecast else "mysql"
    window = dict(date="2026-09-07", slot=73)
    if forecast:
        window.update(experiment="rolling", target_slots=[73])
    ev = dict(evidence_id="reading", status="ok", certified=True, mode="real", expected_source=engine,
              engine=engine, strategy="tool_lookup" if forecast else "semantic",
              metric="predicted_kw" if forecast else "charge_load_kw", unit="kW", scope={"district": "杨浦区"},
              rows=[dict(row, date="2026-09-07", slot=73)], window=window, coverage=coverage or {})
    return verify_and_build_output(dict(task_id="reading"), finding=None, relevant_evidence={"ev": ev})


def paired():
    return point(73, 9110.1, 10420.3, None, 13650.75, 3, 5, None, None)


@pytest.mark.parametrize("evidence,expected", [
    ({"strategy": "model_sql"}, "model_sql"),
    ({"strategy": "semantic"}, "semantic"),
    ({"strategy": "fallback"}, "fallback"),
    ({"strategy": "tool_lookup", "trace": {"tool": "hbase_lookup"}}, "tool_lookup"),
    ({"strategy": "tool_lookup", "trace": {"tool": "sql_query"}}, "template"),
    ({"strategy": "template", "trace": {"tool": "sql_query"}}, "template"),
    ({"strategy": "tool_lookup", "trace": {"tool": "forecast_lookup"}}, "lookup"),
    ({"strategy": "lookup", "trace": {"tool": "realtime_stats"}}, "lookup"),
])
def test_query_method_distinguishes_model_sql_rules_templates_hbase_and_fallback(evidence, expected):
    assert _query_method_for_evidence(evidence) == expected


def test_paired_difference_and_distinct_historical_denominator_are_both_visible():
    forecast = project(paired())
    history = project(dict(charge_load_kw=10120.2), forecast=False, coverage=dict(observed_count=4, expected_count=5))
    assert all(t in forecast["answer"] for t in ("3/5", "10,420.30", "9,110.10", "+1,310.20", "偏高",
                                               "13,650.75", "不能直接比较"))
    assert all(t in history["answer"] for t in ("4/5", "10,120.20", "未按零计"))
    assert forecast["facts"]["valid_count"] == 3 and history["facts"]["observed_count"] == 4
    for card in (forecast, history):
        assert checked_reply(card["answer"], [card], []) == (card["answer"], False)


@pytest.mark.parametrize("text,ok", [
    ("全量预测总量为 13.65 MW。", True), ("全量预测总量为 10.42 MW。", False),
    ("实测 0.911 万千瓦。", True), ("实测 1.042 万千瓦。", False),
    ("预测偏高。", True), ("预测比实测偏低。", False),
    ("有效样本为 5/3 个网格。", False), ("全量预测可直接和实测比较，数据完整。", False),
    ("预测减实测为 -1,310.20 kW。", False), ("实测 9,110.10 kWh。", False),
])
def test_forecast_readings_cannot_be_relabelled(text, ok):
    assert checked_reply(text, [project(paired())], []) == (text if ok else "", not ok)


def test_no_pair_is_not_a_zero_observation_or_a_measured_forecast():
    card = project(point(73, None, None, None, 110, 0, 5, None, None))
    assert "110 kW" in card["answer"] and "无法计算" in card["answer"] and "配对网格小计" not in card["answer"]
    assert "actual_kw" not in card["facts"] and "error_kw" not in card["facts"]
    for claim in ("实测为 110 kW。", "实测为 0 kW。", "预测与实测相同。"):
        assert checked_reply(claim, [card], []) == ("", True)


def test_mismatched_error_cannot_become_a_published_direction():
    card = project(dict(paired(), error_kw=-1310.2))
    assert card["status"] == "insufficient" and not card["table"]["rows"]


@pytest.mark.parametrize("text,ok", [
    ("9 月 7 日第73段实测为 2.98 万千瓦。", True),
    ("9 月 9 日实测负荷为 29,803.1 kW。", False),
    ("第 9 段实测负荷为 29,803.1 kW。", False),
    ("预测负荷为 29,803.1 kW。", False),
])
def test_point_claim_must_match_the_window_and_role(text, ok):
    measurement = project(dict(charge_load_kw=29803.1), forecast=False)
    assert checked_reply(text, [measurement], []) == (text if ok else "", not ok)


@pytest.mark.parametrize("unit,value", [("ratio", .1075), ("%", 10.75)])
def test_ratio_conversion_happens_exactly_once(unit, value):
    claim = "负载率为 10.75%。"
    card = dict(result_id="p", unit=unit, answer=claim, rows=[dict(value=value)], facts=dict(single_value=value))
    assert checked_reply(claim, [card], []) == (claim, False)
    assert checked_reply("负载率为 0.1075%。", [card], []) == ("", True)
